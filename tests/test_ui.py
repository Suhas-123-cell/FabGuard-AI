from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from fabguard.graph import InvestigationGraph, build_langgraph, postgres_saver_factory
from fabguard.llm import LocalTemplateLLM
from fabguard.retrieval import postgres_retriever
from fabguard.worker import InvestigationWorker, RuntimeGraphRunner


def click(app, label):
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception


def test_streamlit_replay_incident_results_and_revision(
    live_api, replay_fixture, tmp_path, monkeypatch
):
    url, settings, db = live_api
    environment = {
        "FABGUARD_DATABASE_URL": settings.database_url,
        "FABGUARD_CHECKPOINT_DATABASE_URL": settings.checkpoint_url,
        "FABGUARD_ARTIFACT_ROOT": str(settings.artifact_root),
        "FABGUARD_API_URL": url,
        "FABGUARD_MANIFEST": str(tmp_path / "manifest.json"),
        "FABGUARD_MODEL": str(tmp_path / "model.joblib"),
        "FABGUARD_PRODUCER_TOKEN": settings.producer_token,
        "FABGUARD_ANALYST_TOKEN": settings.analyst_token,
        "FABGUARD_REVIEWER_TOKEN": settings.reviewer_token,
        "FABGUARD_UI_ALLOW_APPROVE": "1",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    assert not app.exception
    click(app, "Run recorded-data replay")
    assert len(app.metric) == 3
    click(app, "Submit replay for investigation")
    incident_id = app.session_state["incident"]["id"]
    with postgres_saver_factory(settings.checkpoint_url) as saver:
        graph = build_langgraph(
            InvestigationGraph(
                postgres_retriever(settings.database_url), LocalTemplateLLM(), adaptive=False
            ),
            checkpointer=saver,
        )
        worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph))
        assert worker.run_once().outcome == "completed"
        app.sidebar.radio[0].set_value("Incident").run()
        click(app, "Load / refresh incident")
        assert any("Report revision 1" in item.value for item in app.markdown)
        click(app, "Approve concrete ticket draft")
        click(app, "Load / refresh incident")
        assert len(db.get_incident(incident_id)["tickets"]) == 1
        # A page rerun must never launch another investigation.
        app.run()
        assert len(db.get_incident(incident_id)["investigations"]) == 1
        click(app, "Request investigation revision")
        assert len(db.get_incident(incident_id)["investigations"]) == 2
        assert worker.run_once().outcome == "completed"
        click(app, "Load / refresh incident")
        assert any("Report revision 2" in item.value for item in app.markdown)
        buttons = [
            button for button in app.button if button.label == "Approve concrete ticket draft"
        ]
        assert buttons[0].disabled and not buttons[1].disabled
    app.sidebar.radio[0].set_value("Results").run()
    assert not app.exception
    assert len(app.dataframe) >= 1


def test_streamlit_missing_artifacts_shows_setup_message(tmp_path, monkeypatch):
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py")).run()
    assert not app.exception
    assert "manifest or model is missing" in app.warning[0].value


def _incident_with_ticket_draft():
    return {
        "id": "3f9cb2a8-e76c-4ce0-82da-ab6cd269b37f",
        "state": "review",
        "prediction": {},
        "evidence_version": "e1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
        "investigations": [{"revision": 1, "status": "completed"}],
        "tickets": [],
        "reports": [
            {
                "revision": 1,
                "status": "ready",
                "content": {},
                "ticket_draft": {"title": "Inspect bearing"},
            }
        ],
    }


def _incident_view(monkeypatch, tmp_path, *, allow: bool):
    import httpx

    posts = []
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-fixture-012345")
    monkeypatch.setenv("FABGUARD_REVIEWER_TOKEN", "reviewer-fixture-012345")
    if allow:
        monkeypatch.setenv("FABGUARD_UI_ALLOW_APPROVE", "1")
    else:
        monkeypatch.delenv("FABGUARD_UI_ALLOW_APPROVE", raising=False)

    def fake_get(url, headers=None, timeout=None):
        posts.append(("GET", headers["Authorization"]))
        request = httpx.Request("GET", url)
        return httpx.Response(200, json=_incident_with_ticket_draft(), request=request)

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    app.text_input[0].set_value("3f9cb2a8-e76c-4ce0-82da-ab6cd269b37f").run()
    click(app, "Load / refresh incident")
    return app, posts


