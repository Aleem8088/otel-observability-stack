"""Static checks on the stack's configuration files.

These checks catch the drift that promtool, otelcol validate and docker compose
config would not: a runbook link pointing at a file that does not exist, a
dashboard that references a datasource UID nobody provisions, an unpinned
image, or generated dashboards that nobody regenerated.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
RUNBOOK_PREFIX = "https://github.com/Aleem8088/otel-observability-stack/blob/main/"


def load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def all_alert_rules() -> list[dict]:
    rules = []
    for path in sorted((ROOT / "prometheus" / "rules").glob("*.rules.yml")):
        for group in load_yaml(path)["groups"]:
            rules.extend(r for r in group["rules"] if "alert" in r)
    return rules


def test_there_are_alert_rules() -> None:
    assert len(all_alert_rules()) >= 5


@pytest.mark.parametrize("rule", all_alert_rules(), ids=lambda r: r["alert"])
def test_every_alert_has_severity_summary_and_existing_runbook(rule: dict) -> None:
    assert rule["labels"]["severity"] in {"page", "ticket"}
    assert rule["annotations"]["summary"]
    url = rule["annotations"]["runbook_url"]
    assert url.startswith(RUNBOOK_PREFIX), url
    runbook = ROOT / url.removeprefix(RUNBOOK_PREFIX)
    assert runbook.is_file(), f"{rule['alert']} links to missing runbook {runbook}"
    assert rule["alert"] in runbook.read_text(encoding="utf-8"), (
        f"runbook {runbook.name} never mentions {rule['alert']}"
    )


def test_every_runbook_is_linked_from_an_alert() -> None:
    linked = {r["annotations"]["runbook_url"].rsplit("/", 1)[-1] for r in all_alert_rules()}
    present = {p.name for p in (ROOT / "docs" / "runbooks").glob("*.md")}
    assert present == linked


def test_generated_dashboards_are_up_to_date() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_dashboards.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def dashboards() -> list[Path]:
    return sorted((ROOT / "grafana" / "dashboards").glob("*.json"))


def provisioned_datasource_uids() -> set[str]:
    cfg = load_yaml(ROOT / "grafana" / "provisioning" / "datasources" / "datasources.yaml")
    return {ds["uid"] for ds in cfg["datasources"]}


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


@pytest.mark.parametrize("path", dashboards(), ids=lambda p: p.name)
def test_dashboard_references_only_provisioned_datasources(path: Path) -> None:
    board = json.loads(path.read_text(encoding="utf-8"))
    uids = {n["datasource"]["uid"] for n in _walk(board) if isinstance(n.get("datasource"), dict)}
    assert uids, "dashboard has no datasource references"
    assert uids <= provisioned_datasource_uids()


@pytest.mark.parametrize("path", dashboards(), ids=lambda p: p.name)
def test_dashboard_panel_ids_are_unique(path: Path) -> None:
    board = json.loads(path.read_text(encoding="utf-8"))
    ids = [p["id"] for p in board["panels"]]
    assert len(ids) == len(set(ids))


def test_overview_has_exemplars_enabled() -> None:
    board = json.loads((ROOT / "grafana" / "dashboards" / "shop-overview.json").read_text(encoding="utf-8"))
    assert any(t.get("exemplar") for p in board["panels"] for t in p.get("targets", []))


def test_datasources_are_cross_linked() -> None:
    cfg = load_yaml(ROOT / "grafana" / "provisioning" / "datasources" / "datasources.yaml")
    by_uid = {ds["uid"]: ds for ds in cfg["datasources"]}
    assert by_uid["prometheus"]["jsonData"]["exemplarTraceIdDestinations"][0]["datasourceUid"] == "tempo"
    assert by_uid["tempo"]["jsonData"]["tracesToLogsV2"]["datasourceUid"] == "loki"
    assert by_uid["loki"]["jsonData"]["derivedFields"][0]["datasourceUid"] == "tempo"


def test_compose_images_are_pinned_and_services_are_limited() -> None:
    compose = load_yaml(ROOT / "docker-compose.yml")
    for name, svc in compose["services"].items():
        image = svc.get("image", "")
        if "build" not in svc:
            assert re.search(r":[\w.-]*\d[\w.-]*$", image), f"{name}: image {image!r} is not pinned to a version"
            assert not image.endswith(":latest"), name
        limits = svc.get("deploy", {}).get("resources", {}).get("limits", {})
        assert "memory" in limits, f"{name} has no memory limit"
        assert "cpus" in limits, f"{name} has no CPU limit"


def test_compose_ports_bind_to_localhost_only() -> None:
    compose = load_yaml(ROOT / "docker-compose.yml")
    for name, svc in compose["services"].items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} on all interfaces"


def test_collector_keeps_errors_and_slow_traces() -> None:
    cfg = load_yaml(ROOT / "collector" / "otelcol.yaml")
    policies = {p["type"]: p for p in cfg["processors"]["tail_sampling"]["policies"]}
    assert policies["status_code"]["status_code"]["status_codes"] == ["ERROR"]
    assert policies["latency"]["latency"]["threshold_ms"] == 500
    for pipeline in cfg["service"]["pipelines"].values():
        assert pipeline["processors"][0] == "memory_limiter"
        assert pipeline["processors"][-1] == "batch"
