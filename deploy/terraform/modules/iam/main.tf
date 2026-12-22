locals {
  ecs_arn_prefix = "arn:${var.partition}:ecs:${var.region}:${var.account_id}"
  cluster_arn    = "${local.ecs_arn_prefix}:cluster/${var.cluster_name}"

  execution_pull_repository_arns = concat([var.ecr_repository_arn], var.mirrored_image_repository_arns)

  github_oidc_provider_arn = (
    var.create_github_oidc_provider
    ? aws_iam_openid_connect_provider.github[0].arn
    : var.existing_github_oidc_provider_arn
  )
}

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    # Confused-deputy guard: only ECS tasks of this account may assume the role.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["${local.ecs_arn_prefix}:*"]
    }
  }
}

# --- Execution role: used by the ECS agent to start a task (pull image, fetch secrets, write logs) ---

data "aws_iam_policy_document" "execution" {
  statement {
    sid       = "EcrAuthToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"] # this action does not support resource-level permissions
  }

  statement {
    sid       = "PullFabguardImage"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
    resources = local.execution_pull_repository_arns
  }

  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [for arn in values(var.log_group_arns) : "${arn}:*"]
  }

  statement {
    sid       = "ReadInjectedSecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = var.secret_arns
  }

  statement {
    sid       = "DecryptSecrets"
    actions   = ["kms:Decrypt"]
    resources = [var.kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["secretsmanager.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${var.name}-ecs-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "execution" {
  name   = "start-tasks"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution.json
}

# --- Task roles: what the application code itself may do. Only EFS (and S3 for the seed task) ---

data "aws_iam_policy_document" "efs_runs_read" {
  statement {
    sid       = "MountRunsReadOnly"
    actions   = ["elasticfilesystem:ClientMount"]
    resources = [var.efs_file_system_arn]
    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [var.efs_runs_access_point_arn]
    }
  }
}

data "aws_iam_policy_document" "efs_ui" {
  statement {
    sid       = "MountRunsReadWrite"
    actions   = ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
    resources = [var.efs_file_system_arn]
    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [var.efs_runs_access_point_arn]
    }
  }

  statement {
    sid       = "MountDataReadOnly"
    actions   = ["elasticfilesystem:ClientMount"]
    resources = [var.efs_file_system_arn]
    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [var.efs_data_access_point_arn]
    }
  }
}

