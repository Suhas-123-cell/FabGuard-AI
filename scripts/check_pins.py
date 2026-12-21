"""Fail if a pinned image or tool version is repeated in several files and the copies disagree.

Dependabot updates the Dockerfile and compose.yaml, and nothing else. The pgvector image is also
pinned in the CI Postgres service, the Kubernetes manifests and the Terraform ECS module, and
Prometheus in the Kubernetes example. A bump that reaches one copy only would make CI test against
something other than compose, or the kind job run a different database than the one developers use.
This check reads every ``repo:tag@sha256:digest`` reference in the tracked files and requires one
tag and one digest per repository, then compares the few versions that live in two forms (the
Terraform CLI and tflint versions in a workflow and in the Makefile).

Two copies are not copies at all, so they cannot drift: the Makefile reads the pgvector and
Prometheus pins from compose.yaml, and CI reads the uv version from the Dockerfile
(.github/actions/uv-version). The rest still needs a follow-up edit after a Dependabot bump, which
``--fix`` does: every copy of a repository that Dependabot manages (it appears in the Dockerfile or
compose.yaml) is rewritten to that reference.

    python3 scripts/check_pins.py            # from anywhere; exits 1 and lists every mismatch
    python3 scripts/check_pins.py --fix      # rewrite the stale copies, then check again
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# repo[:tag]@sha256:digest, where repo may contain a registry host and path segments.
IMAGE_REF = re.compile(
    r"(?P<repo>[a-z0-9][a-z0-9._/-]*[a-z0-9])(?::(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*))?"
    r"@sha256:(?P<digest>[0-9a-f]{64})"
)
SKIP_SUFFIXES = (".lock", ".hcl", ".png", ".svg", ".joblib", ".json", ".csv")
SKIP_FILES = {"scripts/check_pins.py"}
# The files Dependabot reads for images: a reference found here wins over a stale copy elsewhere.
DEPENDABOT_FILES = ("Dockerfile", "compose.yaml")
# The image this repository publishes. A digest of it in the docs (the attestation command quotes
# one) is the output of a release, not a pinned dependency: the full and slim images have different
# digests by design, and prose must not be able to change the result of this check.
OWN_IMAGE = "ghcr.io/suhas-123-cell/fabguard-ai"


# Directories that are never part of a checkout's sources; only used when git cannot list them.
UNTRACKED_DIRS = {
    ".git",
    ".venv",
    ".terraform",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "data",
    "node_modules",
    "runs",
}


def source_files() -> list[str]:
    """Paths relative to the root: what git tracks, or the tree itself outside a git checkout.

    A source tarball or a `git archive` export has no .git directory. The pins in it are the
    same files, so the check still means something there: walk the tree and skip the build and
    data directories git would have ignored.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return [name for name in out.split("\0") if name]
    except (OSError, subprocess.CalledProcessError):
        print("note: not a git checkout; reading every file under the tree", file=sys.stderr)
    names = []
    for path in sorted(ROOT.rglob("*")):
        relative = path.relative_to(ROOT)
        if path.is_file() and not UNTRACKED_DIRS.intersection(relative.parts):
            names.append(relative.as_posix())
    return names


def tracked_files() -> list[Path]:
    return [
        ROOT / name
        for name in source_files()
        if name not in SKIP_FILES and not name.endswith(SKIP_SUFFIXES)
    ]


