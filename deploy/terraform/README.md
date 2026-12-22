# FabGuard on AWS: Terraform

> **Status: written and statically validated, never applied.** No AWS account was available while
> this was built. Everything below the "What was validated" heading was run on a laptop without
> credentials. Nothing here has created a real resource, so runtime behaviour on Fargate, EFS, RDS
> and the ALB is reasoned from the code and from AWS documentation, not observed. The first real
> `apply` is the first real test; "What is not verified" lists what to watch.

This directory deploys the FabGuard container image to AWS as ECS on Fargate services (API,
worker, and the Streamlit UI, which is off unless you publish it) behind one Application Load
Balancer, with PostgreSQL 16 + pgvector on RDS, shared storage on EFS, secrets in Secrets Manager and
a GitHub Actions pipeline that deploys through OIDC (no stored AWS keys).

**The UI is not published by default.** It has no login of its own, and its task holds database and
API credentials. The load balancer therefore routes only `/v1/*`, `/livez`, `/readyz` and `/health`
to the API and answers 404 for every other path, and the UI service runs no tasks. `expose_ui = true`
publishes it, and Terraform then insists on HTTPS (`certificate_arn`) and an OIDC login in front of
it (`ui_oidc`, an ALB `authenticate-oidc` action). The ALB is plain HTTP unless `certificate_arn` is set, so bearer
tokens cross the network in clear text from `allowed_cidrs` addresses. That has to be chosen: without
a certificate Terraform refuses to plan until `allow_plain_http = true`, which
`terraform.tfvars.example` sets with a comment.

