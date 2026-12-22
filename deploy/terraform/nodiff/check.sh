#!/bin/sh
# No-diff check: would a second `terraform plan` of an applied stack still want to change something?
#
# `validate` and the mock-provider tests cannot see this: it needs the real provider's plan logic
# against the state its Read would store. This plans modules/ecs with the locked aws provider against
# a hand-written state, with -refresh=false, -target and mock credentials, so nothing calls AWS
# (`make tf-nodiff` also runs the plan step with --network none). It covers the Cloud Map namespace
# and service only; to cover another resource, add it to write_state and to the -target list.
#
# It also plans a control copy of the module with the empty `health_check_custom_config {}` block,
# which the provider replaces on every plan, so a check that stopped detecting anything fails.
#
# usage: check.sh init|plan WORKDIR      (init downloads the provider; plan needs no network)
set -eu

phase=${1:?usage: check.sh init|plan WORKDIR}
work=${2:?usage: check.sh init|plan WORKDIR}
tf_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
mkdir -p "$work"
work=$(CDPATH='' cd -- "$work" && pwd)

export TF_IN_AUTOMATION=1 TF_PLUGIN_CACHE_DIR="$work/plugins"
export AWS_ACCESS_KEY_ID=mock AWS_SECRET_ACCESS_KEY=mock AWS_EC2_METADATA_DISABLED=true

# The module reads ../../../k8s/base/config/runtime_role.sql, so each copy keeps the repository layout.
prepare() {
  case_dir="$work/$1/deploy"
  rm -rf "${work:?}/$1"
  mkdir -p "$case_dir/terraform/modules" "$case_dir/terraform/root" "$case_dir/k8s/base/config"
  cp -R "$tf_dir/modules/ecs" "$case_dir/terraform/modules/ecs"
  cp "$tf_dir/../k8s/base/config/runtime_role.sql" "$case_dir/k8s/base/config/"
  cp "$tf_dir/envs/dev/.terraform.lock.hcl" "$case_dir/terraform/root/"
  write_root >"$case_dir/terraform/root/main.tf"
}

# Invented values: only name and vpc_id reach the two targeted resources.
write_root() {
  cat <<'HCL'
terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

provider "aws" {
  region                      = "us-east-1"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_region_validation      = true
  skip_requesting_account_id  = true
}

module "ecs" {
  source = "../modules/ecs"

  name                       = "fabguard-dev"
  region                     = "us-east-1"
  vpc_id                     = "vpc-0123456789abcdef0"
  private_subnet_ids         = []
  cluster_name               = "x"
  service_names              = { api = "x", worker = "x", ui = "x" }
  task_families              = { api = "x", worker = "x", ui = "x", replay = "x", migrate = "x", seed = "x" }
  image_repository_url       = "x"
  image_tag                  = "x"
  execution_role_arn         = "x"
  task_role_arns             = { api = "x", worker = "x", ui = "x", replay = "x", seed = "x" }
  log_group_names            = { api = "x", worker = "x", ui = "x", replay = "x", migrate = "x", seed = "x" }
  database_address           = "x"
  database_port              = 5432
  database_name              = "x"
  database_username          = "x"
  database_master_secret_arn = "x"
  database_roles_secret_arn  = "x"
  database_security_group_id = "x"
  role_tokens_secret_arn     = "x"
  efs_file_system_id         = "x"
  efs_security_group_id      = "x"
  efs_runs_access_point_id   = "x"
  efs_data_access_point_id   = "x"
  seed_bucket_name           = "x"
  alb_security_group_id      = "x"
  load_balancer_cidrs        = []
  api_target_group_arn       = "x"
}
HCL
}

