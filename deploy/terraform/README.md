# FabGuard on AWS: Terraform

> **Status: written and statically validated, never applied.** No AWS account was available while
> this was built. Everything below the "What was validated" heading was run on a laptop without
> credentials. Nothing here has created a real resource, so runtime behaviour on Fargate, EFS, RDS
> and the ALB is reasoned from the code and from AWS documentation, not observed. The first real
> `apply` is the first real test; "What is not verified" lists what to watch.

This directory deploys the FabGuard container image to AWS as three ECS on Fargate services (API,
worker, Streamlit UI) behind one Application Load Balancer, with PostgreSQL 16 + pgvector on RDS,
shared storage on EFS, secrets in Secrets Manager and a GitHub Actions pipeline that deploys
through OIDC (no stored AWS keys).

## Architecture

```mermaid
flowchart LR
  user([Operator<br/>allowed_cidrs only]) -->|HTTP, or HTTPS with an ACM cert| alb

  subgraph vpc["VPC 10.20.0.0/16, two AZs"]
    subgraph pub["Public subnets"]
      alb["ALB<br/>/ -> ui, /v1/* /livez /readyz -> api<br/>/metrics -> 404"]
      nat["NAT gateway<br/>(egress_mode = single_nat)"]
    end
    subgraph priv["Private subnets"]
      api["ECS api<br/>1-3 tasks, autoscaled"]
      ui["ECS ui<br/>Streamlit"]
      worker["ECS worker<br/>LangGraph investigations"]
      mig["one-off tasks<br/>migrate (fabguard-init), seed"]
      rds[("RDS PostgreSQL 16<br/>pgvector, encrypted")]
      efs[("EFS<br/>runs/ + data/")]
      cm["Cloud Map<br/>api.fabguard-dev.local"]
    end
  end

  alb --> api
  alb --> ui
  ui -->|"private DNS"| cm --> api
  api --> rds
  worker --> rds
  ui --> rds
  mig --> rds
  ui -->|"read-write runs/, read-only data/"| efs
  api -->|"read-only runs/"| efs
  worker -->|"read-only runs/"| efs
  priv -.->|"image pull, logs, secrets"| nat
  nat -.-> aws[("ECR, CloudWatch Logs,<br/>Secrets Manager, S3")]

  gh["GitHub Actions<br/>deploy-aws.yml"] -->|"OIDC, main or v* tags only"| role["deploy role"]
  role --> ecr["ECR<br/>immutable tags, scan on push"]
  role -->|"register task def, update services,<br/>run migrate task"| priv
  cw["CloudWatch alarms<br/>13 alarms"] --> sns["SNS topic<br/>(KMS encrypted)"]
```

| Piece | Module | What it is |
| --- | --- | --- |
| Network | `modules/network` | VPC, 2 public + 2 private subnets, flow logs, S3 gateway endpoint, and either one NAT gateway or four interface endpoints (`egress_mode`) |
| Registry | `modules/ecr` | One repository, immutable tags, scan on push, KMS, lifecycle policy |
| Database | `modules/database` | RDS PostgreSQL 16, private, encrypted, RDS-managed master password in Secrets Manager, 7-day backups, Performance Insights, TLS enforced |
| Secrets | `modules/secrets` | Producer/analyst/reviewer tokens (generated ephemerally, never in state), optional LLM key secret |
| Storage | `modules/storage` | EFS with two access points, plus the S3 bucket used once to seed the model and recordings |
| Load balancer | `modules/alb` | ALB, target groups, path rules, security group restricted to `allowed_cidrs` |
| Compute | `modules/ecs` | Cluster, five task definitions, three services, Cloud Map, security groups, API autoscaling |
| Identity | `modules/iam` | Execution role, one task role per service, GitHub OIDC provider and deploy role |
| Observability | `modules/observability` | Log groups with retention, SNS topic, 13 alarms |
| Encryption | `modules/kms` | One customer-managed key with rotation |
| State | `bootstrap/` | S3 bucket for remote state; `envs/dev/` uses it with native locking |

## Decisions that follow from the code

