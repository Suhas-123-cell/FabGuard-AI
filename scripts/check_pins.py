"""Fail if a pinned image or tool version is repeated in several files and the copies disagree.

Dependabot updates the Dockerfile and compose.yaml, and nothing else: the pgvector image is also
pinned in the Makefile (``make test-pg``), in the CI Postgres service and in the Kubernetes
StatefulSet, and Prometheus in the Makefile (``make obs-validate``). A bump that reaches one copy
only would make CI test against something other than compose, or the kind job run a different
database than the one developers use. This check reads every ``repo:tag@sha256:digest`` reference
in the tracked files and requires one tag and one digest per repository, then compares the few
versions that live in two forms (a tool version in a workflow, an image tag in the Makefile).

    python3 scripts/check_pins.py            # from anywhere; exits 1 and lists every mismatch
"""

from __future__ import annotations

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


def tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [
        ROOT / name
        for name in out.split("\0")
        if name and name not in SKIP_FILES and not name.endswith(SKIP_SUFFIXES)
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
                where = f"{path.relative_to(ROOT)}:{number}"
                pins[match["repo"]][(match["tag"], match["digest"])].append(where)
    return pins


def find(path: str, pattern: str) -> str | None:
    match = re.search(pattern, (ROOT / path).read_text(encoding="utf-8"), re.MULTILINE)
    return match.group(1) if match else None


def version_pairs() -> list[tuple[str, str | None, str, str | None]]:
    """(label of first, value, label of second, value) for versions kept in two forms."""

    return [
        (
            "Dockerfile uv image tag",
            find("Dockerfile", r"^FROM ghcr\.io/astral-sh/uv:([0-9][^@\s]*)@"),
            ".github/workflows/ci.yml UV_VERSION",
            find(".github/workflows/ci.yml", r'^\s*UV_VERSION:\s*"?([0-9][^"\s]*)"?'),
        ),
        (
            "Makefile TERRAFORM_IMAGE tag",
            find("Makefile", r"^TERRAFORM_IMAGE\s*:=\s*hashicorp/terraform:([0-9][^@\s]*)@"),
            ".github/workflows/terraform.yml TERRAFORM_VERSION",
            find(".github/workflows/terraform.yml", r'^\s*TERRAFORM_VERSION:\s*"?([0-9][^"\s]*)"?'),
        ),
    ]


def main() -> int:
    problems: list[str] = []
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
        return 1
    print(
        f"ok: {len(pins)} pinned images ({repeated} referenced more than once) agree; "
        f"{len(version_pairs())} duplicated tool versions agree"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
