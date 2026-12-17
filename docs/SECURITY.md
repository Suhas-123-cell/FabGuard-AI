# Security policy

FabGuard AI is a prototype and has had no third-party security review. Reports are still welcome.

## Reporting a vulnerability

Do not open a public issue with the details.

1. Use GitHub private vulnerability reporting: on the repository page choose **Security**, then
   **Report a vulnerability**.
2. As of this writing that feature is **not enabled** on the repository (a repository setting only the
   owner can change), so the button may be missing. Until it is on, open a public issue titled
   "Security contact request" that says nothing about the problem, and the owner will arrange a private
   channel. Do not put exploit details, tokens or personal data in it.

## Scope

In scope: the API's authentication and role checks, the worker, the container image and the
Compose, Kubernetes and Terraform files in this repository.

Known limits that are documented rather than bugs: the Streamlit UI has no login and must stay on
localhost; the Compose and local Kubernetes tokens are public placeholders; approvals are attributed
to one configured reviewer identity, not to a person; `model.joblib` is a pickle and the `.sha256`
file beside it is not a trust anchor (see the README, Limits, and
[DEVOPS.md](DEVOPS.md#model-file-trust-boundary)); and the image carries Debian findings that have no
fix yet.

## Supported versions

Only the current `main` branch. The one published version, the pre-release `v0.1.0-rc.1`, is a
release candidate and gets no fixes of its own.