**EFS, not S3, for shared files.** `storage.Database.register_artifact` copies each replay artifact
to `<artifact_root>/objects/<sha256>` with `os.replace` and `chmod 0444`; `resolve_artifact` reads it
back through `pathlib` and re-hashes it. The UI writes (replay, then register); the API (at ingest)
and the worker (at investigation) read. They need one shared POSIX directory. S3 would be a code
change, so EFS is used with the code as it is. The UI's Replay view also loads the model and the raw
recordings (`manifests/*.json` holds relative `data/raw/csv/...` paths); only the UI does that. One
file system, two access points pinned to uid/gid 10001:

- `runs/` mounted at `/app/runs`: read-write for the UI, **read-only for the API and worker** (both
  the ECS mount flag and the task role grant only `ClientMount`).
- `data/` mounted at `/app/data`, read-only, UI only.

**Database credentials without putting the password in the URL.** ECS can inject a secret as an
environment variable but cannot assemble a URL from parts. The task gets
`FABGUARD_DATABASE_URL=postgresql+psycopg://fabguard@<host>:5432/fabguard` (no password, not secret)
and `PGPASSWORD` from the RDS-managed secret (`<arn>:password::`). libpq reads `PGPASSWORD` when the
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
then registers a new revision of each family from the latest active one with only the image swapped,
and updates the service; services ignore `task_definition` drift so `terraform apply` does not roll
back a deploy. Changing task configuration in Terraform registers a new revision but the services
only pick it up on the next deploy. Keep `image_tag` pointing at what is deployed when you apply.
Services use the deployment circuit breaker with automatic rollback; the worker is replaced with
stop-then-start (min healthy 0%) like the Kubernetes `Recreate` strategy.

**Task hardening.** Every container runs as `10001:10001`, with a read-only root filesystem
(`/tmp` is an ephemeral volume; the image already points `HOME`, `MPLCONFIGDIR` and Streamlit state
there), all Linux capabilities dropped and `initProcessEnabled`. No task has an internet-facing IP.
No secret appears in a task definition's `environment`; they are all `secrets` entries. ECS Exec is
off.

## Prerequisites

- An AWS account and admin-capable credentials for the one-time apply (not needed by CI).
- Terraform >= 1.11 (write-only secret arguments need 1.11; S3 native state locking needs 1.10).
  Validated with 1.17.3.
- The AWS CLI, and Docker only if you build locally.
- A public IP to allow: `curl https://checkip.amazonaws.com`.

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
cp terraform.tfvars.example terraform.tfvars      # set allowed_cidrs and github_repository
cp backend.hcl.example backend.hcl                # paste the bucket and region
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan
terraform apply tfplan
```

`terraform.tfvars.example` sets `enable_services = false`: the image does not exist in ECR yet and
the database has no schema. `allowed_cidrs` has no default and rejects `0.0.0.0/0`.

**3. Let GitHub deploy.** Set the repository variable `AWS_DEPLOY_ROLE_ARN` to
`terraform output -raw github_deploy_role_arn` (Settings, Secrets and variables, Actions, Variables).
Optional variables: `AWS_REGION`, `FABGUARD_ENVIRONMENT`, `AWS_ECR_REPOSITORY`, `FABGUARD_PUBLIC_URL`.

**4. Seed the model and recordings onto EFS.** The model is not in git and the recordings are 811 MB;
they go through the seed bucket once.

```bash
BUCKET=$(terraform output -raw seed_bucket_name)
aws s3 cp runs/uored-v5-seed17/model.joblib        "s3://$BUCKET/runs/uored-v5-seed17/"
aws s3 cp runs/uored-v5-seed17/model.joblib.sha256 "s3://$BUCKET/runs/uored-v5-seed17/"
aws s3 sync data/raw/csv "s3://$BUCKET/data/raw/csv"

aws ecs run-task --cluster fabguard-dev --task-definition fabguard-dev-seed \
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "$(terraform output -raw run_task_network_configuration)"
# watch /fabguard/dev/seed in CloudWatch Logs until the task stops with exit code 0
```

**5. First deploy.** Run the "Deploy to AWS" workflow (Actions tab, Run workflow, branch `main`). It
builds and pushes `sha-<commit>` to ECR, runs the migration task (`fabguard-init`) and waits for its
exit code, registers new revisions and updates the services. With `enable_services = false` every
service has zero tasks, so the workflow skips the smoke test and says so in the log.

**6. Turn the services on.** Set `enable_services = true` and `image_tag` to the tag the workflow
pushed (shown in its summary), then `terraform apply`. Later deploys are just the workflow, on
dispatch or when a release is published.

**7. Use it.**

```bash
terraform output app_url
aws secretsmanager get-secret-value --secret-id "$(terraform output -raw role_tokens_secret_arn)" \
  --query SecretString --output text      # {"producer": ..., "analyst": ..., "reviewer": ...}
