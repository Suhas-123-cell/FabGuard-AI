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
  # As terraform.tfvars.example sets it; the runs below that add a certificate turn it off.
  allow_plain_http = true
}

run "plain_http_needs_an_explicit_opt_in" {
  command = plan

  variables {
    allow_plain_http = false
  }

  expect_failures = [var.allow_plain_http]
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

  assert {
    condition     = module.alb.listeners == [{ port = 80, protocol = "HTTP", action = "fixed-response" }] && startswith(output.app_url, "http://")
    error_message = "Without a certificate there must be one plain-HTTP listener on 80 and no HTTPS listener."
  }

  assert {
    condition     = output.llm_api_key_secret_arn == null && length(module.iam.execution_role_secret_arns) == 3
    error_message = "With the offline provider no LLM key secret may exist, and the execution role reads only the database and token secrets."
  }

  assert {
    condition     = module.ecs.worker_capacity_providers == ["FARGATE"]
    error_message = "The worker must run on FARGATE unless worker_use_spot is set."
  }

  # A volume Fargate creates on /tmp is root-owned 0755, which uid 10001 cannot write: every
  # container, the third-party ones included, gets a tmpfs that any uid can write.
  assert {
    condition = alltrue([
      for c in flatten([for definitions in values(module.ecs.task_container_definitions) : jsondecode(definitions)]) :
      try(jsonencode([for t in c.linuxParameters.tmpfs : [t.containerPath, contains(t.mountOptions, "mode=1777"), t.size > 0]]) == jsonencode([["/tmp", true, true]]), false)
      && !contains([for m in try(c.mountPoints, []) : m.containerPath], "/tmp")
    ])
    error_message = "Every container needs a mode=1777 tmpfs on /tmp and no volume mounted over it."
  }

  # Without github_oidc_subject_repository the subject uses the names.
  assert {
    condition     = jsonencode(module.iam.github_trust_conditions["token.actions.githubusercontent.com:sub"]) == jsonencode(["repo:example-owner/example-repo:environment:dev"])
    error_message = "The default subject must be repo:<owner>/<repo>:environment:<environment>."
  }

  # AWS does not support aws:SourceAccount, aws:SourceArn or aws:SourceOrgID in a key policy for
  # EventBridge publishing to an encrypted topic: with one, the task-stopped notice is never sent.
  assert {
    condition = jsonencode(module.kms.key_policy_statements["EventBridgePublishToEncryptedTopic"]) == jsonencode({
      actions    = ["kms:Decrypt", "kms:GenerateDataKey*"]
      conditions = []
      principals = ["events.amazonaws.com"]
    })
    error_message = "EventBridge needs Decrypt and GenerateDataKey* on the key, with no condition."
  }

  assert {
    condition     = contains(module.kms.key_policy_statements["CloudWatchAlarmsPublishToEncryptedTopic"].conditions, "aws:SourceAccount")
    error_message = "CloudWatch's use of the key stays limited to this account."
  }

  assert {
    condition = jsonencode(module.observability.topic_policy_statements["EventBridgeTaskStopped"]) == jsonencode({
      actions    = ["sns:Publish"]
      conditions = []
      principals = ["events.amazonaws.com"]
    })
    error_message = "EventBridge must be allowed to publish to the alarm topic, with no condition."
  }
}