# What the provider's Read stores after an apply (v6.75.0, internal/service/servicediscovery).
# $1 is health_check_custom_config: AWS returns failure_threshold 1 when the block was sent, and
# nothing when it was not (the provider does not send an empty block).
write_state() {
  cat <<JSON
{
  "version": 4,
  "terraform_version": "1.17.3",
  "serial": 1,
  "lineage": "00000000-0000-0000-0000-000000000000",
  "outputs": {},
  "resources": [
    {
      "module": "module.ecs",
      "mode": "managed",
      "type": "aws_service_discovery_private_dns_namespace",
      "name": "this",
      "provider": "provider[\"registry.terraform.io/hashicorp/aws\"]",
      "instances": [{ "schema_version": 0, "attributes": {
        "id": "ns-mock",
        "arn": "arn:aws:servicediscovery:us-east-1:123456789012:namespace/ns-mock",
        "name": "fabguard-dev.local",
        "description": "FabGuard service discovery",
        "vpc": "vpc-0123456789abcdef0",
        "hosted_zone": "ZMOCK",
        "region": "us-east-1",
        "tags": null,
        "tags_all": {}
      } }]
    },
    {
      "module": "module.ecs",
      "mode": "managed",
      "type": "aws_service_discovery_service",
      "name": "api",
      "provider": "provider[\"registry.terraform.io/hashicorp/aws\"]",
      "instances": [{ "schema_version": 0, "attributes": {
        "id": "srv-mock",
        "arn": "arn:aws:servicediscovery:us-east-1:123456789012:service/srv-mock",
        "name": "api",
        "description": "",
        "namespace_id": "ns-mock",
        "type": "DNS_HTTP",
        "dns_config": [{ "namespace_id": "ns-mock", "routing_policy": "MULTIVALUE", "dns_records": [{ "ttl": 10, "type": "A" }] }],
        "health_check_config": [],
        "health_check_custom_config": $1,
        "force_destroy": false,
        "region": "us-east-1",
        "tags": null,
        "tags_all": {}
      }, "dependencies": ["module.ecs.aws_service_discovery_private_dns_namespace.this"] }]
    }
  ]
}
JSON
}

# Plans one case. Returns terraform's -detailed-exitcode: 0 no changes, 2 changes, 1 error.
plan() {
  root="$work/$1/deploy/terraform/root"
  write_state "$2" >"$root/terraform.tfstate"
  terraform -chdir="$root" plan -refresh=false -lock=false -input=false -no-color -detailed-exitcode \
    -target=module.ecs.aws_service_discovery_service.api >"$work/$1.plan" 2>&1
}

case $phase in
  init)
    mkdir -p "$TF_PLUGIN_CACHE_DIR"
    prepare current
    prepare control
    module="$work/control/deploy/terraform/modules/ecs/main.tf"
    # Replaces the block, on one line or several, with the empty one.
    awk '
      !skip && /health_check_custom_config[[:space:]]*[{]/ {
        print "  health_check_custom_config {}"
        skip = ($0 !~ /}/)
        next
      }
      skip { skip = ($0 !~ /}/); next }
      { print }
    ' "$module" >"$module.new"
    mv "$module.new" "$module"
    grep -q 'health_check_custom_config {}' "$module" || {
      echo "tf-nodiff: modules/ecs has no health_check_custom_config block to build the control from;" \
        "if that is intended, update the control and the hand-written state in this script" >&2
      exit 1
    }
    for name in current control; do
      terraform -chdir="$work/$name/deploy/terraform/root" init -backend=false -input=false -no-color >/dev/null
    done
    ;;
  plan)
    status=0
    plan current '[{ "failure_threshold": 1 }]' || status=$?
    if [ "$status" -ne 0 ]; then
      cat "$work/current.plan" >&2
      echo "tf-nodiff: modules/ecs would change an applied stack (plan exit $status, see above)" >&2
      exit 1
    fi
    grep -q 'No changes' "$work/current.plan"

    status=0
    plan control '[]' || status=$?
    if [ "$status" -ne 2 ] || ! grep -q 'forces replacement' "$work/control.plan"; then
      cat "$work/control.plan" >&2
      echo "tf-nodiff: the control (empty health_check_custom_config) did not force replacement (plan exit $status)" >&2
      exit 1
    fi
    echo "tf-nodiff: modules/ecs plans no changes; the empty-block control forces replacement"
    ;;
  *)
    echo "usage: check.sh init|plan WORKDIR" >&2
    exit 2
    ;;
esac