```

The API is at `/v1/...` on the same host, the UI at `/`. To use a real LLM provider, set
`llm_provider = "groq"` (needs `egress_mode = "single_nat"`), apply, put the key with
`aws secretsmanager put-secret-value`, then redeploy.

## Day two

- **Deploy:** the workflow. It rolls back to the previous revisions if the post-deploy `/readyz`
  smoke test fails; ECS rolls back by itself if a service never stabilises. The smoke test needs the
  GitHub runner to reach the ALB, so the workflow temporarily adds the runner's `/32` to the ALB
  security group (the deploy role may only edit that one group) and removes it afterwards.
- **Rotate role tokens:** bump `role_token_version`, apply, redeploy. Running tasks keep the old
  tokens until replaced.
- **Database password:** RDS-managed master secrets are rotated by RDS on a schedule (AWS documents
  seven days by default). Tasks read the secret once at start, so after a rotation new connections
  from running tasks fail until they restart. Run `aws ecs update-service --force-new-deployment`
  for the three services after a rotation, or lengthen the schedule in Secrets Manager. Fixing this
  properly needs the application to re-read the secret or use RDS IAM authentication; it does
  neither today.
- **Pause spending:** `enable_services = false` removes the Fargate line (about $45) but not the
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
window. The state bucket is separate: `terraform apply -var force_destroy=true` then
`terraform destroy` in `bootstrap/`. If you keep the final snapshot, delete it by hand before a
re-create, because its name (`fabguard-dev-final`) is fixed.

## Monthly cost estimate (dev configuration, always on)

List prices for **us-east-1, Linux/x86 Fargate, 730 hours/month**, as I recall them. They were
**not** fetched from the AWS Pricing API (there is no AWS access here), they exclude tax and free
tier, and task sizes (0.25 vCPU for the API, 0.5 vCPU for worker and UI) are starting points that
were not load-tested or memory-profiled. Check against the AWS Pricing Calculator before relying on
them.

| Line item | Assumption | USD / month |
| --- | --- | ---: |
| Fargate api | 1 task, 0.25 vCPU, 0.5 GiB | 9.01 |
| Fargate worker | 1 task, 0.5 vCPU, 1 GiB | 18.02 |
| Fargate ui | 1 task, 0.5 vCPU, 1 GiB | 18.02 |
| ALB hours | $0.0225/h | 16.43 |
| ALB LCUs | about 0.1 LCU average | 0.58 |
| NAT gateway hours | one gateway, $0.045/h | 32.85 |
| NAT data processing | 5 GB at $0.045 | 0.22 |
| Public IPv4 addresses | 3 (two ALB, one NAT) at $0.005/h | 10.95 |
| RDS PostgreSQL | db.t4g.micro, single-AZ, $0.016/h | 11.68 |
| RDS storage | 20 GB gp3 at $0.115 (backups within allocated size) | 2.30 |
| RDS enhanced monitoring logs | estimate | 0.10 |
| EFS | about 1 GB, backup, elastic throughput; estimate | 0.50 |
| Secrets Manager | 2 secrets at $0.40 | 0.80 |
| KMS | 1 customer key plus requests | 1.10 |
| CloudWatch Logs | about 1 GB ingested; estimate | 0.60 |
| CloudWatch alarms | 13 at $0.10 | 1.30 |
| ECR | about 1.5 GB; image size not measured | 0.15 |
| S3 seed bucket | about 1 GB | 0.02 |
| Cloud Map | private namespace plus one instance; estimate | 0.60 |
| **Total** | | **about 125** |

Levers (same assumptions):

- `enable_services = false`: minus 45.05, about **80**.
- `egress_mode = "vpc_endpoints"`: removes the NAT gateway and its address (minus 36.73) and adds four
  interface endpoints in two AZs (4 x 2 x $0.01 x 730 plus about $0.05 data = plus 58.45): net
  **plus about 22**, so single NAT is the cheaper choice at this size. Endpoints remove the internet
  path entirely, so the worker can then only use `llm_provider = "offline"`.
- `cpu_architecture = "ARM64"`: Fargate Graviton is cheaper, but needs a `linux/arm64` image and a
  change to the platform in `deploy-aws.yml` (it builds `linux/amd64` only).
- `worker_use_spot = true`: Spot pricing on the worker's 18.02; the discount varies.
- `db_multi_az = true` roughly doubles the instance line (11.68).
- Not in the table: data transfer out beyond the free allowance, `container_insights = true`
  (custom metrics per task), ALB access logs, a WAF, Route 53 or ACM (ACM public certificates are
  free).

## Security posture and the scanner exceptions

- **Ingress:** the ALB security group admits only `allowed_cidrs`; the variable has no default and
  `0.0.0.0/0` / `::/0` fail validation. Tasks accept traffic only from the ALB (and the UI to the
  API). RDS and EFS accept traffic only from the task security groups.
- **Encryption:** RDS, EFS, ECR, Secrets Manager, the seed bucket, log groups and the SNS topic use
  one customer-managed key with rotation. TLS is required to RDS (`rds.force_ssl`), EFS (file
  system policy, plus TLS in the mount) and S3 (bucket policy).
- **Plain HTTP in dev:** without `certificate_arn` the ALB serves HTTP on 80, so bearer tokens and
  the UI session cross the internet unencrypted, restricted to your CIDR. Set `certificate_arn` for
  HTTPS (TLS 1.3/1.2 policy; port 80 then only redirects).
- **Identity:** one execution role (reads exactly the injected secrets, pulls from this repository,
  writes these log groups), one task role per service with only EFS access scoped to access points,
  and a GitHub deploy role trusted only for `repo:<owner>/<repo>:ref:refs/heads/main` and
  `refs/tags/v*`. Pull requests cannot assume it. It can push to this ECR repository, register task
  definitions, update these three services, run the migration task, pass these roles to ECS, read
  the migration log group and edit the ALB security group. `RegisterTaskDefinition`,
  `DescribeTaskDefinition` and `DescribeLoadBalancers` accept only `*` as a resource.
- **Role token values** never enter the plan or state: an ephemeral `random_password` feeds a
  write-only `secret_string_wo`. The RDS master password is created by RDS and is also not in state.

Checkov reports 0 failed checks. 24 checks are skipped, each with its reason in a
`# checkov:skip` comment next to the resource (`grep -rn "checkov:skip" deploy/terraform`):

