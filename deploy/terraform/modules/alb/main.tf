locals {
  https = var.certificate_arn != null
  # Nothing but the API paths below is routed unless expose_ui is set; every other path is a 404.
  not_found = {
    content_type = "text/plain"
    message_body = "not found"
    status_code  = "404"
  }
  # Rules attach to the HTTPS listener when there is a certificate, else to the HTTP listener.
  forward_listener_arn = local.https ? aws_lb_listener.https[0].arn : aws_lb_listener.http_forward[0].arn
}

resource "aws_security_group" "this" {
  name        = "${var.name}-alb"
  description = "FabGuard ALB. Egress to the app tiers is added by the ECS module."
  vpc_id      = var.vpc_id
  tags        = { Name = "${var.name}-alb" }
}

resource "aws_vpc_security_group_ingress_rule" "http" {
  for_each          = toset(var.allowed_cidrs)
  security_group_id = aws_security_group.this.id
  description       = "HTTP${local.https ? " (redirects to HTTPS)" : ""} from an allowed CIDR"
  cidr_ipv4         = can(regex(":", each.value)) ? null : each.value
  cidr_ipv6         = can(regex(":", each.value)) ? each.value : null
  from_port         = 80
  to_port           = 80
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "https" {
  for_each          = local.https ? toset(var.allowed_cidrs) : toset([])
  security_group_id = aws_security_group.this.id
  description       = "HTTPS from an allowed CIDR"
  cidr_ipv4         = can(regex(":", each.value)) ? null : each.value
  cidr_ipv6         = can(regex(":", each.value)) ? each.value : null
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

# The authenticate-oidc action in front of the UI makes the load balancer itself call the identity
# provider: it exchanges the login code at the token endpoint and reads the user info endpoint.
# Without this rule the browser is redirected to the provider and back, and the callback then
# fails. The provider's addresses are not known here and change, so the rule is HTTPS to anywhere;
# AWS documents that the load balancer uses IPv4 only for these calls. It exists only while the UI
# is published.
resource "aws_vpc_security_group_egress_rule" "oidc_provider" {
  count             = var.expose_ui ? 1 : 0
  security_group_id = aws_security_group.this.id
  description       = "HTTPS to the OIDC identity provider (token and user info endpoints)"
  cidr_ipv4         = "0.0.0.0/0"
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

# trivy:ignore:AWS-0053 The load balancer is internet-facing by design; its security group admits only allowed_cidrs.
resource "aws_lb" "this" {
  # checkov:skip=CKV2_AWS_20: Without a certificate (the dev default) there is no HTTPS listener to
  # redirect to. With certificate_arn set, port 80 only redirects (aws_lb_listener.http_redirect).
  # checkov:skip=CKV_AWS_91: Access logs need a dedicated S3 bucket with a regional log-delivery
  # policy. Not included in the dev configuration; listed under "not covered" in the README.
  # checkov:skip=CKV2_AWS_28: A WAF web ACL is not attached in dev. Ingress is limited to
  # allowed_cidrs instead; see "not covered" in the README.
  name                       = var.name
  load_balancer_type         = "application"
  internal                   = false # internet-facing, but only allowed_cidrs can connect
  security_groups            = [aws_security_group.this.id]
  subnets                    = var.public_subnet_ids
  drop_invalid_header_fields = true
  enable_deletion_protection = var.enable_deletion_protection
  idle_timeout               = 120 # Streamlit holds a websocket open; replays can take a while
}

resource "aws_lb_target_group" "api" {
  # checkov:skip=CKV_AWS_378: Load balancer to task traffic stays inside the private subnets and is
  # limited by security groups to the ALB. The containers serve plain HTTP; TLS terminates at the ALB.
  name        = "${var.name}-api"
  vpc_id      = var.vpc_id
  port        = var.api_port
  protocol    = "HTTP"
  target_type = "ip"

  deregistration_delay = 30

  # /livez, not /readyz: ECS replaces tasks whose target is unhealthy, so a database outage must
  # not turn a healthy API process into a restart loop. /readyz is checked by the deploy smoke test.
  health_check {
    path                = "/livez"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

# Only when expose_ui is true. The Streamlit UI has no login of its own, so by default it is not
# behind the load balancer at all.
resource "aws_lb_target_group" "ui" {
  # checkov:skip=CKV_AWS_378: Same as the API target group: plain HTTP inside the VPC, TLS at the ALB.
  count       = var.expose_ui ? 1 : 0
  name        = "${var.name}-ui"
  vpc_id      = var.vpc_id
  port        = var.ui_port
  protocol    = "HTTP"
  target_type = "ip"

  deregistration_delay = 30

  health_check {
    path                = var.ui_health_path
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

# Plain-HTTP dev mode: forward. HTTPS mode: redirect to 443.
# trivy:ignore:AWS-0054 Plain HTTP is the dev default without a certificate; set certificate_arn for HTTPS.
resource "aws_lb_listener" "http_forward" {
  # checkov:skip=CKV_AWS_2: Dev default is plain HTTP restricted to allowed_cidrs. Set
  # certificate_arn to serve HTTPS; port 80 then only redirects.
  # checkov:skip=CKV_AWS_103: Applies to HTTPS listeners; this one exists only without a certificate.
  count             = local.https ? 0 : 1
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = local.not_found.content_type
      message_body = local.not_found.message_body
      status_code  = local.not_found.status_code
    }
  }
}

resource "aws_lb_listener" "http_redirect" {
  count             = local.https ? 1 : 0
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  count             = local.https ? 1 : 0
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn

  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = local.not_found.content_type
      message_body = local.not_found.message_body
      status_code  = local.not_found.status_code
    }
  }
}

# Prometheus metrics are for in-VPC scrapers; they are never served through the load balancer.
resource "aws_lb_listener_rule" "block_metrics" {
  listener_arn = local.forward_listener_arn
  priority     = 10

  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "not found"
      status_code  = "404"
    }
  }

  condition {
    path_pattern {
      values = ["/metrics", "/metrics/*"]
    }
  }
}

resource "aws_lb_listener_rule" "api" {
  listener_arn = local.forward_listener_arn
  priority     = 20

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }

  condition {
    path_pattern {
      values = ["/v1/*", "/livez", "/readyz", "/health"]
    }
  }
}