**Nothing creates an incident by itself.** The deployed stack is an API and a worker. The only
process in the image that registers an evidence artifact and posts an event is the replay path
(`replay.register_and_submit`): the UI's Replay view, or `fabguard-replay --submit`. With the UI
unpublished (the default), that is the one-off **`replay` task** (`fabguard-dev-replay`): it needs the
private database and the runs volume on EFS, so it has to run inside the VPC, and a UI running
elsewhere cannot substitute for it (its artifacts would land on a different disk and database, and
the API's `resolve_artifact` would not find them). Step 7 shows the command. External producers can
also post events straight to `/v1/events` with the producer token, once they have an artifact id
that this database and EFS know.

## Architecture

```mermaid
flowchart LR
  user([Operator<br/>allowed_cidrs only]) -->|HTTP, or HTTPS with an ACM cert| alb

  subgraph vpc["VPC 10.20.0.0/16, two AZs"]
    subgraph pub["Public subnets"]
      alb["ALB<br/>/v1/* /livez /readyz /health -> api<br/>/metrics and everything else -> 404<br/>(UI only with expose_ui + OIDC)"]
      nat["NAT gateway<br/>(egress_mode = single_nat)"]
    end
    subgraph priv["Private subnets"]
      api["ECS api<br/>1-3 tasks, autoscaled"]
      ui["ECS ui<br/>Streamlit, 0 tasks unless expose_ui"]
      worker["ECS worker<br/>LangGraph investigations"]
      mig["one-off tasks<br/>migrate (fabguard-init), seed, replay"]
      rds[("RDS PostgreSQL 16<br/>pgvector, encrypted")]
      efs[("EFS<br/>runs/ + data/")]
      cm["Cloud Map<br/>api.fabguard-dev.local"]
    end
  end

  alb --> api
  alb -.->|"expose_ui only"| ui
  ui -->|"private DNS"| cm --> api
  api --> rds
  worker --> rds
  ui --> rds
  mig --> rds
  ui -->|"read-write runs/, read-only data/"| efs
  mig -->|"replay: read-write runs/, read-only data/"| efs
  mig -->|"replay: POST /v1/events"| cm
  api -->|"read-only runs/"| efs
  worker -->|"read-only runs/"| efs
  priv -.->|"image pull, logs, secrets"| nat
  nat -.-> aws[("ECR, CloudWatch Logs,<br/>Secrets Manager, S3")]

  gh["GitHub Actions<br/>deploy-aws.yml (manual)"] -->|"OIDC, GitHub Environment only"| role["deploy role"]
  role --> ecr["ECR<br/>immutable tags, scan on push"]
  role -->|"register task def, update services,<br/>run migrate task"| priv
  cw["CloudWatch alarms (12)<br/>+ EventBridge: task stopped abnormally"] --> sns["SNS topic<br/>(KMS encrypted)"]
```

| Piece | Module | What it is |
| --- | --- | --- |
| Network | `modules/network` | VPC, 2 public + 2 private subnets, flow logs, S3 gateway endpoint, and one NAT gateway, four interface endpoints, or both (`egress_mode`, `private_aws_endpoints`) |
| Registry | `modules/ecr` | One repository, immutable tags, scan on push, KMS, lifecycle policy |
| Database | `modules/database` | RDS PostgreSQL 16, private, encrypted, a generated master password in Secrets Manager (write-only, never in state, does not rotate by itself), 7-day backups, TLS enforced, log groups with retention |
| Secrets | `modules/secrets` | Producer/analyst/reviewer tokens and the three runtime database role passwords (generated ephemerally, never in state), optional LLM key secret |
| Storage | `modules/storage` | EFS with two access points, plus the S3 bucket used once to seed the model and recordings |
| Load balancer | `modules/alb` | ALB, API target group, path rules (404 by default), optional OIDC-protected UI rule, security group restricted to `allowed_cidrs` |
| Compute | `modules/ecs` | Cluster, six task definitions (api, worker, ui, replay, migrate, seed), three services, Cloud Map, security groups, API autoscaling |
| Identity | `modules/iam` | Execution role, one task role per service (and for the replay and seed tasks), GitHub OIDC provider and deploy role |
| Observability | `modules/observability` | Log groups with retention, SNS topic, 12 alarms (13 with the UI published) and an EventBridge rule for abnormally stopped tasks |
| Encryption | `modules/kms` | One customer-managed key with rotation |
| State | `bootstrap/` | S3 bucket for remote state; `envs/dev/` uses it with native locking |

## Decisions that follow from the code

**EFS, not S3, for shared files.** `storage.Database.register_artifact` copies each replay artifact
to `<artifact_root>/objects/<sha256>` with `os.replace` and `chmod 0444`; `resolve_artifact` reads it
back through `pathlib` and re-hashes it. The UI writes (replay, then register); the API (at ingest)
and the worker (at investigation) read. They need one shared POSIX directory. S3 would be a code
change, so EFS is used with the code as it is. The UI's Replay view also loads the model and the raw
recordings (`manifests/*.json` holds relative `data/raw/csv/...` paths); only the UI and the replay
task do that. One file system, two access points pinned to uid/gid 10001:

- `runs/` mounted at `/app/runs`: read-write for the UI and the replay task, **read-only for the API
  and worker** (both the ECS mount flag and the task role grant only `ClientMount`).
- `data/` mounted at `/app/data`, read-only, UI and replay task only.

**Database credentials without putting the password in the URL, and three roles instead of the master
user.** ECS can inject a secret as an environment variable but cannot assemble a URL from parts. Each
task gets `FABGUARD_DATABASE_URL=postgresql+psycopg://<role>@<host>:5432/fabguard` (no password, not
secret) and `PGPASSWORD` from the `database-roles` secret (`<arn>:<kind>_password::`, a JSON secret
that Terraform writes). The role is `fabguard_app` for the API, `fabguard_worker` for the worker and
`fabguard_ui` for the UI and the replay task. They are created by the migrate task from
`deploy/k8s/base/config/runtime_role.sql`, the same script Compose and Kubernetes use, which lists
each role's table privileges: only the API role can insert approvals and tickets and nobody can
update them, the worker writes the pipeline tables and the checkpoints, the UI only registers
artifacts, and none can drop or alter anything. **Only the migrate task holds the RDS master user**
(`PGPASSWORD` from the master secret). The migrate task definition has two containers: `migrate`
(`fabguard-init`, not essential) and then `roles` (`psql` from the pinned pgvector image, essential,
`dependsOn` migrate `SUCCESS`, the SQL arrives in an environment variable and is piped to psql, the
passwords arrive as secrets). The script names no SUPERUSER, REPLICATION or BYPASSRLS attribute,
because the RDS master user is not a superuser and PostgreSQL rejects even `NOSUPERUSER` from a
non-superuser; it checks afterwards that the three roles have none of them (see "What is not
verified"). **The grants travel with the migrate task definition.** Terraform bakes the script into
the `roles` container's `ROLE_SQL` variable when it is applied, and the deploy workflow replaces that
variable with the checked-out file each time it registers the migrate revision, so a release that
adds a table or a write path applies its grants on that deploy without a separate `terraform apply`.
Terraform's own copy is refreshed on its next apply (`terraform.yml` also runs when the file
changes). libpq reads `PGPASSWORD` when the
URL has none. I checked this against the project code: `fabguard-init` (migrations, checkpoint setup,
reference indexing), `fabguard-worker --once` and the SQLAlchemy engine all connect to a
password-authenticated PostgreSQL 16 + pgvector container this way, and `fabguard-init` fails with
`no password supplied` when `PGPASSWORD` is absent. `PGSSLMODE=require` encrypts the connection; it
does not verify the server certificate (the image carries no RDS CA bundle).

**Health checks.** Container health checks and the ALB target groups use `/livez` (process alive),
`/_stcore/health` (UI) and the worker's `/livez` on 9100 (poll-loop progress, not just process liveness). They deliberately do not use `/readyz`:
ECS replaces tasks whose target is unhealthy, so a database failover would put every API task in a
restart loop. `/readyz` (database reachable) is what the deploy workflow smoke-tests through the ALB
after the services are stable, and the API already answers 503 while the database is down, which the
target-5xx alarm catches.

**Service-to-service traffic** from the UI to the API goes over Cloud Map private DNS
(`api.fabguard-dev.local:8000`), not through the public ALB. `/metrics` is never routed by the ALB
(rule priority 10 returns 404); the worker's and API's metrics stay inside the VPC.

**Deployment model.** Terraform creates the task definitions and services once. The deploy workflow
then registers a new revision of each family from the latest active one with only the image swapped
(plus the grants SQL for the migrate family, see "Database credentials"), and updates the service; services ignore `task_definition` drift so `terraform apply` does not roll
back a deploy. Changing task configuration in Terraform registers a new revision but the services
only pick it up on the next deploy. Keep `image_tag` pointing at what is deployed when you apply:
the ui and replay tasks use that tag and the api, worker and migrate tasks use `<image_tag>-slim`,
which the workflow pushes with it.
Services use the deployment circuit breaker with automatic rollback. The worker rolls with a surge
(min healthy 100%, max 200%), like the Kubernetes Deployment: two workers cannot claim the same
delivery (`FOR UPDATE SKIP LOCKED` plus a lease), and a bad image never takes the only worker offline.

**Task hardening.** Every container runs as `10001:10001`, with a read-only root filesystem
(`/tmp` is a tmpfs of mode 1777, 64 MiB or 128 MiB for the UI and replay tasks, counted against the
task memory; the image already points `HOME`, `MPLCONFIGDIR` and Streamlit state there), all Linux capabilities dropped and `initProcessEnabled`. No task has an internet-facing IP.
No secret appears in a task definition's `environment`; they are all `secrets` entries. ECS Exec is
off.

## Prerequisites

- An AWS account and admin-capable credentials for the one-time apply (not needed by CI).
- Terraform >= 1.11 (write-only secret arguments need 1.11; S3 native state locking needs 1.10).
  Validated with 1.17.3.
- The AWS CLI, and Docker only if you build locally.
- A public IP to allow: `curl https://checkip.amazonaws.com`.
- Know whether the account already has a GitHub OIDC provider
  (`aws iam list-open-id-connect-providers`, look for `token.actions.githubusercontent.com`). An
  account holds one per URL, and this configuration creates it by default, so if one exists set
  `create_github_oidc_provider = false` and `existing_github_oidc_provider_arn` to its ARN in
  `terraform.tfvars`. Otherwise the first apply stops with `EntityAlreadyExists`.

## Apply, step by step

All names below assume `environment = "dev"` in `us-east-1`.

**1. Bootstrap the state bucket (once per account and region).**

```bash
cd deploy/terraform/bootstrap
terraform init
terraform apply
terraform output -raw backend_config   # paste into envs/dev/backend.hcl
```

The bootstrap uses local state on purpose; it holds no secrets, only the bucket name.

**2. Configure and create the environment, with every service at zero tasks.**

```bash
cd ../envs/dev
cp terraform.tfvars.example terraform.tfvars      # set allowed_cidrs, github_repository and the OIDC subject (step 3)
cp backend.hcl.example backend.hcl                # paste the bucket and region
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan
terraform apply tfplan
```

`enable_services` defaults to `false` (and `terraform.tfvars.example` sets it explicitly): the image
does not exist in ECR yet, `image_tag` defaults to the placeholder `bootstrap`, and the database has
no schema, so every service is created with zero tasks. Terraform refuses `enable_services = true`
while `image_tag` is still `bootstrap`. `allowed_cidrs` has no default and rejects anything wider than a /8
(IPv4) or a /32 (IPv6), which includes `0.0.0.0/0`, `::/0` and two `/1` halves; a `/8` is still 16
million addresses, so list the narrowest ranges that cover the people who need access.

**3. Let GitHub deploy.** Set the repository variable `AWS_DEPLOY_ROLE_ARN` to
`terraform output -raw github_deploy_role_arn` (Settings, Secrets and variables, Actions, Variables).
Optional variables: `AWS_REGION`, `FABGUARD_ENVIRONMENT`, `AWS_ECR_REPOSITORY`; `FABGUARD_PUBLIC_URL`
is required as soon as the stack has a certificate (the load balancer then redirects port 80, and
the workflow stops with a message that says so rather than rolling back a healthy deploy).

Then create the GitHub Environment the role trusts: Settings, Environments, New environment, named
like `environment` in your tfvars (`dev`). Add yourself as a required reviewer and limit deployment
branches to `main`. The role's trust policy requires two things of the job's token: the subject
`repo:<repository>:environment:dev`, and a `job_workflow_ref` of
`<owner>/<repo>/.github/workflows/deploy-aws.yml@refs/heads/main` (`github_deploy_workflow` and
`github_deploy_refs` in `modules/iam`). So only the deploy workflow as it is on `main` can get AWS
credentials: another workflow file, or a copy of this one on a branch or tag, cannot, even before
the Environment has any rules. What that leaves open is `main` itself. Anyone who can push to
`main` can change the workflow and then deploy, so protect `main` (required reviews) and keep the
required reviewer on the Environment. Both live in GitHub, not in Terraform. On this repository
the Environment `dev` exists and admits only `main`, and a ruleset protects `main`, but neither
asks for a review: `dev` has no required reviewer, the ruleset requires no pull request, and the
owner can bypass it. [GitHub settings](../../docs/DEVOPS.md#github-settings) has the details and
what to switch on before `AWS_DEPLOY_ROLE_ARN` is set. The workflow also refuses a commit that has
no successful CI run.

**The subject's repository part.** GitHub gives repositories created after 15 July 2026 an
immutable subject with numeric IDs, `repo:<owner>@<owner id>/<repo>@<repo id>:environment:dev`;
`job_workflow_ref` keeps names only. Ask which form a repository uses:

```bash
gh api repos/<owner>/<repo>/actions/oidc/customization/sub
```

With `use_immutable_subject` true, set `github_oidc_subject_repository` to what follows `repo:` in
`sub_claim_prefix` (for this repository `Suhas-123-cell@179806462/FabGuard-AI@1370451280`, already
in `terraform.tfvars.example`). Otherwise leave it unset and the subject uses `github_repository`.
A wrong form fails closed: the workflow cannot assume the role.

**What the deploy role can reach.** Treat it as equal to the stack's most sensitive credentials.
Its policy is scoped by resource (this ECR repository and the mirror, these three services, the
migrate family, this environment's roles), but it can register any task definition
(`ecs:RegisterTaskDefinition` accepts only `*`), pass the shared execution role and every task role
to it, and run any revision of the migrate family or roll the services to a new one. The execution
role reads every injected secret, including the database master password and the three role
tokens. A job that assumes the deploy role can therefore run code of its choosing with the master
database credentials and all of those secrets. The policy does not constrain the image or command
of what it registers. It can also open the load balancer to any address:
`ec2:AuthorizeSecurityGroupIngress` on the ALB security group is there so the workflow can admit
the runner's `/32` for the smoke test, and the policy does not limit the range or the port, so a
job that assumes the role can add `0.0.0.0/0` and undo `allowed_cidrs`. The trust conditions above,
and the protection of `main` and the Environment, are the control.

**4. Seed the model and recordings onto EFS.** The model is not in git and the recordings are 811 MB;
they go through the seed bucket once. Only the replay task (step 7) and a published UI read them, so
skip this step if you will only post events from your own producer.

```bash
# Still in deploy/terraform/envs/dev, where terraform output works; the files are at the repo root.
REPO=$(git rev-parse --show-toplevel)
BUCKET=$(terraform output -raw seed_bucket_name)
aws s3 cp "$REPO/runs/uored-v5-seed17/model.joblib"        "s3://$BUCKET/runs/uored-v5-seed17/"
aws s3 cp "$REPO/runs/uored-v5-seed17/model.joblib.sha256" "s3://$BUCKET/runs/uored-v5-seed17/"
aws s3 sync "$REPO/data/raw/csv" "s3://$BUCKET/data/raw/csv"

aws ecs run-task --cluster fabguard-dev --task-definition fabguard-dev-seed \
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "$(terraform output -raw run_task_network_configuration)"
# watch /fabguard/dev/seed in CloudWatch Logs until the task stops with exit code 0
```

The model is a pickle: loading it runs code, and the UI and replay tasks can write the EFS access
point it sits on, so the `.sha256` file beside it only catches corruption. Pin the digest outside
that directory: set `model_sha256` in `terraform.tfvars` to the 64 hexadecimal characters in
`runs/uored-v5-seed17/model.joblib.sha256` and apply. Both tasks then get `FABGUARD_MODEL_SHA256` and
check the model against it. It defaults to unset, which leaves the sidecar check only. The pin and
the model must be changed together. The access point itself is still read-write for those two tasks
(replay writes `runs/replays` through it); a separate read-only access point for the model would
remove that and is not built.

**5. First deploy.** Run the "Deploy to AWS" workflow (Actions tab, Run workflow, branch `main`). It
builds both image targets and pushes them to ECR as `sha-<commit>` (everything: the ui and replay
tasks) and `sha-<commit>-slim` (no UI and no detector stack: the api, worker and migrate tasks),
runs the migration task (`fabguard-init`, then the `roles` container that creates the three
database roles) and waits for both exit codes, registers new revisions and updates the services.

The `roles` container needs `psql`, from the pinned pgvector image. By default
(`mirror_database_client_image = true`) Terraform creates a second ECR repository,
`fabguard-mirror`, and points the container at `<mirror>@<digest of the pin>`. Before the migration
the workflow checks that the digest is in the mirror and, if it is not, copies it from Docker Hub
with `docker buildx imagetools create`, which keeps the digest. That happens on the GitHub runner,
once per pin, so a deploy does not pull from Docker Hub inside the VPC and does not share its
anonymous pull limit through the NAT address. Copying an image by digest and keeping it was checked
against a local registry; the workflow step itself has not run. Set
`mirror_database_client_image = false` to pull from Docker Hub on every deploy instead, which needs
internet egress for the worker security group the task runs in.

**With `egress_mode = "vpc_endpoints"` the seed task (step 4) does not work out of the box**: its
AWS CLI image comes from `public.ecr.aws`, which has no route. Copy it by digest into an ECR
repository of your own, then set `seed_image` and `mirrored_image_repository_arns` (the repository
ARN; pull permission only) in `terraform.tfvars` and apply before step 4. The psql image needs no
such copy (the mirror above serves it); `database_client_image`, which must end in
`@sha256:<64 hex characters>`, is only for a psql image of your own. `terraform.tfvars.example` shows
the values. The mock apply covers how these variables are wired; none of it was run on AWS. With
`enable_services = false` every
service has zero tasks, so the workflow skips the smoke test and says so in the log.

**6. Turn the services on.** Set `enable_services = true` and `image_tag` to the tag the workflow
pushed (shown in its summary), then `terraform apply`. After that apply, run the deploy workflow
once more (the images are already in ECR, so it reuses the tags) to get the gated rollout, the
circuit-breaker check and the `/readyz` smoke test: step 5 skips the smoke test because the desired
count is 0, and a plain `terraform apply` does not wait for steady state. Later deploys are just
the workflow, started by hand from the Actions tab. It is not triggered by a release: a release that `release.yml` creates
with `GITHUB_TOKEN` does not start other workflows, and a deploy should be a decision anyway.

**7. Create an incident, and use it.**

```bash
terraform output app_url
aws secretsmanager get-secret-value --secret-id "$(terraform output -raw role_tokens_secret_arn)" \
  --query SecretString --output text      # {"producer": ..., "analyst": ..., "reviewer": ...}

# Replay one recording from the seeded dataset: scores it with the model on EFS, writes the evidence
# artifact, registers it in the database and posts the event to the API over Cloud Map.
# (uored-ea1d6c921bbd8312 is the second entry of manifests/uored_vafcls_v5.json; any recording_id there works.)
aws ecs run-task --cluster fabguard-dev --task-definition fabguard-dev-replay \
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "$(terraform output -raw replay_task_network_configuration)" \
  --overrides '{"containerOverrides":[{"name":"replay","command":["fabguard-replay","uored-ea1d6c921bbd8312","--submit"]}]}'
# the JSON result, including the submission, is in /fabguard/dev/replay in CloudWatch Logs
```

The worker then investigates the incident, and `GET /v1/incidents/<id>` with the analyst token shows
the report. Approval is the reviewer token on the API. The task runs in the UI security group and
needs steps 4 and 6 first (model and recordings on EFS, API running). The deploy workflow registers a
new revision of the replay family after the rollout and its smoke test have passed (a rolled-back
image never becomes the latest one); the command above uses the latest one. The
operator running it needs `ecs:RunTask` and `iam:PassRole` (the GitHub deploy role's `RunTask` covers
only the migrate family, so the replay task is a manual, human-started action; see "What the deploy
role can reach" under step 3 for how much that family alone allows). The UI is not published (see the top of this file); to
publish it set `expose_ui` and `ui_oidc`. To use a real LLM provider, set
`llm_provider = "groq"` (needs `egress_mode = "single_nat"`), apply, put the key with
`aws secretsmanager put-secret-value`, then redeploy.

## Day two

- **Deploy:** the workflow. It rolls every updated service back to its previous revision if the
  rollout does not finish (a service's circuit breaker rolled it back, a service never reached
  `COMPLETED`, or the `services-stable` waiter gave up: 40 checks 15 seconds apart, about 10
  minutes) or if the post-deploy `/readyz` smoke test fails, so the stack is not left on a mix of
  images. If the rollback itself fails, the job prints each service's current task definition and
  the services are on mixed revisions until someone runs `aws ecs update-service` (the workflow
  has not been run against a real account, so none of this has been observed). The smoke test needs the
  GitHub runner to reach the ALB, so the workflow temporarily adds the runner's `/32` to the ALB
  security group and removes it afterwards. The deploy role can edit only that one group, but any
  rule in it: the policy cannot hold the workflow to a `/32` (step 3, "What the deploy role can
  reach"). Both images are Trivy-scanned, and `scripts/check_images.sh` imports in each the
  modules its tasks run (the API, the worker and init in `slim`; the detector stack, replay and
  the monitor in the full image), before either is pushed to ECR.
- **Migrations are forward-only, and a rollback does not undo them.** The migration task runs first
  and nothing reverses it: the rollback step, and the ECS circuit breaker, put back the previous
  task definitions of the services only. During every rollout the previous API and worker also run
  against the new schema, and after a rollback they keep running against it. Each migration must
  therefore stay compatible with the image it replaces (expand, then contract: add nullable columns,
  tables and indexes in one release; drop or tighten them in a later one, once no running image
  needs the old shape). "Rolls back to the previous revisions" means exactly that, not a restore of
  the database; a bad schema change is repaired with a new forward migration or from the RDS backup.
- **Rotate role tokens:** bump `role_token_version`, apply, redeploy. Running tasks keep the old
  tokens until replaced.
- **Database password:** it is generated by Terraform (an ephemeral `random_password` handed to RDS
  through the write-only `password_wo`, and to Secrets Manager through `secret_string_wo`), so it
  never rotates by itself. An RDS-managed master secret would: AWS rotates those on a schedule
  (about weekly), the tasks read `PGPASSWORD` once at start and the health checks use `/livez`,
  which never touches the database, so after a rotation every task would keep running and keep
  failing its connections until someone redeployed. To rotate on purpose, bump
  `database_password_version`, apply, and redeploy the services right away (the deploy workflow, or
  `aws ecs update-service --force-new-deployment`); until then new connections from running tasks
  fail. Only the migration task connects as the RDS master user; the services and the replay task
  connect as their own data-only roles (see "Database credentials" above).
- **Rotate the runtime role passwords:** bump `database_role_password_version`, apply, run the
  migrate task (its `roles` container sets the new passwords on the roles from the secret) and
  redeploy the services; until then new connections from running tasks fail.
- **A failed first apply can leave the database password and its secret out of step.** The password
  is a new ephemeral value on every apply, and it is written to RDS and to the Secrets Manager secret
  only when `database_password_version` changes. The secret version now waits for the instance, so a
  first apply that fails while creating the instance leaves no secret behind and the retry is
  consistent. The opposite failure (the instance was created, then writing the secret failed) cannot
  be ordered away: the next apply would put a different password in the secret than the one RDS has,
  and every task, including the migration task, would fail with an authentication error. After any
  partially failed first apply, bump `database_password_version` and apply again: that writes one new
  password to both. (Unobserved: nothing here has been applied.)
- **Alarms and stopped tasks:** the 12 CloudWatch alarms use AWS-native metrics. A task that crashes,
  is OOM-killed, fails to start or fails its health check stops emitting data, which those alarms
  read as "not breaching", so an EventBridge rule on `ECS Task State Change` (stopped with a
  non-zero exit, `TaskFailedToStart`, or "Task failed ...") publishes to the same SNS topic. A
  service that is scaled to zero deliberately produces no such event, and nothing alarms on it.
- **Pause spending:** `enable_services = false` removes the Fargate line (about $27) but not the
  ALB, NAT gateway or RDS.
- **Fargate Spot for the worker:** `worker_use_spot = true`. An interrupted investigation is
  re-claimed after its lease expires.

## Destroy

```bash
cd deploy/terraform/envs/dev
# Protections and retention are applied state, so relax them first:
terraform apply -var deletion_protection=false -var skip_final_snapshot=true \
                -var destroy_data_on_teardown=true -var enable_services=false
terraform destroy -var deletion_protection=false -var skip_final_snapshot=true \
                  -var destroy_data_on_teardown=true
```

(Pass the same `-var` flags or edit `terraform.tfvars`.) The KMS key enters a 7-day deletion
window. One log group outlives the destroy: `RDSOSMetrics`, which RDS Enhanced Monitoring (on by
default here, `monitoring_interval_seconds = 60`) creates by itself. It is one group per account
and region shared by every RDS instance, so this configuration does not own it: it has no
retention period and no customer-managed key unless you set them, and it stays after
`terraform destroy`. Set a retention on it by hand, or set `monitoring_interval_seconds = 0` to
never create it. The state bucket is separate: `terraform apply -var force_destroy=true` then
`terraform destroy` in `bootstrap/`. If you keep the final snapshot, delete it by hand before a
re-create, because its name (`fabguard-dev-final`) is fixed.

## Monthly cost estimate (dev configuration, always on)

The table assumes `enable_services = true`, which is what you set after the first deploy; the variable
defaults to `false`, with every service at zero tasks, so a fresh apply costs less (see the lever below).

List prices for **us-east-1, Linux/x86 Fargate, 730 hours/month**, as I recall them. They were
**not** fetched from the AWS Pricing API (there is no AWS access here), they exclude tax and free
tier, and task sizes (0.25 vCPU for the API, 0.5 vCPU for worker and UI) are starting points that
were not load-tested or memory-profiled. Check against the AWS Pricing Calculator before relying on
them.

| Line item | Assumption | USD / month |
| --- | --- | ---: |
| Fargate api | 1 task, 0.25 vCPU, 0.5 GiB | 9.01 |
| Fargate worker | 1 task, 0.5 vCPU, 1 GiB | 18.02 |
| Fargate ui | none by default (`expose_ui = false`); 18.02 when published | 0.00 |
| ALB hours | $0.0225/h | 16.43 |
| ALB LCUs | about 0.1 LCU average | 0.58 |
| NAT gateway hours | one gateway, $0.045/h | 32.85 |
| NAT data processing | 5 GB at $0.045 | 0.22 |
| Public IPv4 addresses | 3 (two ALB, one NAT) at $0.005/h | 10.95 |
| RDS PostgreSQL | db.t4g.micro, single-AZ, $0.016/h | 11.68 |
| RDS storage | 20 GB gp3 at $0.115 (backups within allocated size) | 2.30 |
| RDS enhanced monitoring logs | estimate | 0.10 |
| EFS | about 1 GB, backup, elastic throughput; estimate | 0.50 |
| Secrets Manager | 3 secrets at $0.40 (master, database roles, role tokens) | 1.20 |
| KMS | 1 customer key plus requests | 1.10 |
| CloudWatch Logs | about 1 GB ingested; estimate | 0.60 |
| CloudWatch alarms | 12 at $0.10 (the EventBridge rule is free) | 1.20 |
| ECR | about 1.5 GB; image size not measured | 0.15 |
| S3 seed bucket | about 1 GB | 0.02 |
| Cloud Map | private namespace plus one instance; estimate | 0.60 |
| **Total** | | **about 108** |

Levers (same assumptions):

- `enable_services = false` (the default): minus 27.03, about **80**. Publishing the UI adds 18.02 back.
- `egress_mode = "vpc_endpoints"`: removes the NAT gateway and its address (minus 36.73) and adds four
  interface endpoints in two AZs (4 x 2 x $0.01 x 730 plus about $0.05 data = plus 58.45): net
  **plus about 22**, so single NAT is the cheaper choice at this size. Endpoints remove the internet
  path entirely, so the worker can then only use `llm_provider = "offline"`.
- `private_aws_endpoints = true` (with `single_nat`): adds the same four interface endpoints next to
  the NAT gateway, plus about **58** a month, so that the task security groups can reach ECR,
  CloudWatch Logs and Secrets Manager through the endpoints and S3 through its gateway prefix list,
  and only a worker with a non-offline `llm_provider` keeps a `0.0.0.0/0:443` rule. Without it every
  task security group allows `0.0.0.0/0:443`: the AWS APIs sit behind the NAT gateway at public
  addresses, which a security group cannot name, and the image pull and the secret injection run on
  the task's own network interface. The seed task image comes from `public.ecr.aws` through the
  worker security group, so with this option (or `vpc_endpoints`) mirror it into your ECR first
  (step 5).
- `cpu_architecture = "ARM64"`: Fargate Graviton is cheaper, but needs a `linux/arm64` image and a
  change to the platform in `deploy-aws.yml` (it builds `linux/amd64` only).
- `worker_use_spot = true`: Spot pricing on the worker's 18.02; the discount varies.
- `egress_mode = "vpc_endpoints"` also removes the path to `public.ecr.aws` (the seed task image):
  mirror it into your own ECR repository and set `seed_image` and `mirrored_image_repository_arns`
  (step 5) before the seed step, or run it with `single_nat` first and switch afterwards. The psql
  image of the `roles` container is served from `fabguard-mirror` by default and needs no such
  step. Not out of the box, and not run.
- `db_multi_az = true` roughly doubles the instance line (11.68).
- Not in the table: data transfer out beyond the free allowance, `container_insights = true`
  (custom metrics per task), ALB access logs, a WAF, Route 53 or ACM (ACM public certificates are
  free).

## Security posture and the scanner exceptions

- **Ingress:** the ALB security group admits only `allowed_cidrs`; the variable has no default and
  an entry wider than /8 (IPv4) or /32 (IPv6) fails validation (so `0.0.0.0/0`, `::/0` and a pair
  of `/1` halves are all rejected; the check is on the prefix length, not on who the range is).
  The API trusts `X-Forwarded-For` only from the public subnets (`FORWARDED_ALLOW_IPS`), so its
  access log carries the caller's address as `client`; ALB access logs are still off. Tasks accept traffic only from the ALB (and the UI to the
  API). RDS and EFS accept traffic only from the task security groups.
- **Egress:** each task security group may reach the database (5432), EFS (2049) and, for the UI,
  the API (8000). On 443, `egress_mode = "vpc_endpoints"` and `private_aws_endpoints = true` allow only
  the interface endpoints and the S3 prefix list, plus `0.0.0.0/0` for the worker alone and only when
  `llm_provider` is not `offline`. In the default `single_nat` mode without those endpoints every task
  security group still allows `0.0.0.0/0:443`, because the AWS APIs are public addresses behind the
  NAT gateway; the NAT route is the same for every task, and only the security group could narrow it.
  The Kubernetes production overlay is tighter than that default (it limits internet egress to the
  worker).
- **Encryption:** RDS, EFS, ECR, Secrets Manager, the seed bucket, the log groups this
  configuration creates and the SNS topic use one customer-managed key with rotation. (The
  account-wide `RDSOSMetrics` group that Enhanced Monitoring writes to is not one of them; see
  Destroy.) TLS is required to RDS (`rds.force_ssl`), EFS (file
  system policy, plus TLS in the mount) and S3 (bucket policy).
- **Plain HTTP in dev, only when chosen:** without `certificate_arn` the ALB serves HTTP on 80, so
  bearer tokens cross the internet unencrypted, restricted to your CIDR. `allow_plain_http`
  defaults to false, and the plan fails until it is true or a certificate is set; the example
  tfvars sets it. Set `certificate_arn` for HTTPS (TLS 1.3/1.2 policy; port 80 then only redirects).
- **The UI is not published and holds fewer credentials.** `expose_ui` defaults to false, and
  publishing it requires HTTPS and an OIDC login (checked in the variable validation and again as a
  precondition on the listener rule). The UI task gets the producer and analyst tokens and the
  database password; the replay task gets the producer token and the database password; the reviewer token only with `ui_allow_approve = true`, which also turns on an
  Approve button that anyone past the login can use. The worker gets no role token.
- **Identity:** one execution role (reads exactly the injected secrets, pulls from this repository,
  writes these log groups), one task role per service with only EFS access scoped to access points,
  and a GitHub deploy role trusted only for a job whose OIDC subject is
  `repo:<repository>:environment:<environment>` (step 3) and whose `job_workflow_ref` is `deploy-aws.yml` at
  `refs/heads/main` (so another workflow file, another branch, a tag or a pull request cannot assume
  it). It can push to this ECR repository and the mirror, register task
  definitions, update these three services, run the migration task, pass these roles to ECS, read
  the migration log group and edit the ALB security group. `RegisterTaskDefinition`,
  `DescribeTaskDefinition` and `DescribeLoadBalancers` accept only `*` as a resource. That adds up to
  the database master credentials and every injected secret; see "What the deploy role can reach"
  in step 3.
- **Role token values, the database role passwords and the database master password** never enter the plan or state: ephemeral
  `random_password` resources feed write-only `secret_string_wo` and `password_wo` arguments. The
  one secret that does reach the state is the OIDC client secret, and only when `expose_ui` is on.

Checkov reports 0 failed checks. 29 check results are skipped (Checkov 3.4.15 on this tree: 445
passed, 0 failed, 29 skipped). Each has its reason in a `# checkov:skip` comment next to the
resource (`grep -rn --include='*.tf' "checkov:skip" deploy/terraform` finds 28 comments; `CKV_AWS_338` has two comments
and three skipped results, the others one result per comment):

| Skipped check | Where | Why |
| --- | --- | --- |
| CKV_AWS_109, 111, 356 | KMS key policy | Account-root statement that enables IAM policies; `*` means "this key" |
| CKV_AWS_161 | RDS | Password auth with per-role passwords (the master password only in the migrate task); IAM DB auth needs application changes (the code would have to mint short-lived tokens) |
| CKV_AWS_353 | RDS | Performance Insights is a variable, off by default (support for db.t4g.micro unconfirmed) |
| CKV_AWS_157 | RDS | Multi-AZ is the `db_multi_az` variable, off in dev for cost |
| CKV_AWS_2, 103, CKV2_AWS_20 | ALB | Dev default is HTTP without a certificate; with one, 80 redirects to 443 |
| CKV_AWS_378 | Target groups | Plain HTTP between ALB and tasks inside private subnets |
| CKV_AWS_91, CKV2_AWS_28 | ALB | No access-log bucket and no WAF in dev; listed under "not covered" |
| CKV_AWS_65 | ECS cluster | Container Insights is off by default (variable) because of custom-metric cost |
| CKV_AWS_97 | Task definitions | False positive: `transit_encryption = "ENABLED"` is set, in a dynamic block the check does not evaluate (confirmed in the rendered plan) |
| CKV_AWS_338 | VPC flow log group, RDS log groups | 14 days (flow logs, rejected traffic only) and `log_retention_days` (30), dev cost choice |
| CKV2_AWS_57 | Secrets | Rotation would change tokens or the database password under running tasks; rotate on demand by bumping a version (tokens, database) or at the provider (LLM key) |
| CKV_AWS_18, 144, CKV2_AWS_62 | Seed and state buckets | No logging bucket, replication or event notifications for write-once or reproducible data |
| CKV_AWS_145 | State bucket | SSE-S3 instead of a customer key (state is only readable via IAM) |

A second scanner, Trivy (`trivy config`, in `make tf-scan` and the `trivy config` job of
`terraform.yml`), reports no HIGH or CRITICAL findings once three accepted
ones carry a `# trivy:ignore` with reason (internet-facing ALB restricted by security group, HTTP
dev listener, SSE-S3 on the state bucket); its LOW/MEDIUM findings are the same accepted items.

## What was validated

Run from the repository root on macOS (arm64), without AWS credentials, with Terraform 1.17.3,
TFLint 0.66.0 (aws ruleset 0.50.0), Checkov 3.4.15 and Trivy 0.77.0, all from Docker images. The
commit each result was observed on, and the GitHub run of the same checks, are in one table in
[docs/DEVOPS.md](../../docs/DEVOPS.md#last-verified); this page does not repeat them.

| Check | Command | Result |
|---|---|---|
| Format and schema | `make tf-validate` (fmt, then init and validate for `bootstrap/` and `envs/dev`) | both roots valid; `envs/dev` warns that `failure_threshold` is deprecated (see `modules/ecs`) |
| Mock apply | `terraform test` in `envs/dev` (part of `make tf-validate` and of `terraform.yml`) | 19 runs pass |
| No-diff plan | `make tf-nodiff` (also a job of `terraform.yml`): the locked aws provider plans the Cloud Map namespace and service against a hand-written applied state, with `-refresh=false` and no network | no changes; the control with an empty `health_check_custom_config {}` forces replacement |
| Lint | `make tf-scan`, first step: `tflint --init && tflint --recursive` in `deploy/terraform` | no issues |
| Policy scan | `make tf-scan`, second step: Checkov, `--framework terraform` | 445 passed, 0 failed, 29 skipped |
| Misconfiguration scan | `make tf-scan`, third step: `trivy config --severity HIGH,CRITICAL` with the checks built into Trivy 0.77.0 | 0 findings |
| Workflows | `make lint-workflows` (actionlint with shellcheck) | no findings |

What each of these can and cannot see:

- **`validate`, and a plan, never evaluate a value the provider computes.** The database address,
  every ARN, repository URLs and the rendered `container_definitions` are "known after apply", so
  an expression that indexes, parses or interpolates one is checked for type and nothing else. An
  output that indexed an empty list (`master_user_secret[0]`, on an instance that has no
  RDS-managed secret) passed validate, the offline plan and four reviews, and would have failed the
  first real apply.
- **The mock apply closes part of that gap.** `envs/dev/tests/wiring.tftest.hcl` applies the whole
  root against mock providers, so every computed attribute has a value and those expressions run.
  It fails on the output bug above. Its 17 runs, and 2 in
  `iam_inputs.tftest.hcl`, cover:
  - the deploy role's `sub` condition with `github_oidc_subject_repository` set, and
    `job_workflow_ref` unchanged by it; a value without IDs, or naming another repository, refused;
  - the defaults: the `roles` container pulls the pinned psql image from the mirror by digest, the
    seed task is not root, one plain-HTTP listener, no LLM key secret, the worker on `FARGATE`;
  - `mirror_database_client_image = false` (psql from Docker Hub), and `enable_services = true`
    refused on the placeholder tag and accepted on a pushed one (slim and full images);
  - the published UI (`expose_ui` with a certificate and OIDC settings), which evaluates the
    listener rules and the load balancer's egress to the identity provider;
  - `egress_mode = "vpc_endpoints"`: no NAT gateway, the four interface endpoints and the S3 prefix
    list, task security groups with 443 only to the endpoints and S3; with images of your own
    (`seed_image`, `database_client_image`, `mirrored_image_repository_arns`) used as written and
    pullable by the execution role; a tag instead of a digest for `database_client_image` refused;
  - `private_aws_endpoints = true`: the endpoints next to the NAT gateway, and no `0.0.0.0/0:443`
    left on any task, or only on the worker with an LLM provider; the default NAT mode keeps it on all;
  - `certificate_arn`: an HTTPS listener on 443 and port 80 only redirecting, without
    `allow_plain_http`; and no certificate with `allow_plain_http = false` refused;
  - `worker_use_spot` (worker on `FARGATE_SPOT`) with `model_sha256` (`FABGUARD_MODEL_SHA256` on the
    ui and replay tasks and no other);
  - `llm_provider = "groq"`: the key secret exists, only the worker task receives it, the execution
    role may read it, and `vpc_endpoints` with a provider is refused.

  The values are invented, and the mock says what a provider returns only where the test file tells
  it to (it sets `master_user_secret = []`, for example): it tests the wiring between modules, not
  AWS. IAM policy documents are data sources, which the mock replaces, so their content is not
  tested here; the test reads the lists that the `iam` module puts into them (`secret_arns`, the
  repositories the execution role may pull from) through module outputs instead.
- **The no-diff plan covers two resources.** `validate` and the mock apply cannot see a resource
  that the provider would change on every later plan; an empty `health_check_custom_config {}` on
  the Cloud Map service did exactly that. `nodiff/check.sh` plans the namespace and service against
  the state the provider's Read would store, written by hand from its source, not taken from AWS.
  No other resource is checked this way.
- **An offline plan of an earlier revision was rendered**, before `allow_plain_http` existed (a
  repeat without a certificate needs `-var allow_plain_http=true`; the variable adds no resource).
  `terraform plan` on `envs/dev` with mock
  access keys, the `skip_*` provider flags, `availability_zones` set (so nothing asks EC2 for
  them) and a local stand-in for the one call that is left, STS `GetCallerIdentity`, gave 139
  resources to add for the default variables, 145 with `egress_mode=vpc_endpoints` and 148 with
  `private_aws_endpoints = true`. That count is a manual offline run, not part of the committed
  tests; the mock apply above covers the same variants for their wiring and security-group rules but
  does not count resources. The stand-in logged that call and no other, and no request went to AWS.
  A plan shows resource counts, security-group rules and IAM documents. It does not show anything
  computed, and it does not prove that AWS accepts what it shows.
- **Checkov and Trivy read the source**, not a plan.

- **Lock files.** `bootstrap/` and `envs/dev/` have committed `.terraform.lock.hcl` files with
  hashes for linux_amd64, linux_arm64, darwin_arm64 and darwin_amd64 (aws 6.75.0, random 3.9.1).
- **Application assumptions** checked locally against PostgreSQL 16 + pgvector in Docker: the
  passwordless URL plus `PGPASSWORD` (above); all six migrations apply (the Compose smoke test runs them against pgvector and checks that every file is recorded in `schema_migrations`), including
  `CREATE EXTENSION vector` and the HNSW index; the image has an empty, root-owned `/app/data` for
  the recordings to be mounted on under a read-only root filesystem; the
  AWS CLI v2.44.1 image runs with a read-only root filesystem and `HOME=/tmp`, which is how the
  seed task is configured.

## What is not verified

- Nothing was applied. Specifically unobserved: the EFS mounts at `/app/runs` and `/app/data`
  under a read-only root filesystem; EFS access-point plus IAM
  authorisation with a deny-only file system policy; the `arn:...:password::` JSON-key secret
  injection; Cloud Map registration of awsvpc tasks; the autoscaling and circuit-breaker behaviour;
  the first run of every alarm.
- The write-only arguments `password_wo` (RDS) and `secret_string_wo` (Secrets Manager) accepted by
  the provider schema (`terraform validate`), but their runtime behaviour on RDS (no replacement of
  the instance when the version is unchanged, the password actually taking effect) is unobserved.
- The EventBridge pattern for abnormally stopped tasks (`$or` on stop code, container exit code and
  stop reason) and the SNS and KMS policies that let EventBridge publish to the encrypted topic.
  They validate and pass Checkov; whether the pattern matches the event ECS really emits for each
  failure mode is untested. Neither policy statement for `events.amazonaws.com` has a condition:
  AWS documents `aws:SourceAccount`, `aws:SourceArn` and `aws:SourceOrgID` as unsupported in the key
  policy for EventBridge-to-encrypted topics, and the older EventBridge user guide said the same of
  conditions in the topic policy (the current page shows none and does not say). Whether a topic
  policy condition would work today was not observed. The trade-off is that a rule in another
  account that knows the topic ARN is not refused and could send false notices to it; to limit the
  publisher again, give the EventBridge target an IAM role instead, which is not built. That a
  notice is delivered at all was not observed.
- `authenticate-oidc` in front of Streamlit (which holds a websocket open) is untested, as is the
  `expose_ui` path as a whole; it is off by default for that reason. The load balancer itself
  calls the identity provider's token and user info endpoints, so with `expose_ui` its security
  group gets HTTPS egress to `0.0.0.0/0` (the provider's addresses are not known in advance; AWS
  uses IPv4 for these calls). The mock apply checks that the rule exists; no login was attempted.
- The deploy role's trust: the OIDC subject GitHub issues for a job that uses `environment:`, and
  the `job_workflow_ref` claim, were not observed in a real token. The repository part of the
  subject is the prefix GitHub's API reports for this repository (step 3). AWS documents
  `token.actions.githubusercontent.com:job_workflow_ref` as a condition key. GitHub documents the
  claim for reusable workflows; that an ordinary job carries it too, set to its own workflow file,
  is widely relied on but is not stated on GitHub's reference page. If a token lacked it, the
  condition would not match and the deploy would fail at the assume-role step, closed.
- The psql mirror: `fabguard-mirror` being created, the workflow's copy step, and ECS pulling the
  image from it by digest. The GitHub provenance attestation and the SBOM artifact of the deploy
  build are likewise unrun.
- The `/tmp` tmpfs of every container. It replaced a task volume, which AWS documents as root-owned
  `0755` when the image declares no `VOLUME`, so uid 10001 could not write it. That Fargate accepts
  the `tmpfs` entry and its `mode=1777` option was not observed. AWS announced tmpfs on Fargate in
  January 2026 and lists it in the task definition parameters for Fargate, while the "task
  definition differences for Fargate" page still calls it unsupported; a rejection would fail the
  apply at task definition registration. Docker with `--read-only` and user 10001 was used to check
  the mount itself: with a root-owned `0755` `/tmp`, `tempfile` and `touch` fail, and with this
  tmpfs they work.
- Performance Insights is off by default because support for the default `db.t4g.micro` was not
  confirmed; it is a variable.
- **pgvector on RDS.** The migrations need `CREATE EXTENSION vector` and an HNSW index (pgvector
  0.5.0 or newer). RDS for PostgreSQL 15.2 and later supports pgvector (see the AWS documentation page on
  extension versions for Amazon RDS for PostgreSQL). The pgvector version RDS ships for the default
  PostgreSQL 16 minor version was not confirmed. The master user is `rds_superuser`, which is allowed to create trusted extensions.
  The migration task is the first real test.
- Task sizes, the cost estimate and the container image size are estimates (above).
- The seed task image is `public.ecr.aws/aws-cli/aws-cli:2.44.1`, now pinned to the multi-arch index
  digest that `docker buildx imagetools inspect` returned for that tag. The same tag was pulled from
  Docker Hub; that the two registries serve identical images was assumed, not checked.
- `PGSSLMODE=require` encrypts the database connection but does not verify the server certificate,
  so a host inside the VPC that could impersonate the database address would not be detected.
  `verify-full` needs the RDS CA bundle in the image and a database to test against; neither was
  done.
- The replay task (step 7) is unobserved: whether `fabguard-replay` finds the model and recordings
  through the two EFS mounts, reaches the API over Cloud Map from the UI security group and gets its
  producer token from the injected secret is reasoned from the code and the plan, as is the
  `--overrides` command. The same applies to the endpoint-scoped egress (`private_aws_endpoints`,
  `vpc_endpoints`): that the image pull, the secret injection and the log delivery work with only
  the endpoint and S3 rules, and not through a missing one (for example an endpoint for a service
  that was not created), has not been observed.
- `deploy-aws.yml` has never run. It passes actionlint (including shellcheck of its scripts); the
  AWS CLI calls, JMESPath queries, the `gh run list` CI gate and IAM permissions are reasoned, not
  exercised. Its post-deploy check calls only `/livez` and `/readyz` through the load balancer: that
  proves the API is up and reaches the database, not that the worker investigates, that the EFS
  artifact path reads, or that the role-token boundary holds. The Trivy scan and the content check
  of the two built images before the push, and the replay family revision, are part of what has
  not run.
- Deploying with every desired count at 0 (step 5) is expected to report a completed rollout so
  the workflow reaches its skip-the-smoke-test branch; not observed.
- **`roles` container against RDS.** `runtime_role.sql` was run as a non-superuser owner that holds
  only CREATEROLE and CREATEDB and owns the database and its tables, on PostgreSQL 16.16 in Docker
  (twice, so it is idempotent as that user), after an earlier form of it that named
  `NOSUPERUSER`, `NOREPLICATION` and `NOBYPASSRLS` was seen to fail for that user with "Only roles
  with the SUPERUSER attribute may change the SUPERUSER attribute". RDS's `rds_superuser` master was
  not observed and may differ from that stand-in; the Compose smoke test and the kind run use a real
  superuser owner.
- **ROLE_SQL replacement in `deploy-aws.yml`.** The `jq` that swaps the variable was run against a
  sample task definition (it replaces the value, leaves the image of the `roles` container alone and
  fails if the variable is missing); `aws ecs register-task-definition` with the result, and ECS
  accepting that size of environment value, were not. The replay family now being registered only
  after the smoke test is likewise unrun.
- **`model_sha256`, `seed_image`, `database_client_image`, `mirrored_image_repository_arns`.** They
  validate, and a standalone Terraform check confirmed that null falls back to the module default
  and that the pin is left out of the task environment when null. No plan was rendered with them
  set, and no AWS pull from a mirror was observed.
- **The seed task as uid 10001.** The AWS CLI image starts and runs `aws s3 sync` as that user on a
  read-only root filesystem in plain Docker (it got as far as the network call). Writing through
  the EFS access points as that user on Fargate was not observed.

## Not covered

HTTPS and a custom domain out of the box (needs your certificate and DNS record); WAF; ALB access
logs; multi-AZ NAT or database by default; RDS Proxy (the worker's advisory locks are session-level,
so a transaction-pooling proxy would be wrong for it); a Prometheus or Grafana stack on AWS (the
metrics endpoints exist but nothing scrapes them here; CloudWatch alarms use AWS-native metrics);
Container Insights, X-Ray or log-based alarms; cross-region disaster recovery; a separate staging or
production environment (`envs/dev` is the template: copy it, change `environment`, and give it its
own state key); least-privilege separation of the Terraform apply role (use an admin role you trust
for the one-time apply); automatic secret rotation handling in the application; image signature
verification at deploy time; and `terraform plan` or `apply` in CI (that would need a plan role, and
deliberately was not added).