| Skipped check | Where | Why |
| --- | --- | --- |
| CKV_AWS_109, 111, 356 | KMS key policy | Account-root statement that enables IAM policies; `*` means "this key" |
| CKV_AWS_161 | RDS | Password auth via managed secret; IAM DB auth needs application changes |
| CKV_AWS_157 | RDS | Multi-AZ is the `db_multi_az` variable, off in dev for cost |
| CKV_AWS_2, 103, CKV2_AWS_20 | ALB | Dev default is HTTP without a certificate; with one, 80 redirects to 443 |
| CKV_AWS_378 | Target groups | Plain HTTP between ALB and tasks inside private subnets |
| CKV_AWS_91, CKV2_AWS_28 | ALB | No access-log bucket and no WAF in dev; listed under "not covered" |
| CKV_AWS_65 | ECS cluster | Container Insights is off by default (variable) because of custom-metric cost |
| CKV_AWS_97 | Task definitions | False positive: `transit_encryption = "ENABLED"` is set, in a dynamic block the check does not evaluate (confirmed in the rendered plan) |
| CKV_AWS_338 | VPC flow log group | 14-day retention, rejected traffic only, dev cost choice |
| CKV2_AWS_57 | Secrets | Rotation would change tokens under running tasks (tokens) or is the provider's job (LLM key) |
| CKV_AWS_18, 144, CKV2_AWS_62 | Seed and state buckets | No logging bucket, replication or event notifications for write-once or reproducible data |
| CKV_AWS_145 | State bucket | SSE-S3 instead of a customer key (state is only readable via IAM) |

A second scanner, Trivy (`trivy config`), reports no HIGH or CRITICAL findings once three accepted
ones carry a `# trivy:ignore` with reason (internet-facing ALB restricted by security group, HTTP
dev listener, SSE-S3 on the state bucket); its LOW/MEDIUM findings are the same accepted items.

## What was validated

