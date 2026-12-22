"""The shipped entry points: startup guards and wiring, with the long-running loop replaced."""

from __future__ import annotations

import contextlib
import sys
from types import SimpleNamespace

import pytest

from fabguard import initialize, worker


@pytest.fixture
def entry(monkeypatch, tmp_path):
    """Run ``worker.main`` with a database URL nothing connects to and a stub loop."""
    for name in (
        "FABGUARD_LLM_PROVIDER",
        "FABGUARD_LLM_API_KEY",
        "FABGUARD_RUN_DEADLINE_SECONDS",
        "FABGUARD_LLM_TIMEOUT_SECONDS",
        "FABGUARD_WORKER_METRICS_PORT",
        "FABGUARD_EMBEDDER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    database_url = "postgresql+psycopg://worker:unused@127.0.0.1:1/fabguard"
    monkeypatch.setenv("FABGUARD_DATABASE_URL", database_url)
    monkeypatch.setenv("FABGUARD_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setenv("FABGUARD_LLM_PROVIDER", "offline")

    calls = SimpleNamespace(
        database_url=database_url,
        loop=None,
        saver_url=None,
        embedder_check=None,
        retriever=None,
        metrics_server=None,
        restored=False,
    )

    class Saver:
        def setup(self):
            pass

    @contextlib.contextmanager
    def fake_saver(url):
        calls.saver_url = url
        yield Saver()

    def fake_loop(worker_, shutdown, **kwargs):
        calls.loop = SimpleNamespace(worker=worker_, shutdown=shutdown, **kwargs)
        return 0

    class Server:
        def shutdown(self):
            calls.metrics_server = "stopped"

        def server_close(self):
            pass

    def fake_metrics_server(port, registry, heartbeat):
        calls.metrics_server = ("listening", port)
        return Server(), None

    monkeypatch.setattr(worker, "pooled_postgres_saver", fake_saver)
    monkeypatch.setattr(worker, "build_langgraph", lambda *args, **kwargs: object())
    monkeypatch.setattr(worker, "run_loop", fake_loop)
    monkeypatch.setattr(worker, "start_worker_http_server", fake_metrics_server)
    monkeypatch.setattr(
        worker,
        "verify_indexed_embedder",
        lambda url, embedder: setattr(calls, "embedder_check", embedder),
    )
    monkeypatch.setattr(worker, "_load_retriever", lambda path: object())
    monkeypatch.setattr(
        worker,
        "postgres_retriever",
        lambda url, **kwargs: setattr(calls, "retriever", (url, kwargs)) or object(),
    )
    monkeypatch.setattr(worker, "install_signal_handlers", lambda shutdown: lambda: None)

    def run(*argv: str) -> int:
        monkeypatch.setattr(sys, "argv", ["fabguard-worker", *argv])
        with pytest.raises(SystemExit) as stopped:
            worker.main()
        return stopped.value.code

    return run, calls


def test_main_wires_the_worker_from_settings(entry, monkeypatch):
    run, calls = entry
    monkeypatch.setenv("FABGUARD_RUN_DEADLINE_SECONDS", "200")
    monkeypatch.setenv("FABGUARD_WORKER_METRICS_PORT", "9100")
    monkeypatch.setenv("FABGUARD_EMBEDDER", "hash")

    assert run("--once", "--poll-seconds", "0.5") == 0

    loop = calls.loop
    assert loop.once is True and loop.poll_seconds == 0.5
    assert loop.worker.lease_seconds == 230  # deadline + 30
    assert loop.worker.retry_backoff_seconds == worker.RETRY_BACKOFF_SECONDS
    assert loop.worker.infrastructure_delay_seconds == worker.INFRASTRUCTURE_DELAY_SECONDS
    assert loop.worker.configuration_delay_seconds == worker.CONFIGURATION_DELAY_SECONDS
    assert loop.worker.shutdown is loop.shutdown
    assert calls.embedder_check == "hash"  # init and worker must agree on the embedder
    # Checkpoints default to the runtime database, in the form libpq takes.
    assert calls.saver_url == calls.database_url.replace("+psycopg", "")
    assert calls.metrics_server == "stopped"  # started on 9100, then shut down in finally


def test_main_exit_code_is_the_loops_exit_code(entry, monkeypatch):
    run, calls = entry
    monkeypatch.setattr(worker, "run_loop", lambda *a, **k: 1)
    assert run("--once") == 1


def test_main_skips_the_metrics_server_when_the_port_is_zero(entry):
    run, calls = entry
    run("--once")
    assert calls.metrics_server is None


def test_main_refuses_an_llm_timeout_that_cannot_fit_the_deadline(entry, monkeypatch, capsys):
    run, calls = entry
    monkeypatch.setenv("FABGUARD_RUN_DEADLINE_SECONDS", "60")
    monkeypatch.setenv("FABGUARD_LLM_TIMEOUT_SECONDS", "25")
    assert run("--once") == 2
    assert "exceeds the investigation deadline" in capsys.readouterr().err
    assert calls.loop is None


def test_main_requires_an_api_key_for_a_real_provider_in_one_line(entry, monkeypatch, capsys):
    """A missing key is an operator mistake: say so in a line, not a traceback."""
    run, calls = entry
    monkeypatch.setenv("FABGUARD_LLM_PROVIDER", "groq")
    assert run("--once") == 2
    err = capsys.readouterr().err
    assert err.strip().splitlines() == [
        "fabguard-worker: configuration error: FABGUARD_LLM_API_KEY is required for the "
        "configured provider (groq); set it, or set FABGUARD_LLM_PROVIDER=offline"
    ]
    assert calls.loop is None


@pytest.mark.parametrize("key", ["gsk_abc\u2019", "gsk_a\nbc", "  \n"])
def test_main_refuses_an_api_key_it_cannot_send_in_one_line(entry, monkeypatch, capsys, key):
    run, calls = entry
    monkeypatch.setenv("FABGUARD_LLM_PROVIDER", "groq")
    monkeypatch.setenv("FABGUARD_LLM_API_KEY", key)

    assert run() == 2
    err = capsys.readouterr().err
    assert err.startswith("fabguard-worker: configuration error: FABGUARD_LLM_API_KEY")
    assert err.count("\n") == 1 and "gsk_" not in err
    assert calls.loop is None


def test_main_reports_an_insecure_llm_base_url_in_one_line(entry, monkeypatch, capsys):
    run, calls = entry
    monkeypatch.setenv("FABGUARD_LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("FABGUARD_LLM_API_KEY", "not-a-real-key")
    monkeypatch.setenv("FABGUARD_LLM_BASE_URL", "http://api.example.com/v1")
    assert run("--once") == 2
    err = capsys.readouterr().err
    assert "configuration error: FABGUARD_LLM_BASE_URL uses http" in err
    assert "Traceback" not in err and calls.loop is None


def test_main_fails_at_startup_when_the_index_was_built_with_another_embedder(entry, monkeypatch):
    run, calls = entry

    def mismatch(url, embedder):
        raise RuntimeError("reference index was built with bge but the worker uses hash")

    monkeypatch.setattr(worker, "verify_indexed_embedder", mismatch)
    with pytest.raises(RuntimeError, match="reference index"):
        run("--once")
    assert calls.loop is None


def test_main_with_memory_retrieval_does_not_check_the_index(entry):
    run, calls = entry
    run("--once", "--retrieval", "memory")
    assert calls.embedder_check is None and calls.loop is not None


def test_initialize_main_passes_its_arguments_through(monkeypatch, capsys):
    seen = {}

    def fake_initialize(settings, *, migrations, corpus):
        seen.update(migrations=migrations, corpus=corpus)
        return 42

    monkeypatch.setattr(initialize, "initialize_runtime", fake_initialize)
    monkeypatch.setattr(sys, "argv", ["fabguard-init", "--migrations", "m", "--corpus", "c.json"])
    initialize.main()
    assert seen == {"migrations": "m", "corpus": "c.json"}
    assert "indexed 42 reviewed passages" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("embedder", "setting", "expected"),
    [
        ("hash", None, "fts"),  # the default: full-text beats hybrid with hashed vectors
        ("bge", None, "hybrid"),
        ("hash", "hybrid", "hybrid"),  # an explicit mode wins over the embedder
        ("bge", "fts", "fts"),
        ("bge", "vector", "vector"),
        ("hash", "fts_and", "fts_and"),
    ],
)
def test_main_passes_the_resolved_retrieval_mode_to_the_retriever(
    entry, monkeypatch, caplog, embedder, setting, expected
):
    import logging

    run, calls = entry
    monkeypatch.setenv("FABGUARD_EMBEDDER", embedder)
    monkeypatch.delenv("FABGUARD_RETRIEVAL_MODE", raising=False)
    if setting:
        monkeypatch.setenv("FABGUARD_RETRIEVAL_MODE", setting)
    with caplog.at_level(logging.INFO, logger="fabguard.worker"):
        assert run("--once") == 0
    url, kwargs = calls.retriever
    assert url == calls.database_url and kwargs == {"mode": expected}
    assert f"reference retrieval mode {expected} " in caplog.text


def test_main_does_not_build_a_postgres_retriever_for_the_memory_option(entry):
    run, calls = entry
    assert run("--once", "--retrieval", "memory") == 0
    assert calls.retriever is None