def test_a_failed_incident_shows_the_reason_the_api_reports(monkeypatch, tmp_path):
    import httpx

    failed = {
        **_incident_with_ticket_draft(),
        "state": "failed",
        "reports": [],
        "investigations": [
            {"revision": 1, "status": "failed", "failure_reason": "older reason"},
            {
                "revision": 2,
                "status": "failed",
                "failure_reason": "artifact model version does not match the incident envelope",
            },
        ],
    }
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-fixture-012345")
    monkeypatch.delenv("FABGUARD_UI_ALLOW_APPROVE", raising=False)

    def fake_get(url, headers=None, timeout=None):
        return httpx.Response(200, json=failed, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    app.text_input[0].set_value(failed["id"]).run()
    click(app, "Load / refresh incident")

    assert not app.exception
    assert any("revision 2 failed" in item.value for item in app.warning)
    shown = [block.value for block in app.code]
    assert "artifact model version does not match the incident envelope" in shown
    assert "older reason" not in shown


@pytest.mark.parametrize("analyst", ["analyst-fixture-012345", ""], ids=["analyst", "no-analyst"])
def test_ui_without_opt_in_has_no_approve_button_and_never_uses_the_reviewer_token(
    monkeypatch, tmp_path, analyst
):
    """An unauthenticated UI must not be able to approve tickets, or read with that token."""
    import httpx

    incident = _incident_with_ticket_draft()
    sent = []
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", analyst)
    monkeypatch.setenv("FABGUARD_REVIEWER_TOKEN", "reviewer-fixture-012345")
    monkeypatch.delenv("FABGUARD_UI_ALLOW_APPROVE", raising=False)

    def fake_get(url, headers=None, params=None, timeout=None):
        sent.append((url.rsplit("/", 1)[-1], headers.get("Authorization")))
        listing = {"incidents": [{**incident, "created_at": "2026-01-02", "ticket_count": 0}]}
        body = listing if url.endswith("/v1/incidents") else incident
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    app.text_input[0].set_value(incident["id"]).run()
    buttons = {button.label: button for button in app.button}
    listing, load = buttons["List incidents"], buttons["Load / refresh incident"]
    if not analyst:
        # With no analyst token there is nothing to read with: the reviewer's is not a fallback.
        assert listing.disabled and load.disabled
        assert sent == []
        return
    click(app, "List incidents")
    click(app, "Load / refresh incident")
    assert sent == [
        ("incidents", f"Bearer {analyst}"),
        (incident["id"], f"Bearer {analyst}"),
    ]
    assert [b for b in app.button if b.label == "Approve concrete ticket draft"] == []
    assert any("Approval is disabled" in item.value for item in app.info)


def test_ui_offers_approval_only_when_explicitly_enabled(monkeypatch, tmp_path):
    app, _ = _incident_view(monkeypatch, tmp_path, allow=True)
    assert [b for b in app.button if b.label == "Approve concrete ticket draft"]


def test_incident_view_lists_incidents_awaiting_review_and_loads_the_chosen_one(
    monkeypatch, tmp_path
):
    import httpx

    incident = _incident_with_ticket_draft()
    listing = {
        "incidents": [
            {
                "id": incident["id"],
                "state": "review",
                "ticket_count": 0,
                "created_at": "2026-01-02",
            },
            {
                "id": "0b3c1d2e-0000-4000-8000-000000000001",
                "state": "review",
                "ticket_count": 1,
                "created_at": "2026-01-01",
            },
        ]
    }
    requests = []
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-fixture-012345")
    monkeypatch.delenv("FABGUARD_UI_ALLOW_APPROVE", raising=False)

    def fake_get(url, headers=None, params=None, timeout=None):
        requests.append((url, params))
        request = httpx.Request("GET", url)
        if url.endswith("/v1/incidents"):
            return httpx.Response(200, json=listing, request=request)
        return httpx.Response(200, json=incident, request=request)

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    assert not app.exception
    assert requests == []  # nothing is fetched until someone asks
    click(app, "List incidents")
    assert requests[-1][1] == {"state": "review", "limit": 50}
    picker = next(box for box in app.selectbox if box.label == "Incidents found")
    assert len(picker.options) == 2 and "awaiting approval" in picker.options[0]
    assert "ticketed" in picker.options[1]
    picker.select_index(0).run()
    assert app.text_input[0].value == incident["id"]
    click(app, "Load / refresh incident")
    assert app.session_state["incident"]["id"] == incident["id"]


@pytest.mark.parametrize("typed", ["../../metrics", "x/../../v1/incidents?state=review", "42"])
def test_the_incident_box_sends_nothing_that_is_not_an_incident_uuid(monkeypatch, tmp_path, typed):
    """The box went into the URL as typed, so a path could steer the UI's analyst token."""
    import httpx

    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-fixture-012345")
    requested = []

    def fake_get(url, headers=None, timeout=None, params=None):
        requested.append(url)
        return httpx.Response(200, json=[], request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    before = list(requested)  # the review list loads on its own
    app.text_input[0].set_value(typed).run()
    click(app, "Load / refresh incident")

    assert not app.exception
    assert requested == before
    assert any("not an incident UUID" in item.value for item in app.error)


def test_the_incident_box_sends_the_uuid_in_its_canonical_form(monkeypatch, tmp_path):
    import httpx

    incident = _incident_with_ticket_draft()
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-fixture-012345")
    requested = []

    def fake_get(url, headers=None, timeout=None, params=None):
        requested.append(url)
        return httpx.Response(200, json=incident, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    app.text_input[0].set_value(f"  {incident['id'].upper()} ").run()
    click(app, "Load / refresh incident")

    assert not app.exception
    assert requested[-1].endswith(f"/v1/incidents/{incident['id'].lower()}")


def test_the_incident_caption_names_the_latest_revisions_versions(monkeypatch, tmp_path):
    import httpx

    incident = _incident_with_ticket_draft()
    incident["investigations"] = [
        {"revision": 1, "status": "completed", "graph_version": "g1", "prompt_version": "p1"},
        {"revision": 2, "status": "completed", "graph_version": "g2", "prompt_version": "p2"},
    ]
    monkeypatch.setenv("FABGUARD_MANIFEST", str(tmp_path / "missing.json"))
    monkeypatch.setenv("FABGUARD_MODEL", str(tmp_path / "missing.joblib"))
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-fixture-012345")

    def fake_get(url, headers=None, timeout=None):
        return httpx.Response(200, json=incident, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("Incident").run()
    app.text_input[0].set_value(incident["id"]).run()
    click(app, "Load / refresh incident")

    assert any("graph g2 · prompt p2" in item.value for item in app.caption)


@pytest.mark.parametrize(
    ("typed", "answer"),
    [("not-an-id", None), ("0b3c1d2e-0000-4000-8000-000000000009", 404), (None, "not json")],
    ids=["invalid-id", "not-found", "unreadable-answer"],
)
def test_a_failed_load_does_not_leave_the_previous_incident_to_approve(
    monkeypatch, tmp_path, typed, answer
):
    import httpx

    app, _ = _incident_view(monkeypatch, tmp_path, allow=True)
    assert [b for b in app.button if b.label == "Approve concrete ticket draft"]

    def failing_get(url, headers=None, timeout=None):
        request = httpx.Request("GET", url)
        if answer == 404:
            return httpx.Response(404, json={"detail": "incident not found"}, request=request)
        return httpx.Response(200, text="<html>", request=request)

    monkeypatch.setattr(httpx, "get", failing_get)
    if typed:
        app.text_input[0].set_value(typed).run()
    click(app, "Load / refresh incident")

    assert app.error
    assert "incident" not in app.session_state
    assert [b for b in app.button if b.label == "Approve concrete ticket draft"] == []
    assert not any("Report revision" in item.value for item in app.markdown)