Run from the repository root on macOS (arm64), without AWS credentials, with Terraform 1.17.3,
TFLint 0.66.0 (terraform ruleset 0.17.0, aws ruleset 0.50.0), Checkov 3.4.15 and actionlint 1.7.12.
`terraform` and `tflint` also run in `.github/workflows/terraform.yml`; Checkov runs there from a
pinned image.

```bash
cd deploy/terraform
terraform fmt -check -recursive                                   # clean
for d in bootstrap envs/dev; do
  (cd $d && terraform init -backend=false -lockfile=readonly && terraform validate)   # "configuration is valid"
done
tflint --init && tflint --recursive                               # no issues
docker run --rm -v "$PWD:/tf:ro" bridgecrew/checkov:3.4.15 \
  -d /tf --framework terraform --compact --quiet --skip-path .terraform
                                                                   # 416 passed, 0 failed, 24 skipped
docker run --rm -v "$PWD:/tf:ro" aquasec/trivy:0.77.0 config --severity HIGH,CRITICAL --skip-dirs .terraform /tf
                                                                   # 0 findings
docker run --rm -v "$PWD/../..:/repo" -w /repo rhysd/actionlint:1.7.12 \
  .github/workflows/terraform.yml .github/workflows/deploy-aws.yml   # clean
```

- **Offline plan.** `terraform plan` on `envs/dev` with a copy of the configuration, mock access
  keys, `skip_*` provider flags, a local stand-in for the one STS call and all other AWS endpoints
  pointed at a closed local port, `availability_zones` set explicitly: 128 resources to add, 0 to
  change or destroy. Variants also plan: `egress_mode=vpc_endpoints` (131), and an HTTPS certificate
  with `llm_provider=groq`, Spot worker and alarm e-mail (132). Variable validations reject
  `allowed_cidrs=["0.0.0.0/0"]`, an empty `allowed_cidrs`, and a non-offline provider without NAT.
  The plan resolves every module wiring, the five rendered container definitions and all IAM
  documents. It cannot prove that AWS accepts them. Checkov could not
  parse the plan JSON, so only the source scan above exists.
- **Lock files.** `bootstrap/` and `envs/dev/` have committed `.terraform.lock.hcl` files with
  hashes for linux_amd64, linux_arm64, darwin_arm64 and darwin_amd64 (aws 6.75.0, random 3.9.1).
- **Application assumptions** checked locally against PostgreSQL 16 + pgvector in Docker: the
  passwordless URL plus `PGPASSWORD` (above); all four migrations apply, including
  `CREATE EXTENSION vector` and the HNSW index; a container started with `--read-only` and `/tmp`
  as a tmpfs can have a volume mounted at `/app/data` although the image has no such directory; the
  AWS CLI v2.44.1 image runs with a read-only root filesystem and `HOME=/tmp`, which is how the
  seed task is configured.

## What is not verified

- Nothing was applied. Specifically unobserved: that Fargate creates the `/app/data` mount point
  under a read-only root filesystem (it works in plain Docker); EFS access-point plus IAM
  authorisation with a deny-only file system policy; the `arn:...:password::` JSON-key secret
  injection; Cloud Map registration of awsvpc tasks; the autoscaling and circuit-breaker behaviour;
  the first run of every alarm.
- **pgvector on RDS.** The migrations need `CREATE EXTENSION vector` and an HNSW index (pgvector
  0.5.0 or newer). From AWS documentation as I remember it, RDS for PostgreSQL 15.2+ supports
  pgvector and 16.x ships a version that has HNSW; I did not confirm which version the default 16
  minor carries. The master user is `rds_superuser`, which is allowed to create trusted extensions.
  The migration task is the first real test.
- Task sizes, the cost estimate and the container image size are estimates (above).
- The seed task image is `public.ecr.aws/aws-cli/aws-cli:2.44.1`; I tested the same tag from
  Docker Hub and assumed the two registries carry identical images.
- `deploy-aws.yml` has never run. It passes actionlint (including shellcheck of its scripts); the
  AWS CLI calls, JMESPath queries and IAM permissions are reasoned, not exercised. The Terraform
  workflow's Linux job has not run either (the lock files contain the Linux hashes).
- Deploying with every desired count at 0 (step 5) is expected to report a completed rollout so
  the workflow reaches its skip-the-smoke-test branch; not observed.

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
