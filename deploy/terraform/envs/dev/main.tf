provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = "fabguard-ai"
      Environment = var.environment
      ManagedBy   = "terraform"
      Repository  = var.github_repository
    }
  }
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

data "aws_availability_zones" "available" {
  count = var.availability_zones == null ? 1 : 0
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  name       = "fabguard-${var.environment}"
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  azs        = var.availability_zones != null ? var.availability_zones : slice(data.aws_availability_zones.available[0].names, 0, 2)

  # Names are fixed here (not read back from the ECS module) so the IAM, ECS and alarm modules can
  # reference them without depending on each other.
  cluster_name = local.name
  service_names = {
    api    = "${local.name}-api"
    worker = "${local.name}-worker"
    ui     = "${local.name}-ui"
  }
  task_families = {
    api     = "${local.name}-api"
    worker  = "${local.name}-worker"
    ui      = "${local.name}-ui"
    replay  = "${local.name}-replay"
    migrate = "${local.name}-migrate"
    seed    = "${local.name}-seed"
  }
  log_group_prefix = "/fabguard/${var.environment}"
  uses_llm_key     = var.llm_provider != "offline"
}

module "kms" {
  source     = "../../modules/kms"
  name       = local.name
  account_id = local.account_id
  partition  = local.partition
  region     = var.aws_region
}

module "network" {
  source             = "../../modules/network"
  name               = local.name
  region             = var.aws_region
  vpc_cidr           = var.vpc_cidr
  availability_zones = local.azs
  egress_mode        = var.egress_mode
  kms_key_arn        = module.kms.key_arn

  interface_endpoints_with_nat = var.private_aws_endpoints
}

module "ecr" {
  source       = "../../modules/ecr"
  name         = "fabguard-ai"
  kms_key_arn  = module.kms.key_arn
  force_delete = var.destroy_data_on_teardown
}

# A copy of the pinned psql (pgvector) image for the migrate task's roles container. Every deploy runs
# that task, so without the copy each release would depend on Docker Hub and on its anonymous pull
# limit, which all tasks behind the one NAT address share. The deploy workflow fills the repository.
module "ecr_mirror" {
  count        = var.mirror_database_client_image ? 1 : 0
  source       = "../../modules/ecr"
  name         = "fabguard-mirror"
  kms_key_arn  = module.kms.key_arn
  force_delete = var.destroy_data_on_teardown
}

module "database" {
  source               = "../../modules/database"
  name                 = local.name
  vpc_id               = module.network.vpc_id
  subnet_ids           = module.network.private_subnet_ids
  kms_key_arn          = module.kms.key_arn
  instance_class       = var.db_instance_class
  allocated_storage_gb = var.db_allocated_storage_gb
  multi_az             = var.db_multi_az
  deletion_protection  = var.deletion_protection
  skip_final_snapshot  = var.skip_final_snapshot

  master_secret_name             = "fabguard/${var.environment}/database-master"
  password_version               = var.database_password_version
  secret_recovery_window_in_days = var.destroy_data_on_teardown ? 0 : 7
  log_retention_days             = var.log_retention_days
  performance_insights_enabled   = var.db_performance_insights
}

module "secrets" {
  source             = "../../modules/secrets"
  name               = "fabguard/${var.environment}"
  kms_key_arn        = module.kms.key_arn
  role_token_version = var.role_token_version

  database_role_password_version = var.database_role_password_version
  create_llm_api_key_secret      = local.uses_llm_key
  recovery_window_in_days        = var.destroy_data_on_teardown ? 0 : 7
}

module "storage" {
  source                    = "../../modules/storage"
  name                      = local.name
  vpc_id                    = module.network.vpc_id
  subnet_ids                = module.network.private_subnet_ids
  kms_key_arn               = module.kms.key_arn
  force_destroy_seed_bucket = var.destroy_data_on_teardown
}

module "observability" {
  source                      = "../../modules/observability"
  name                        = local.name
  log_group_prefix            = local.log_group_prefix
  kms_key_arn                 = module.kms.key_arn
  log_retention_days          = var.log_retention_days
  alarm_email                 = var.alarm_email
  cluster_name                = local.cluster_name
  service_names               = local.service_names
  alb_arn_suffix              = module.alb.arn_suffix
  api_target_group_arn_suffix = module.alb.api_target_group_arn_suffix
  ui_exposed                  = var.expose_ui
  ui_target_group_arn_suffix  = module.alb.ui_target_group_arn_suffix
  db_instance_identifier      = module.database.identifier
  db_allocated_storage_gb     = var.db_allocated_storage_gb
}