def collect_image_pins(files: list[Path]) -> dict[str, dict[tuple[str | None, str], list[str]]]:
    """repository -> {(tag, digest): ["file:line", ...]}"""

    pins: dict[str, dict[tuple[str | None, str], list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(lines, 1):
            for match in IMAGE_REF.finditer(line):
                if match["repo"] == OWN_IMAGE:
                    continue
                where = f"{path.relative_to(ROOT)}:{number}"
                pins[match["repo"]][(match["tag"], match["digest"])].append(where)
    return pins


def find(path: str, pattern: str) -> str | None:
    match = re.search(pattern, (ROOT / path).read_text(encoding="utf-8"), re.MULTILINE)
    return match.group(1) if match else None


def fix_stale_copies(files: list[Path]) -> int:
    """Rewrite every copy of an image to the reference Dependabot manages; returns files changed."""

    pins = collect_image_pins(files)
    replacements: dict[str, str] = {}
    for repo, variants in pins.items():
        if len(variants) < 2:
            continue
        managed = [
            key
            for key, places in variants.items()
            if any(place.split(":")[0] in DEPENDABOT_FILES for place in places)
        ]
        if len(managed) != 1:
            continue  # nothing Dependabot manages, or it is itself inconsistent: a human decides
        tag, digest = managed[0]
        wanted = f"{repo}:{tag}@sha256:{digest}" if tag else f"{repo}@sha256:{digest}"
        for other_tag, other_digest in variants:
            if (other_tag, other_digest) != managed[0]:
                old = (
                    f"{repo}:{other_tag}@sha256:{other_digest}"
                    if other_tag
                    else f"{repo}@sha256:{other_digest}"
                )
                replacements[old] = wanted
    changed = 0
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        updated = text
        for old, new in replacements.items():
            updated = updated.replace(old, new)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            print(f"updated {path.relative_to(ROOT)}")
            changed += 1
    return changed


def version_pairs() -> list[tuple[str, str | None, str, str | None]]:
    """(label of first, value, label of second, value) for versions kept in two forms."""

    return [
        (
            "Makefile TERRAFORM_IMAGE tag",
            find("Makefile", r"^TERRAFORM_IMAGE\s*:=\s*hashicorp/terraform:([0-9][^@\s]*)@"),
            ".github/workflows/terraform.yml TERRAFORM_VERSION",
            find(".github/workflows/terraform.yml", r'^\s*TERRAFORM_VERSION:\s*"?([0-9][^"\s]*)"?'),
        ),
        (
            "Makefile TFLINT_IMAGE tag",
            find("Makefile", r"^TFLINT_IMAGE\s*:=\s*\S*/tflint:(v[0-9][^@\s]*)@"),
            ".github/workflows/terraform.yml TFLINT_VERSION",
            find(".github/workflows/terraform.yml", r'^\s*TFLINT_VERSION:\s*"?(v[0-9][^"\s]*)"?'),
        ),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--fix",
        action="store_true",
        help="rewrite stale copies of Dockerfile/compose.yaml image pins, then check",
    )
    args = parser.parse_args()
    if args.fix and not fix_stale_copies(tracked_files()):
        print("nothing to rewrite")
    problems: list[str] = []
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    if re.search(r"^\s*UV_VERSION:", ci, re.MULTILINE):
        problems.append(
            ".github/workflows/ci.yml sets UV_VERSION; it must come from the Dockerfile "
            "(.github/actions/uv-version) so a uv bump needs no second edit"
        )
    if ci.count("astral-sh/setup-uv@") != ci.count("./.github/actions/uv-version"):
        problems.append(
            "every setup-uv step in ci.yml must be preceded by ./.github/actions/uv-version"
        )
    pins = collect_image_pins(tracked_files())
    repeated = 0
    for repo, variants in sorted(pins.items()):
        copies = sum(len(places) for places in variants.values())
        if copies > 1:
            repeated += 1
        if len(variants) > 1:
            detail = "; ".join(
                f"{repo}:{tag or '(no tag)'}@sha256:{digest[:12]} in {', '.join(places)}"
                for (tag, digest), places in sorted(variants.items(), key=lambda item: str(item[0]))
            )
            problems.append(f"{repo} is pinned to {len(variants)} different references: {detail}")

    for first, a, second, b in version_pairs():
        if a is None or b is None:
            problems.append(f"could not read {first if a is None else second}")
        elif a != b:
            problems.append(f"{first} is {a} but {second} is {b}")

    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if problems:
        if not args.fix:
            print("hint: `make sync-pins` rewrites stale image copies", file=sys.stderr)
        return 1
    print(
        f"ok: {len(pins)} pinned images ({repeated} referenced more than once) agree; "
        f"{len(version_pairs())} duplicated tool versions agree"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
