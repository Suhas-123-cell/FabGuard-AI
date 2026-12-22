# The two rules on github_oidc_subject_repository live in modules/iam, so these runs load that module
# directly: expect_failures can only name an input of the module under test.

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
}

variables {
  name                           = "fabguard-dev"
  partition                      = "aws"
  region                         = "us-east-1"
  account_id                     = "123456789012"
  kms_key_arn                    = "x"
  ecr_repository_arn             = "x"
  log_group_arns                 = { api = "x", worker = "x", ui = "x", replay = "x", migrate = "x", seed = "x" }
  secret_arns                    = []
  efs_file_system_arn            = "x"
  efs_runs_access_point_arn      = "x"
  efs_data_access_point_arn      = "x"
  seed_bucket_arn                = "x"
  cluster_name                   = "x"
  service_names                  = { api = "x", worker = "x", ui = "x" }
  task_families                  = { api = "x", worker = "x", ui = "x", replay = "x", migrate = "x", seed = "x" }
  alb_security_group_arn         = "x"
  github_repository              = "example-owner/example-repo"
  github_oidc_subject_repository = "example-owner@1111/example-repo@2222"
}

run "subject_without_ids_is_refused" {
  command = plan

  module {
    source = "../../modules/iam"
  }

  variables {
    github_oidc_subject_repository = "example-owner/example-repo"
  }

  expect_failures = [var.github_oidc_subject_repository]
}

run "subject_of_another_repository_is_refused" {
  command = plan

  module {
    source = "../../modules/iam"
  }

  variables {
    github_oidc_subject_repository = "someone-else@1111/example-repo@2222"
  }

  expect_failures = [var.github_oidc_subject_repository]
}
