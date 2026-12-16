# Remote state in S3 with native locking (use_lockfile needs Terraform 1.10+; no DynamoDB table).
# The bucket comes from ../../bootstrap and is supplied at init time so no account id is committed:
#   terraform init -backend-config=backend.hcl
# See backend.hcl.example. `terraform init -backend=false` skips this block (used by CI).
terraform {
  backend "s3" {
    key          = "fabguard/dev/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}
