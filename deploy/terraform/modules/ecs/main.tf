locals {
  image = "${var.image_repository_url}:${var.image_tag}"
  # The Dockerfile's `slim` target, which the deploy workflow pushes to the same repository as
  # <tag>-slim: the image without the UI and detector stack, for the three tasks that never
  # import it (api, worker, migrate). The ui and replay tasks run the full image.
  slim_image   = "${local.image}-slim"
  namespace    = "${var.name}.local"
  api_url      = "http://api.${local.namespace}:8000"
  uses_llm_key = var.llm_provider != "offline" && var.llm_api_key_secret_arn != null
  python_probe = "import urllib.request,sys; urllib.request.urlopen(sys.argv[1], timeout=3)"
  efs_volumes  = { runs = var.efs_runs_access_point_id, data = var.efs_data_access_point_id }

  # The three runtime database roles (created by the migrate task from deploy/k8s/base/config/
  # runtime_role.sql, which lists the table privileges of each): one per kind of process, so a
  # compromised worker (it handles LLM output) or the unauthenticated UI cannot write approvals or
  # tickets, and only the migrate task holds the master user. The names are fixed here; the passwords
  # are in the database-roles secret.
  db_roles = {
    api    = "fabguard_app"
    worker = "fabguard_worker"
    ui     = "fabguard_ui"
  }

  # Non-secret configuration. The database URLs have no password: libpq reads PGPASSWORD from the
  # environment, and PGPASSWORD is injected from a secret below (the role's own password for the
  # services, the master password for the migrate task only).
  database_url = { for kind, user in local.db_roles : kind => "postgresql+psycopg://${user}@${var.database_address}:${var.database_port}/${var.database_name}" }

  common_env = {
    FABGUARD_LLM_PROVIDER  = var.llm_provider
    FABGUARD_LLM_MODEL     = var.llm_model
    FABGUARD_LLM_BASE_URL  = var.llm_base_url
    FABGUARD_EMBEDDER      = "hash"
    FABGUARD_LOG_FORMAT    = var.log_format
    FABGUARD_API_URL       = local.api_url
    FABGUARD_ARTIFACT_ROOT = "/app/runs/replays"
    FABGUARD_MODEL         = "/app/runs/uored-v5-seed17/model.joblib"
    PGSSLMODE              = "require" # RDS enforces TLS (rds.force_ssl); the image carries no RDS CA bundle to verify against
  }

  # The model is a pickle that the UI and the replay task load. Their tasks can also write the EFS
  # access point that holds it (replay writes under runs/), so the digest it is checked against must
  # not come from a file beside it. With model_sha256 set, both tasks get it as configuration and
  # ignore the .sha256 sidecar. Unset, the variable is left out entirely (the application would
  # also treat an empty value as unset).
  model_pin_env = var.model_sha256 == null ? {} : { FABGUARD_MODEL_SHA256 = var.model_sha256 }

  # PGPASSWORD per kind of process. `master` is for the migrate task alone.
  db_secret = {
    api    = [{ name = "PGPASSWORD", valueFrom = "${var.database_roles_secret_arn}:api_password::" }]
    worker = [{ name = "PGPASSWORD", valueFrom = "${var.database_roles_secret_arn}:worker_password::" }]
    ui     = [{ name = "PGPASSWORD", valueFrom = "${var.database_roles_secret_arn}:ui_password::" }]
    master = [{ name = "PGPASSWORD", valueFrom = "${var.database_master_secret_arn}:password::" }]
  }
  # The API authenticates callers, so it holds all three role tokens. The UI has no login: it gets
  # the producer and analyst tokens it replays and reads with, and the reviewer token only when
  # ui_allow_approve is set (the app ignores that token otherwise, so it would be a credential that
  # an unauthenticated process holds for nothing).
  token_secret_producer = { name = "FABGUARD_PRODUCER_TOKEN", valueFrom = "${var.role_tokens_secret_arn}:producer::" }
  token_secret_analyst  = { name = "FABGUARD_ANALYST_TOKEN", valueFrom = "${var.role_tokens_secret_arn}:analyst::" }
  token_secret_reviewer = { name = "FABGUARD_REVIEWER_TOKEN", valueFrom = "${var.role_tokens_secret_arn}:reviewer::" }
  api_token_secrets     = [local.token_secret_producer, local.token_secret_analyst, local.token_secret_reviewer]
  ui_token_secrets = concat(
    [local.token_secret_producer, local.token_secret_analyst],
    var.ui_allow_approve ? [local.token_secret_reviewer] : [],
  )
  llm_secret = local.uses_llm_key ? [{ name = "FABGUARD_LLM_API_KEY", valueFrom = var.llm_api_key_secret_arn }] : []

  # Which task security groups keep 0.0.0.0/0:443. With the interface endpoints in place the AWS
  # APIs are reached through them (and S3 through its gateway prefix list), so only a worker that
  # calls an LLM provider needs the internet. Without endpoints the AWS APIs are public addresses
  # behind the NAT gateway, which a security group cannot name, so every task needs the rule.
  internet_https_tasks = (
    var.aws_endpoints_enabled
    ? (var.llm_provider != "offline" ? ["worker"] : [])
    : keys(aws_security_group.task)
  )

  # /tmp is a tmpfs, not a volume: a volume Fargate creates there is root-owned 0755, which uid
  # 10001 cannot write, and only an image that declares VOLUME could change that (the seed and roles
  # containers run other people's images). ECS documents tmpfs for Fargate since January 2026; its
  # "task definition differences for Fargate" page still lists it as unsupported. If AWS rejects it,
  # registering the task definition fails on apply. Its pages count against the task memory.
  tmpfs_mib = { ui = 128, replay = 128 } # 64 for every other task
  tmpfs = { for task, spec in local.task_specs : task => [{
    containerPath = "/tmp"
    size          = lookup(local.tmpfs_mib, task, 64)
    # compose.yaml's tmpfs with the options Docker adds to it by default.
    mountOptions = ["mode=1777", "noexec", "nosuid", "nodev"]
  }] }

  # One table drives all six task definitions so every container gets the same hardening.
  task_specs = {
    api = {
      cpu     = var.api_cpu
      memory  = var.api_memory
      image   = local.slim_image
      command = ["uvicorn", "fabguard.api:create_runtime_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
      port    = 8000
      probe   = "http://127.0.0.1:8000/livez"
      env     = merge(local.common_env, { FABGUARD_DATABASE_URL = local.database_url["api"], FORWARDED_ALLOW_IPS = join(",", var.load_balancer_cidrs) })
      secrets = concat(local.db_secret["api"], local.api_token_secrets)
      mounts  = { runs = { path = "/app/runs", read_only = true } }
      role    = var.task_role_arns["api"]
    }
    worker = {
      cpu     = var.worker_cpu
      memory  = var.worker_memory
      image   = local.slim_image
      command = ["fabguard-worker"]
      port    = 9100
      probe   = "http://127.0.0.1:9100/livez"
      env     = merge(local.common_env, { FABGUARD_DATABASE_URL = local.database_url["worker"], FABGUARD_WORKER_METRICS_PORT = "9100" })
      secrets = concat(local.db_secret["worker"], local.llm_secret)
      mounts  = { runs = { path = "/app/runs", read_only = true } }
      role    = var.task_role_arns["worker"]
    }
    ui = {
      cpu     = var.ui_cpu
      memory  = var.ui_memory
      image   = local.image
      command = ["streamlit", "run", "app.py", "--server.address", "0.0.0.0", "--server.port", "8501"]
      port    = 8501
      probe   = "http://127.0.0.1:8501/_stcore/health"
      env     = merge(local.common_env, local.model_pin_env, { FABGUARD_DATABASE_URL = local.database_url["ui"] }, var.ui_allow_approve ? { FABGUARD_UI_ALLOW_APPROVE = "true" } : {})
      secrets = concat(local.db_secret["ui"], local.ui_token_secrets)
      mounts = {
        runs = { path = "/app/runs", read_only = false }
        data = { path = "/app/data", read_only = true }
      }
      role = var.task_role_arns["ui"]
    }
    # One-off producer: `fabguard-replay <recording> --submit` writes the evidence artifact onto EFS,
    # registers it in the database and posts the event to the API. It is what the UI's Replay view
    # does, and the only thing in the deployed image that can create an incident, so the stack has
    # no way to receive work without it (or the published UI). Run it with `aws ecs run-task` and a
    # command override (README, step 7); it runs in the UI security group, which already reaches the
    # database, EFS and the API.
    replay = {
      cpu     = var.ui_cpu
      memory  = var.ui_memory
      image   = local.image
      command = ["fabguard-replay", "--help"]
      port    = null
      probe   = null
      env     = merge(local.common_env, local.model_pin_env, { FABGUARD_DATABASE_URL = local.database_url["ui"] })
      secrets = concat(local.db_secret["ui"], [local.token_secret_producer])
      mounts = {
        runs = { path = "/app/runs", read_only = false }
        data = { path = "/app/data", read_only = true }
      }
      role = var.task_role_arns["replay"]
    }
    # The only task that holds the master user. Two containers, run in this order: `migrate`
    # (fabguard-init: migrations, extension, checkpoint tables, reference index) and then `roles`
    # (psql: creates the three runtime roles and grants each its tables; it needs the tables, so it
    # waits for `migrate` to exit 0). `migrate` is not essential so that `roles` can depend on its
    # exit code; the task stops when `roles` does. If `migrate` fails, `roles` never starts.
    migrate = {
      cpu     = 256
      memory  = 512
      image   = local.slim_image
      command = ["fabguard-init"]
      port    = null
      probe   = null
      env = merge(local.common_env, {
        FABGUARD_DATABASE_URL = "postgresql+psycopg://${var.database_username}@${var.database_address}:${var.database_port}/${var.database_name}"
      })
      secrets          = local.db_secret["master"]
      mounts           = {}
      role             = null # no AWS API access needed: database passwords arrive as secrets
      extra_containers = [local.roles_container]
    }
    seed = {
      cpu     = 256
      memory  = 512
      image   = var.seed_image
      command = null
      port    = null
      probe   = null
      env = {
        AWS_REGION  = var.region
        HOME        = "/tmp"
        SEED_BUCKET = var.seed_bucket_name
      }
      secrets = []
      mounts = {
        runs = { path = "/mnt/runs", read_only = false }
        data = { path = "/mnt/data", read_only = false }
      }
      role = var.task_role_arns["seed"]
    }
  }

  # The second container of the migrate task. psql comes from the same pinned pgvector image as
  # compose.yaml and Kubernetes. The SQL is the repository's one runtime_role.sql, piped in on stdin:
  # ECS has no ConfigMap. The master password and the three role passwords arrive as secrets and the
  # script reads them from the environment itself, so none is on a command line.
  roles_container = {
    name      = "roles"
    image     = local.database_client_image
    essential = true
    user      = "999:999" # `postgres` in the image
    command   = ["sh", "-c", "printf '%s\\n' \"$ROLE_SQL\" | psql -X -v ON_ERROR_STOP=1 -q -f -"]
    dependsOn = [{ containerName = "migrate", condition = "SUCCESS" }]
    environment = [for n, v in {
      HOME                     = "/tmp"
      PGHOST                   = var.database_address
      PGPORT                   = tostring(var.database_port)
      PGUSER                   = var.database_username
      PGDATABASE               = var.database_name
      PGSSLMODE                = "require"
      FABGUARD_RUNTIME_DB_USER = local.db_roles["api"]
      FABGUARD_WORKER_DB_USER  = local.db_roles["worker"]
      FABGUARD_UI_DB_USER      = local.db_roles["ui"]
      ROLE_SQL                 = file("${path.module}/../../../k8s/base/config/runtime_role.sql")
    } : { name = n, value = v }]
    secrets = concat(local.db_secret["master"], [
      { name = "FABGUARD_RUNTIME_DB_PASSWORD", valueFrom = "${var.database_roles_secret_arn}:api_password::" },
      { name = "FABGUARD_WORKER_DB_PASSWORD", valueFrom = "${var.database_roles_secret_arn}:worker_password::" },
      { name = "FABGUARD_UI_DB_PASSWORD", valueFrom = "${var.database_roles_secret_arn}:ui_password::" },
    ])
  }

  # With a mirror the image is addressed by the upstream digest in our own repository: a copy keeps
  # the digest, so the pin below still names the exact bytes and Docker Hub is not on the deploy path.
  database_client_image = (
    var.database_client_mirror_repository_url == null
    ? var.database_client_image
    : "${var.database_client_mirror_repository_url}@${regex("sha256:[0-9a-f]{64}$", var.database_client_image)}"
  )

  seed_script = <<-EOT
    set -eu
    aws s3 sync "s3://$SEED_BUCKET/runs/" /mnt/runs/ --only-show-errors
    aws s3 sync "s3://$SEED_BUCKET/data/" /mnt/data/ --only-show-errors
  EOT
}

# --- Cluster and service discovery -----------------------------------------------------------------

resource "aws_ecs_cluster" "this" {
  # checkov:skip=CKV_AWS_65: Container Insights bills custom metrics per task and is off by default
  # to keep the dev bill down (variable container_insights). The alarms use the free AWS/ECS
  # service metrics and the application logs go to CloudWatch Logs either way.
  name = var.cluster_name

  setting {
    name  = "containerInsights"
    value = var.container_insights ? "enabled" : "disabled"
  }
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

# The UI reaches the API at api.<name>.local:8000 over private DNS, not through the public ALB.
resource "aws_service_discovery_private_dns_namespace" "this" {
  name        = local.namespace
  description = "FabGuard service discovery"
  vpc         = var.vpc_id
}

resource "aws_service_discovery_service" "api" {
  name = "api"

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.this.id
    routing_policy = "MULTIVALUE"

    dns_records {
      ttl  = 10
      type = "A"
    }
  }

  # ECS reports task health to Cloud Map. The block forces replacement, and an empty one is not sent
  # to AWS and reads back as absent, so every later plan would replace the service (which AWS
  # refuses while tasks are registered). failure_threshold is deprecated (AWS always uses 1), so
  # validate prints a warning, but it is what keeps the block in state. `make tf-nodiff` checks this.
  health_check_custom_config {
    failure_threshold = 1
  }
}

# --- Security groups -------------------------------------------------------------------------------

resource "aws_security_group" "task" {
  for_each    = toset(["api", "worker", "ui"])
  name        = "${var.name}-${each.key}"
  description = "FabGuard ${each.key} tasks"
  vpc_id      = var.vpc_id
  tags        = { Name = "${var.name}-${each.key}" }
}

# Inbound: only the load balancer reaches the API, and the UI only when it is published (expose_ui);
# the UI also calls the API directly.
resource "aws_vpc_security_group_ingress_rule" "api_from_alb" {
  security_group_id            = aws_security_group.task["api"].id
  description                  = "API from the load balancer"
  referenced_security_group_id = var.alb_security_group_id
  from_port                    = 8000
  to_port                      = 8000
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "api_from_ui" {
  security_group_id            = aws_security_group.task["api"].id
  description                  = "API from the UI"
  referenced_security_group_id = aws_security_group.task["ui"].id
  from_port                    = 8000
  to_port                      = 8000
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "ui_from_alb" {
  count                        = var.expose_ui ? 1 : 0
  security_group_id            = aws_security_group.task["ui"].id
  description                  = "UI from the load balancer"
  referenced_security_group_id = var.alb_security_group_id
  from_port                    = 8501
  to_port                      = 8501
  ip_protocol                  = "tcp"
}

# Outbound from the load balancer, owned here because the targets live here.
resource "aws_vpc_security_group_egress_rule" "alb_to_api" {
  security_group_id            = var.alb_security_group_id
  description                  = "To API tasks"
  referenced_security_group_id = aws_security_group.task["api"].id
  from_port                    = 8000
  to_port                      = 8000
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "alb_to_ui" {
  count                        = var.expose_ui ? 1 : 0
  security_group_id            = var.alb_security_group_id
  description                  = "To UI tasks"
  referenced_security_group_id = aws_security_group.task["ui"].id
  from_port                    = 8501
  to_port                      = 8501
  ip_protocol                  = "tcp"
}

# Outbound from tasks: database, EFS and HTTPS (AWS APIs and image pulls, and for the worker the LLM
# provider). With the interface endpoints 443 reaches only the endpoints and S3, plus the internet
# for a worker that uses an LLM provider; without them every task needs 0.0.0.0/0:443 for the AWS
# APIs behind the NAT gateway (see local.internet_https_tasks).
resource "aws_vpc_security_group_egress_rule" "task_to_db" {
  for_each                     = aws_security_group.task
  security_group_id            = each.value.id
  description                  = "PostgreSQL"
  referenced_security_group_id = var.database_security_group_id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "task_to_efs" {
  for_each                     = aws_security_group.task
  security_group_id            = each.value.id
  description                  = "EFS (NFS over TLS)"
  referenced_security_group_id = var.efs_security_group_id
  from_port                    = 2049
  to_port                      = 2049
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "task_https" {
  for_each          = toset(local.internet_https_tasks)
  security_group_id = aws_security_group.task[each.key].id
  description       = "HTTPS to the internet (AWS APIs behind the NAT gateway, or the LLM provider)"
  cidr_ipv4         = "0.0.0.0/0"
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "task_to_endpoints" {
  for_each                     = var.aws_endpoints_enabled ? aws_security_group.task : {}
  security_group_id            = each.value.id
  description                  = "HTTPS to the ECR, CloudWatch Logs and Secrets Manager interface endpoints"
  referenced_security_group_id = var.endpoints_security_group_id
  from_port                    = 443
  to_port                      = 443
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "task_to_s3" {
  for_each          = var.aws_endpoints_enabled ? aws_security_group.task : {}
  security_group_id = each.value.id
  description       = "HTTPS to S3 through the gateway endpoint (ECR image layers, the seed bucket)"
  prefix_list_id    = var.s3_prefix_list_id
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "ui_to_api" {
  security_group_id            = aws_security_group.task["ui"].id
  description                  = "UI to API"
  referenced_security_group_id = aws_security_group.task["api"].id
  from_port                    = 8000
  to_port                      = 8000
  ip_protocol                  = "tcp"
}

# Inbound on the shared database and file system.
resource "aws_vpc_security_group_ingress_rule" "db_from_task" {
  for_each                     = aws_security_group.task
  security_group_id            = var.database_security_group_id
  description                  = "PostgreSQL from ${each.key} tasks"
  referenced_security_group_id = each.value.id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "efs_from_task" {
  for_each                     = aws_security_group.task
  security_group_id            = var.efs_security_group_id
  description                  = "NFS from ${each.key} tasks"
  referenced_security_group_id = each.value.id
  from_port                    = 2049
  to_port                      = 2049
  ip_protocol                  = "tcp"
}

# --- Task definitions --------------------------------------------------------------------------------

resource "aws_ecs_task_definition" "this" {
  # checkov:skip=CKV_AWS_97: False positive. transit_encryption is "ENABLED" in the dynamic volume
  # block below; the check fires anyway because it does not evaluate dynamic blocks.
  for_each = local.task_specs

  family                   = var.task_families[each.key]
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = each.value.role

  runtime_platform {
    cpu_architecture        = var.cpu_architecture
    operating_system_family = "LINUX"
  }

  dynamic "volume" {
    for_each = each.value.mounts
    content {
      name = volume.key
      efs_volume_configuration {
        file_system_id     = var.efs_file_system_id
        transit_encryption = "ENABLED"
        authorization_config {
          access_point_id = local.efs_volumes[volume.key]
          iam             = "ENABLED"
        }
      }
    }
  }

  container_definitions = jsonencode(concat(
    [
      {
        for k, v in {
          name                   = each.key
          image                  = each.value.image
          essential              = each.key != "migrate" # `roles` is the migrate task's essential container
          user                   = "10001:10001"         # seed too: the AWS CLI image defaults to root
          command                = each.key == "seed" ? [local.seed_script] : each.value.command
          entryPoint             = each.key == "seed" ? ["/bin/sh", "-c"] : null
          readonlyRootFilesystem = true
          stopTimeout            = each.key == "worker" ? 60 : null
          environment            = [for n, val in each.value.env : { name = n, value = val }]
          secrets                = each.value.secrets
          portMappings           = each.value.port == null ? null : [{ containerPort = each.value.port, protocol = "tcp" }]
          healthCheck = each.value.probe == null ? null : {
            command     = ["CMD", "python", "-c", local.python_probe, each.value.probe]
            interval    = 15
            timeout     = 5
            retries     = 3
            startPeriod = 30
          }
          # Left out, not empty, for a task without EFS mounts.
          mountPoints = length(each.value.mounts) == 0 ? null : [for vol, m in each.value.mounts : { sourceVolume = vol, containerPath = m.path, readOnly = m.read_only }]
          # Scratch space for the read-only root filesystem (HOME, MPLCONFIGDIR and the Streamlit
          # state all point at /tmp in the image).
          linuxParameters = {
            initProcessEnabled = true
            capabilities       = { drop = ["ALL"] }
            tmpfs              = local.tmpfs[each.key]
          }
          logConfiguration = {
            logDriver = "awslogs"
            options = {
              "awslogs-group"         = var.log_group_names[each.key]
              "awslogs-region"        = var.region
              "awslogs-stream-prefix" = each.key
            }
          }
        } : k => v if v != null
      }
    ],
    # Further containers of the same task get the same hardening and the task's log group; their log
    # streams are <prefix>/<container name>/<task id>.
    [
      for c in try(each.value.extra_containers, []) : merge(c, {
        readonlyRootFilesystem = true
        linuxParameters = {
          initProcessEnabled = true
          capabilities       = { drop = ["ALL"] }
          tmpfs              = local.tmpfs[each.key]
        }
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            "awslogs-group"         = var.log_group_names[each.key]
            "awslogs-region"        = var.region
            "awslogs-stream-prefix" = each.key
          }
        }
      })
    ],
  ))
}

# --- Services ----------------------------------------------------------------------------------------

resource "aws_ecs_service" "api" {
  name            = var.service_names["api"]
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.this["api"].arn
  desired_count   = var.enable_services ? var.api_min_count : 0

  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = 60
  propagate_tags                     = "SERVICE"
  enable_execute_command             = false

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.task["api"].id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = var.api_target_group_arn
    container_name   = "api"
    container_port   = 8000
  }

  service_registries {
    registry_arn = aws_service_discovery_service.api.arn
  }

  # The deploy workflow registers new task definition revisions and updates the service, so
  # Terraform must not revert the revision. The task count is Terraform's baseline: a later apply
  # resets an autoscaled count to api_min_count, which is harmless in dev.
  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [aws_ecs_cluster_capacity_providers.this]
}

resource "aws_ecs_service" "ui" {
  name            = var.service_names["ui"]
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.this["ui"].arn
  # Not published by default (alb expose_ui = false), and then it has no way to be reached, so it
  # runs no tasks. The task definition still exists, so the deploy workflow can roll it like the others.
  desired_count = var.enable_services && var.expose_ui ? var.ui_count : 0

  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = var.expose_ui ? 90 : null
  propagate_tags                     = "SERVICE"
  enable_execute_command             = false

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.task["ui"].id]
    assign_public_ip = false
  }

  dynamic "load_balancer" {
    for_each = var.expose_ui ? [var.ui_target_group_arn] : []
    content {
      target_group_arn = load_balancer.value
      container_name   = "ui"
      container_port   = 8501
    }
  }

  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [aws_ecs_cluster_capacity_providers.this]
}

resource "aws_ecs_service" "worker" {
  name            = var.service_names["worker"]
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.this["worker"].arn
  desired_count   = var.enable_services ? var.worker_count : 0

  capacity_provider_strategy {
    capacity_provider = var.worker_use_spot ? "FARGATE_SPOT" : "FARGATE"
    weight            = 1
  }

  # Start the new worker and wait for it to be healthy before the old one stops, like the Kubernetes
  # surge rollout. Two workers cannot claim the same delivery (SKIP LOCKED plus a lease), and a bad
  # image then never takes the only worker offline: the circuit breaker rolls it back.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  propagate_tags                     = "SERVICE"
  enable_execute_command             = false

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.task["worker"].id]
    assign_public_ip = false
  }

  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [aws_ecs_cluster_capacity_providers.this]
}

# --- API autoscaling ---------------------------------------------------------------------------------

resource "aws_appautoscaling_target" "api" {
  service_namespace  = "ecs"
  scalable_dimension = "ecs:service:DesiredCount"
  resource_id        = "service/${aws_ecs_cluster.this.name}/${aws_ecs_service.api.name}"
  min_capacity       = var.enable_services ? var.api_min_count : 0
  max_capacity       = var.api_max_count
}

resource "aws_appautoscaling_policy" "api_cpu" {
  name               = "${var.name}-api-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension
  resource_id        = aws_appautoscaling_target.api.resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = 60
    scale_in_cooldown  = 300
    scale_out_cooldown = 60

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

resource "aws_appautoscaling_policy" "api_memory" {
  name               = "${var.name}-api-memory"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension
  resource_id        = aws_appautoscaling_target.api.resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = 75
    scale_in_cooldown  = 300
    scale_out_cooldown = 60

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageMemoryUtilization"
    }
  }
}