# The operator UI, published only on request. It has no authentication of its own and its task holds
# credentials, so it is reachable only behind an OIDC login over HTTPS: the rule authenticates
# (authenticate-oidc) and only then forwards. Both preconditions are also checked where the variables
# are declared; they are repeated here so the module cannot be used to publish the UI without them.
resource "aws_lb_listener_rule" "ui" {
  count        = var.expose_ui ? 1 : 0
  listener_arn = local.forward_listener_arn
  priority     = 100

  action {
    type  = "authenticate-oidc"
    order = 1

    authenticate_oidc {
      issuer                     = var.ui_oidc.issuer
      authorization_endpoint     = var.ui_oidc.authorization_endpoint
      token_endpoint             = var.ui_oidc.token_endpoint
      user_info_endpoint         = var.ui_oidc.user_info_endpoint
      client_id                  = var.ui_oidc.client_id
      client_secret              = var.ui_oidc.client_secret
      scope                      = "openid"
      on_unauthenticated_request = "authenticate"
    }
  }

  action {
    type             = "forward"
    order            = 2
    target_group_arn = aws_lb_target_group.ui[0].arn
  }

  condition {
    path_pattern {
      values = ["/*"]
    }
  }

  lifecycle {
    precondition {
      condition     = local.https
      error_message = "expose_ui needs certificate_arn: the OIDC session cookie and the UI must not travel over plain HTTP."
    }
    precondition {
      condition     = var.ui_oidc != null
      error_message = "expose_ui needs ui_oidc: the UI has no authentication of its own."
    }
  }
}
