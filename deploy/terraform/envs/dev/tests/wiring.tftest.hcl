# Applies the whole dev root against mock providers: no AWS account, credentials or network calls.
#
# `terraform validate` and an offline plan leave every provider-computed value unknown, so an
# expression that indexes or parses one is never evaluated. That is how an output that read an empty
# list reached four reviews unnoticed. A mock apply gives every computed attribute a value, so those
# expressions run. The values are made up: this checks the wiring between modules, not AWS behaviour.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }
  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["us-east-1a", "us-east-1b", "us-east-1c"]
    }
  }
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
  # An instance without RDS-managed credentials reports no master_user_secret. The mock must say so,
  # or an expression that indexes the list would pass here and fail on a real apply.
  mock_resource "aws_db_instance" {
    defaults = {
      master_user_secret = []
    }
  }
  # The provider checks the shape of ARNs it is handed, so these need ARN-shaped values.
  mock_resource "aws_kms_key" {
    defaults = {
      arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000"
    }
  }
  mock_resource "aws_sns_topic" {
    defaults = {
      arn = "arn:aws:sns:us-east-1:123456789012:mock"
    }
  }
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/mock"
    }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:123456789012:log-group:mock"
    }
  }
  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/mock/0000000000000000"
    }
  }
  mock_resource "aws_lb_listener" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/mock/0000000000000000/0000000000000000"
    }
  }
  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/mock/0000000000000000"
    }
  }
  mock_resource "aws_service_discovery_service" {
    defaults = {
      arn = "arn:aws:servicediscovery:us-east-1:123456789012:service/srv-mock"
    }
  }
  mock_resource "aws_ecr_repository" {
    defaults = {
      repository_url = "123456789012.dkr.ecr.us-east-1.amazonaws.com/mock"
    }
  }
}

mock_provider "random" {}

variables {
  allowed_cidrs     = ["203.0.113.7/32"]
  github_repository = "example-owner/example-repo"
}

run "first_apply_with_defaults" {
  command = apply

  assert {
    condition     = output.database_master_secret_arn != null && output.database_master_secret_arn != ""
    error_message = "The master secret ARN must come from the secret Terraform writes."
  }

  assert {
    condition     = can(regex("^123456789012\\.dkr\\.ecr\\.us-east-1\\.amazonaws\\.com/mock@sha256:[0-9a-f]{64}$", jsondecode(module.ecs.migrate_container_definitions)[1].image))
    error_message = "The roles container must pull the pinned psql image from the mirror repository by digest."
  }

  assert {
    condition     = alltrue([for c in jsondecode(module.ecs.seed_container_definitions) : c.user == "10001:10001"])
    error_message = "The seed task must not run as root."
  }

  assert {
    condition     = !module.alb.oidc_provider_egress_enabled
    error_message = "The load balancer must have no route to the internet while the UI is not published."
  }
}

run "docker_hub_fallback" {
  command = apply

  variables {
    mirror_database_client_image = false
  }

  assert {
    condition     = startswith(jsondecode(module.ecs.migrate_container_definitions)[1].image, "pgvector/pgvector:pg16@sha256:")
    error_message = "Without the mirror the roles container must pull the pinned upstream image."
  }

  assert {
    condition     = output.mirror_repository_url == null
    error_message = "No mirror repository may exist when mirroring is off."
  }
}

run "services_cannot_start_on_the_placeholder_tag" {
  command = plan

  variables {
    enable_services = true
  }

  expect_failures = [var.enable_services]
}

run "services_start_on_a_pushed_tag" {
  command = apply

  variables {
    enable_services = true
    image_tag       = "sha-0123456789ab"
  }

  # The deploy workflow pushes <tag> (everything) and <tag>-slim (no UI, no detector stack).
  assert {
    condition     = alltrue([for task in ["api", "worker", "migrate"] : endswith(module.ecs.task_images[task], ":sha-0123456789ab-slim")])
    error_message = "The api, worker and migrate tasks must run the slim image."
  }

  assert {
    condition     = alltrue([for task in ["ui", "replay"] : endswith(module.ecs.task_images[task], ":sha-0123456789ab")])
    error_message = "The ui and replay tasks need the full image: they run Streamlit and the detector."
  }
}

# authenticate-oidc makes the load balancer call the identity provider's token and user info
# endpoints. Its security group otherwise allows traffic only to the task security groups, so
# without the extra rule every login would fail at the callback.
run "published_ui_can_reach_its_identity_provider" {
  command = apply

  variables {
    expose_ui       = true
    certificate_arn = "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-0000-0000-000000000000"
    ui_oidc = {
      issuer                 = "https://idp.example.com"
      authorization_endpoint = "https://idp.example.com/authorize"
      token_endpoint         = "https://idp.example.com/token"
      user_info_endpoint     = "https://idp.example.com/userinfo"
      client_id              = "fabguard-ui"
      client_secret          = "mock-client-secret"
    }
  }

  assert {
    condition     = module.alb.oidc_provider_egress_enabled
    error_message = "A published UI needs HTTPS egress from the load balancer to the OIDC provider."
  }
}
