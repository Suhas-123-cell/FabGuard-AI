"""Fail if a dashboard panel or an alert rule queries a metric or label FabGuard does not export.

The exported names come from the real metric objects in fabguard.observability (the same classes
the API and the worker instantiate), so renaming a metric in the code breaks this check instead of
silently emptying a Grafana panel. Standard Prometheus series (``up``) are allowed.

    uv run python scripts/check_observability.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

from fabguard.observability import ApiMetrics, WorkerMetrics

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "deploy/observability/grafana/dashboards/fabguard.json"
RULES = ROOT / "deploy/observability/prometheus/rules/fabguard.rules.yml"

BUILTIN_SERIES = {"up": {"job", "instance"}}
ALWAYS_ALLOWED_LABELS = {"job", "instance", "le"}
SELECTOR = re.compile(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\s*\{([^}]*)\}")
MATCHER = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=~|!~|!=|=)")
BY_CLAUSE = re.compile(r"\b(?:by|without)\s*\(([^)]*)\)")
METRIC_TOKEN = re.compile(r"\b(fabguard_[a-z0-9_]+|up)\b")


def exported() -> dict[str, set[str]]:
    """Sample name -> label names, for every series the API and the worker can expose."""

    series: dict[str, set[str]] = {}
    for metrics in (ApiMetrics(), WorkerMetrics()):
        # A labelled metric with no child yet exposes no samples, so create one child per metric
        # (prometheus_client keeps the declared label names in the private _labelnames).
        for metric in vars(metrics).values():
            labelnames = getattr(metric, "_labelnames", ())
            if labelnames:
                metric.labels(*["probe"] * len(labelnames))
        for family in metrics.registry.collect():
            for sample in family.samples:
                series.setdefault(sample.name, set()).update(sample.labels)
    # The pending gauge is a custom collector that needs a database to register; its name is fixed.
    series["fabguard_deliveries_pending"] = set()
    return series


def check_expr(expr: str, known: dict[str, set[str]], where: str) -> list[str]:
    problems: list[str] = []
    used: set[str] = set()
    for token in METRIC_TOKEN.findall(expr):
        if token in BUILTIN_SERIES or token in known:
            used.add(token)
        else:
            problems.append(f"{where}: unknown metric {token!r}")
    allowed = set(ALWAYS_ALLOWED_LABELS)
    for token in used:
        allowed |= known.get(token, BUILTIN_SERIES.get(token, set()))
    for metric, body in SELECTOR.findall(expr):
        if metric in known or metric in BUILTIN_SERIES:
            for label in MATCHER.findall(body):
                label_set = known.get(metric, BUILTIN_SERIES.get(metric, set()))
                if label not in label_set | ALWAYS_ALLOWED_LABELS:
                    problems.append(f"{where}: {metric} has no label {label!r}")
    for clause in BY_CLAUSE.findall(expr):
        for label in (part.strip() for part in clause.split(",") if part.strip()):
            if label not in allowed:
                problems.append(f"{where}: grouping by label {label!r} that no queried metric has")
    return problems


def main() -> int:
    known = exported()
    problems: list[str] = []
    checked = 0

    dashboard = json.loads(DASHBOARD.read_text())
    for panel in dashboard["panels"]:
        targets = panel.get("targets", [])
        if not targets:
            problems.append(f"panel {panel['title']!r} has no query")
        for target in targets:
            checked += 1
            problems += check_expr(target["expr"], known, f"panel {panel['title']!r}")

    rules = yaml.safe_load(RULES.read_text())
    for group in rules["groups"]:
        for rule in group["rules"]:
            checked += 1
            problems += check_expr(rule["expr"], known, f"alert {rule['alert']}")
            if not rule.get("annotations", {}).get("runbook"):
                problems.append(f"alert {rule['alert']} has no runbook annotation")

    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"ok: {checked} queries use only exported metrics and labels")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