data "aws_iam_policy_document" "seed" {
  statement {
    sid       = "MountBothReadWrite"
    actions   = ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
    resources = [var.efs_file_system_arn]
    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [var.efs_runs_access_point_arn, var.efs_data_access_point_arn]
    }
  }

  statement {
    sid       = "ReadSeedBucket"
    actions   = ["s3:ListBucket"]
    resources = [var.seed_bucket_arn]
  }

  statement {
    sid       = "ReadSeedObjects"
    actions   = ["s3:GetObject"]
    resources = ["${var.seed_bucket_arn}/*"]
  }

  statement {
    sid       = "DecryptSeedObjects"
    actions   = ["kms:Decrypt"]
    resources = [var.kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "task" {
  for_each           = toset(["api", "worker", "ui", "replay", "seed"])
  name               = "${var.name}-task-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "api" {
  name   = "efs-runs-read"
  role   = aws_iam_role.task["api"].id
  policy = data.aws_iam_policy_document.efs_runs_read.json
}

resource "aws_iam_role_policy" "worker" {
  name   = "efs-runs-read"
  role   = aws_iam_role.task["worker"].id
  policy = data.aws_iam_policy_document.efs_runs_read.json
}

resource "aws_iam_role_policy" "ui" {
  name   = "efs-runs-write-data-read"
  role   = aws_iam_role.task["ui"].id
  policy = data.aws_iam_policy_document.efs_ui.json
}

# The replay task does what the UI's Replay view does: it writes artifacts and reads the model and
# the recordings, so it gets the same two mounts.
resource "aws_iam_role_policy" "replay" {
  name   = "efs-runs-write-data-read"
  role   = aws_iam_role.task["replay"].id
  policy = data.aws_iam_policy_document.efs_ui.json
}

resource "aws_iam_role_policy" "seed" {
  name   = "seed-efs-from-s3"
  role   = aws_iam_role.task["seed"].id
  policy = data.aws_iam_policy_document.seed.json
}

# --- GitHub Actions deploy role (OIDC; no long-lived keys) ------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_github_oidc_provider ? 1 : 0
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

locals {
  # The repository as the token's `sub` spells it, which with immutable subjects carries numeric
  # IDs. job_workflow_ref below always uses the names.
  github_subject_repository = coalesce(var.github_oidc_subject_repository, var.github_repository)

  github_workflow_refs = [
    for ref in var.github_deploy_refs :
    "${var.github_repository}/.github/workflows/${var.github_deploy_workflow}@${ref}"
  ]
}

data "aws_iam_policy_document" "github_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [local.github_oidc_provider_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Only jobs of this repository that run in the GitHub Environment named below can assume the
    # role. A branch or tag subject (ref:refs/heads/main, ref:refs/tags/v*) is deliberately not
    # trusted: anyone who can push a tag could then run a modified workflow and deploy. A job only
    # gets the environment subject after the environment's own protection rules pass (required
    # reviewers, and a deployment branch and tag policy), which are configured in GitHub; see the
    # README. Without those rules the environment is a name, not a gate.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${local.github_subject_repository}:environment:${var.github_environment}"]
    }
    # The environment subject alone trusts every workflow file on every branch that names the
    # environment, and until the Environment has protection rules that is any branch. This pins the
    # job to the deploy workflow as it is on main, so a copy of it on another branch, or another
    # workflow file, cannot assume the role. GitHub sets job_workflow_ref on every job to the
    # workflow that defines it (for a reusable workflow, the called one). If a token ever lacked
    # the claim the condition would not match and the role could not be assumed: it fails closed.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:job_workflow_ref"
      values   = local.github_workflow_refs
    }
  }
}

data "aws_iam_policy_document" "github_deploy" {
  # ecs:RegisterTaskDefinition, ecs:DescribeTaskDefinition and elbv2:DescribeLoadBalancers accept
  # only "*" as a resource. Everything that changes running state is scoped to this environment.
  statement {
    sid       = "EcrAuthToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "PushImage"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = concat([var.ecr_repository_arn], var.deploy_push_repository_arns)
  }

  statement {
    sid       = "TaskDefinitions"
    actions   = ["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition"]
    resources = ["*"]
  }

  statement {
    sid     = "RollOutServices"
    actions = ["ecs:DescribeServices", "ecs:UpdateService"]
    resources = [
      for service in values(var.service_names) : "${local.ecs_arn_prefix}:service/${var.cluster_name}/${service}"
    ]
  }

  statement {
    sid       = "RunMigrationTask"
    actions   = ["ecs:RunTask"]
    resources = ["${local.ecs_arn_prefix}:task-definition/${var.task_families["migrate"]}:*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [local.cluster_arn]
    }
  }

  statement {
    sid       = "WatchTasks"
    actions   = ["ecs:DescribeTasks"]
    resources = ["${local.ecs_arn_prefix}:task/${var.cluster_name}/*"]
  }

  statement {
    sid       = "ReadMigrationLogs"
    actions   = ["logs:GetLogEvents"]
    resources = ["${var.log_group_arns["migrate"]}:*"]
  }

  statement {
    sid     = "PassOnlyThisEnvironmentsRoles"
    actions = ["iam:PassRole"]
    resources = concat(
      [aws_iam_role.execution.arn],
      [for role in aws_iam_role.task : role.arn],
    )
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }

  statement {
    sid       = "FindLoadBalancer"
    actions   = ["elbv2:DescribeLoadBalancers"]
    resources = ["*"]
  }

  statement {
    sid       = "TemporarySmokeTestIngress"
    actions   = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
    resources = [var.alb_security_group_arn]
  }
}

resource "aws_iam_role" "github_deploy" {
  name                 = "${var.name}-github-deploy"
  assume_role_policy   = data.aws_iam_policy_document.github_assume.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "github_deploy" {
  name   = "deploy"
  role   = aws_iam_role.github_deploy.id
  policy = data.aws_iam_policy_document.github_deploy.json
}