module "alb" {
  source                     = "../../modules/alb"
  name                       = local.name
  vpc_id                     = module.network.vpc_id
  public_subnet_ids          = module.network.public_subnet_ids
  allowed_cidrs              = var.allowed_cidrs
  certificate_arn            = var.certificate_arn
  enable_deletion_protection = var.deletion_protection
  expose_ui                  = var.expose_ui
  ui_oidc                    = var.ui_oidc
}

module "iam" {
  source                            = "../../modules/iam"
  name                              = local.name
  partition                         = local.partition
  region                            = var.aws_region
  account_id                        = local.account_id
  kms_key_arn                       = module.kms.key_arn
  ecr_repository_arn                = module.ecr.repository_arn
  mirrored_image_repository_arns    = concat(module.ecr_mirror[*].repository_arn, var.mirrored_image_repository_arns)
  deploy_push_repository_arns       = module.ecr_mirror[*].repository_arn
  log_group_arns                    = module.observability.log_group_arns
  secret_arns                       = compact([module.database.master_secret_arn, module.secrets.database_roles_secret_arn, module.secrets.role_tokens_secret_arn, module.secrets.llm_api_key_secret_arn])
  efs_file_system_arn               = module.storage.file_system_arn
  efs_runs_access_point_arn         = module.storage.runs_access_point_arn
  efs_data_access_point_arn         = module.storage.data_access_point_arn
  seed_bucket_arn                   = module.storage.seed_bucket_arn
  cluster_name                      = local.cluster_name
  service_names                     = local.service_names
  task_families                     = local.task_families
  alb_security_group_arn            = module.alb.security_group_arn
  github_repository                 = var.github_repository
  github_oidc_subject_repository    = var.github_oidc_subject_repository
  github_environment                = var.environment
  create_github_oidc_provider       = var.create_github_oidc_provider
  existing_github_oidc_provider_arn = var.existing_github_oidc_provider_arn
}

module "ecs" {
  source                = "../../modules/ecs"
  name                  = local.name
  region                = var.aws_region
  vpc_id                = module.network.vpc_id
  private_subnet_ids    = module.network.private_subnet_ids
  cluster_name          = local.cluster_name
  service_names         = local.service_names
  task_families         = local.task_families
  image_repository_url  = module.ecr.repository_url
  image_tag             = var.image_tag
  model_sha256          = var.model_sha256
  seed_image            = var.seed_image
  database_client_image = var.database_client_image
  # An image the operator names is pulled as written; the mirror serves only the built-in pin.
  database_client_mirror_repository_url = (
    var.mirror_database_client_image && var.database_client_image == null
    ? module.ecr_mirror[0].repository_url
    : null
  )
  cpu_architecture            = var.cpu_architecture
  execution_role_arn          = module.iam.execution_role_arn
  task_role_arns              = module.iam.task_role_arns
  log_group_names             = module.observability.log_group_names
  database_address            = module.database.address
  database_port               = module.database.port
  database_name               = module.database.database_name
  database_username           = module.database.master_username
  database_master_secret_arn  = module.database.master_secret_arn
  database_roles_secret_arn   = module.secrets.database_roles_secret_arn
  database_security_group_id  = module.database.security_group_id
  role_tokens_secret_arn      = module.secrets.role_tokens_secret_arn
  llm_api_key_secret_arn      = module.secrets.llm_api_key_secret_arn
  efs_file_system_id          = module.storage.file_system_id
  efs_security_group_id       = module.storage.security_group_id
  efs_runs_access_point_id    = module.storage.runs_access_point_id
  efs_data_access_point_id    = module.storage.data_access_point_id
  seed_bucket_name            = module.storage.seed_bucket_name
  alb_security_group_id       = module.alb.security_group_id
  load_balancer_cidrs         = module.network.public_subnet_cidrs
  api_target_group_arn        = module.alb.api_target_group_arn
  expose_ui                   = var.expose_ui
  ui_target_group_arn         = module.alb.ui_target_group_arn
  ui_allow_approve            = var.ui_allow_approve
  aws_endpoints_enabled       = module.network.endpoints_enabled
  endpoints_security_group_id = module.network.endpoints_security_group_id
  s3_prefix_list_id           = module.network.s3_prefix_list_id
  llm_provider                = var.llm_provider
  llm_model                   = var.llm_model
  llm_base_url                = var.llm_base_url
  enable_services             = var.enable_services
  api_min_count               = var.api_min_count
  api_max_count               = var.api_max_count
  worker_use_spot             = var.worker_use_spot

  # The services must not start before the load balancer routes to their target groups, the file
  # system has its mount targets, and the roles have their policies. The module only receives IDs
  # and ARNs, which does not make Terraform wait for those resources, so say it explicitly.
  depends_on = [module.alb, module.storage, module.iam]
}