# A repository with immutable subjects puts numeric IDs in `sub` and nowhere in job_workflow_ref.
run "immutable_oidc_subject_changes_only_the_sub_condition" {
  command = apply

  variables {
    github_oidc_subject_repository = "example-owner@1111/example-repo@2222"
  }

  assert {
    condition     = jsonencode(module.iam.github_trust_conditions["token.actions.githubusercontent.com:sub"]) == jsonencode(["repo:example-owner@1111/example-repo@2222:environment:dev"])
    error_message = "The sub condition must use the subject form of the repository."
  }

  assert {
    condition     = jsonencode(module.iam.github_trust_conditions["token.actions.githubusercontent.com:job_workflow_ref"]) == jsonencode(["example-owner/example-repo/.github/workflows/deploy-aws.yml@refs/heads/main"])
    error_message = "job_workflow_ref carries names only."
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

# Without a NAT gateway the tasks reach AWS only through the interface endpoints and the S3 gateway
# endpoint, so their security groups must drop the 0.0.0.0/0:443 rule that the NAT mode needs. The
# psql image still comes from the fabguard-mirror repository, so no manual copy is needed for it.
#
# The egress assertions compare jsonencode() of both sides: == also compares types, and a list
# written in the test is a tuple while the module returns a list.
run "vpc_endpoints_have_no_nat_and_narrow_egress" {
  command = apply

  variables {
    egress_mode = "vpc_endpoints"
  }

  assert {
    condition     = length(module.network.nat_gateway_ids) == 0
    error_message = "egress_mode = vpc_endpoints must not create a NAT gateway."
  }

  assert {
    condition = module.network.interface_endpoint_services == {
      "ecr.api"        = "com.amazonaws.us-east-1.ecr.api"
      "ecr.dkr"        = "com.amazonaws.us-east-1.ecr.dkr"
      "logs"           = "com.amazonaws.us-east-1.logs"
      "secretsmanager" = "com.amazonaws.us-east-1.secretsmanager"
    }
    error_message = "The ECR (api and dkr), CloudWatch Logs and Secrets Manager interface endpoints must exist."
  }

  assert {
    condition     = module.network.endpoints_enabled && module.network.endpoints_security_group_id != null && module.network.s3_prefix_list_id != null
    error_message = "The endpoints security group and the S3 gateway endpoint (its prefix list) must exist."
  }

  assert {
    condition     = jsonencode(module.ecs.task_egress_https) == jsonencode({ internet = [], endpoints = ["api", "ui", "worker"], s3 = ["api", "ui", "worker"] })
    error_message = "With offline LLM and no NAT every task may reach only the endpoints and S3 on 443, none the internet."
  }

  assert {
    condition     = startswith(jsondecode(module.ecs.migrate_container_definitions)[1].image, "123456789012.dkr.ecr.us-east-1.amazonaws.com/mock@sha256:")
    error_message = "The roles container must still pull the psql image from the mirror repository, which needs no copy by hand."
  }
}

# The corrected example of terraform.tfvars.example: images of your own, pinned by digest.
run "vpc_endpoints_with_images_of_your_own" {
  command = apply

  variables {
    egress_mode                    = "vpc_endpoints"
    seed_image                     = "123456789012.dkr.ecr.us-east-1.amazonaws.com/my-mirror@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    database_client_image          = "123456789012.dkr.ecr.us-east-1.amazonaws.com/my-mirror@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
    mirrored_image_repository_arns = ["arn:aws:ecr:us-east-1:123456789012:repository/my-mirror"]
  }

  assert {
    condition     = jsondecode(module.ecs.seed_container_definitions)[0].image == var.seed_image
    error_message = "The seed task must run the image that seed_image names."
  }

  assert {
    condition     = jsondecode(module.ecs.migrate_container_definitions)[1].image == var.database_client_image
    error_message = "An operator-supplied psql image must be pulled as written, not rewritten to the fabguard-mirror repository."
  }

  assert {
    condition     = contains(module.iam.execution_role_image_repository_arns, "arn:aws:ecr:us-east-1:123456789012:repository/my-mirror")
    error_message = "The execution role must be allowed to pull from the repository that holds the operator's images."
  }
}

run "database_client_image_must_be_pinned_by_digest" {
  command = plan

  variables {
    egress_mode           = "vpc_endpoints"
    database_client_image = "123456789012.dkr.ecr.us-east-1.amazonaws.com/my-mirror:pgvector-pg16"
  }

  expect_failures = [var.database_client_image]
}

# Interface endpoints next to the NAT gateway: the NAT stays (the worker may need it for an LLM
# provider) while the task security groups stop allowing the whole internet.
run "private_aws_endpoints_sit_next_to_the_nat" {
  command = apply

  variables {
    private_aws_endpoints = true
  }

  assert {
    condition     = length(module.network.nat_gateway_ids) == 1
    error_message = "private_aws_endpoints must keep the NAT gateway."
  }

  assert {
    condition     = jsonencode(sort(keys(module.network.interface_endpoint_services))) == jsonencode(["ecr.api", "ecr.dkr", "logs", "secretsmanager"])
    error_message = "private_aws_endpoints must create the four interface endpoints."
  }

  assert {
    condition     = jsonencode(module.ecs.task_egress_https) == jsonencode({ internet = [], endpoints = ["api", "ui", "worker"], s3 = ["api", "ui", "worker"] })
    error_message = "With the endpoints and an offline LLM no task may keep 0.0.0.0/0:443."
  }
}

# The default NAT mode has none of that: every task needs the internet rule for the AWS APIs.
run "single_nat_without_endpoints_keeps_the_internet_rule" {
  command = apply

  assert {
    condition     = length(module.network.nat_gateway_ids) == 1 && length(module.network.interface_endpoint_services) == 0 && !module.network.endpoints_enabled
    error_message = "The default must be one NAT gateway and no interface endpoints."
  }

  assert {
    condition     = jsonencode(module.ecs.task_egress_https) == jsonencode({ internet = ["api", "ui", "worker"], endpoints = [], s3 = [] })
    error_message = "Behind the NAT every task needs 0.0.0.0/0:443 and has no endpoint rules."
  }
}

# Port 80 only redirects once there is a certificate; the rules move to the HTTPS listener.
run "certificate_adds_an_https_listener_and_redirects_http" {
  command = apply

  variables {
    certificate_arn  = "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-0000-0000-000000000000"
    allow_plain_http = false
  }

  assert {
    condition     = module.alb.https_enabled && startswith(output.app_url, "https://")
    error_message = "A certificate must turn HTTPS on and make app_url an https URL."
  }

  assert {
    condition = module.alb.listeners == [
      { port = 80, protocol = "HTTP", action = "redirect" },
      { port = 443, protocol = "HTTPS", action = "fixed-response" },
    ]
    error_message = "Port 80 must only redirect and a 443 HTTPS listener must exist."
  }
}

run "spot_worker_and_pinned_model" {
  command = apply

  variables {
    worker_use_spot = true
    model_sha256    = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }

  assert {
    condition     = module.ecs.worker_capacity_providers == ["FARGATE_SPOT"]
    error_message = "worker_use_spot must put the worker service on FARGATE_SPOT."
  }

  # Only the two tasks that load the pickle get the pin.
  assert {
    condition = {
      for task, definitions in module.ecs.task_container_definitions :
      task => [for e in jsondecode(definitions)[0].environment : e.value if e.name == "FABGUARD_MODEL_SHA256"]
      } == {
      api     = []
      migrate = []
      replay  = [var.model_sha256]
      seed    = []
      ui      = [var.model_sha256]
      worker  = []
    }
    error_message = "FABGUARD_MODEL_SHA256 must be set to model_sha256 on the ui and replay tasks and on no other."
  }
}

# A provider other than offline needs the key secret, only the worker receives it, and the execution
# role must be allowed to read it or the worker task would fail to start.
run "groq_creates_the_llm_key_secret_and_wires_it_to_the_worker" {
  command = apply

  variables {
    llm_provider = "groq"
  }

  assert {
    condition     = output.llm_api_key_secret_arn != null
    error_message = "A non-offline llm_provider must create the LLM API key secret."
  }

  assert {
    condition = {
      for task, definitions in module.ecs.task_container_definitions :
      task => [for s in jsondecode(definitions)[0].secrets : s.valueFrom if s.name == "FABGUARD_LLM_API_KEY"]
      } == {
      api     = []
      migrate = []
      replay  = []
      seed    = []
      ui      = []
      worker  = [output.llm_api_key_secret_arn]
    }
    error_message = "Only the worker task may receive FABGUARD_LLM_API_KEY, from the LLM key secret."
  }

  assert {
    condition     = contains(module.iam.execution_role_secret_arns, output.llm_api_key_secret_arn)
    error_message = "The execution role must be allowed to read the LLM key secret."
  }

  assert {
    condition     = jsonencode(module.ecs.task_egress_https.internet) == jsonencode(["api", "ui", "worker"])
    error_message = "Behind the NAT without endpoints every task keeps 0.0.0.0/0:443."
  }
}

# Next to the endpoints, the internet rule that remains belongs to the worker, and only because it
# calls an LLM provider.
run "private_aws_endpoints_leave_the_internet_to_an_llm_worker" {
  command = apply

  variables {
    private_aws_endpoints = true
    llm_provider          = "groq"
  }

  assert {
    condition     = jsonencode(module.ecs.task_egress_https) == jsonencode({ internet = ["worker"], endpoints = ["api", "ui", "worker"], s3 = ["api", "ui", "worker"] })
    error_message = "With the endpoints only the worker keeps 0.0.0.0/0:443 when it uses an LLM provider."
  }
}

run "an_llm_provider_needs_internet_egress" {
  command = plan

  variables {
    egress_mode  = "vpc_endpoints"
    llm_provider = "groq"
  }

  expect_failures = [var.llm_provider]
}
