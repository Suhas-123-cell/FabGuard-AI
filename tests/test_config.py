import pytest

from fabguard.config import ConfigurationError, ExperimentConfig, RuntimeSettings


def test_experiment_config_round_trip(tmp_path):
    config = ExperimentConfig()
    path = tmp_path / "config.json"
    config.write_json(path)
    assert ExperimentConfig.from_json(path) == config


def test_runtime_settings_keep_secrets_out_of_experiment_config(monkeypatch):
    monkeypatch.setenv("FABGUARD_LLM_API_KEY", "secret-value")
    settings = RuntimeSettings(_env_file=None)
    assert settings.llm_api_key == "secret-value"
    assert "secret-value" not in ExperimentConfig().model_dump_json()


def test_runtime_settings_default_agents_to_groq(monkeypatch):
    monkeypatch.delenv("FABGUARD_LLM_PROVIDER", raising=False)
    settings = RuntimeSettings(_env_file=None)
    assert settings.llm_provider == "groq"
    assert settings.llm_model == "openai/gpt-oss-20b"
    assert settings.llm_base_url == "https://api.groq.com/openai/v1"


def test_checkpoint_database_defaults_to_runtime_database():
    settings = RuntimeSettings(
        _env_file=None,
        database_url="postgresql+psycopg://user:password@localhost:5432/test",
        checkpoint_database_url=None,
    )
    assert settings.checkpoint_url == "postgresql://user:password@localhost:5432/test"


def test_runtime_api_reads_dotenv(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    monkeypatch.chdir(tmp_path)
    for role in ("PRODUCER", "ANALYST", "REVIEWER"):
        monkeypatch.delenv(f"FABGUARD_{role}_TOKEN", raising=False)
    monkeypatch.delenv("FABGUARD_DATABASE_URL", raising=False)
    (tmp_path / ".env").write_text(
        "FABGUARD_PRODUCER_TOKEN=producer-0123456789\n"
        "FABGUARD_ANALYST_TOKEN=analyst-0123456789\n"
        "FABGUARD_REVIEWER_TOKEN=reviewer-0123456789\n"
        "FABGUARD_DATABASE_URL=postgresql+psycopg://u:p@db.invalid:5432/from_dotenv\n"
        "FABGUARD_GRAPH_VERSION=dotenv-graph-v2\n"
    )
    app = create_runtime_app()
    assert app.state.database.engine.url.database == "from_dotenv"


def _runtime_env(monkeypatch, tmp_path, producer="producer-0123456789", allow=None):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FABGUARD_PRODUCER_TOKEN", producer)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-0123456789")
    monkeypatch.setenv("FABGUARD_REVIEWER_TOKEN", "reviewer-0123456789")
    monkeypatch.setenv("FABGUARD_DATABASE_URL", "postgresql+psycopg://u:p@db.invalid:5432/fabguard")
    monkeypatch.delenv("FABGUARD_ALLOW_INSECURE_DEFAULTS", raising=False)
    if allow is not None:
        monkeypatch.setenv("FABGUARD_ALLOW_INSECURE_DEFAULTS", allow)


@pytest.mark.parametrize(
    "token", ["insecure-local-producer-token", "example-producer-token-not-a-secret"]
)
def test_runtime_api_refuses_published_placeholder_tokens(tmp_path, monkeypatch, token):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path, producer=token)
    with pytest.raises(RuntimeError, match="published placeholder"):
        create_runtime_app()


def test_runtime_api_accepts_placeholder_tokens_only_with_the_explicit_flag(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path, producer="insecure-local-producer-token", allow="true")
    assert create_runtime_app().state.database is not None


def test_runtime_api_accepts_real_tokens_without_the_flag(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    assert create_runtime_app().state.database is not None


def test_runtime_api_refuses_duplicate_role_tokens(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "producer-0123456789")
    with pytest.raises(RuntimeError, match="must be distinct"):
        create_runtime_app()


@pytest.mark.parametrize(
    ("analyst", "reason"),
    [
        ("short-token", "shorter than 16 characters: analyst"),
        ("fifteen-chars-a", "shorter than 16 characters: analyst"),
        ("", "not set: analyst"),
        ("a" * 16, "fewer than 8 distinct characters: analyst"),
        ("abababababababab" * 2, "fewer than 8 distinct characters: analyst"),
        ("abcdefg" * 4, "fewer than 8 distinct characters: analyst"),
    ],
)
def test_runtime_api_names_the_role_and_the_reason_for_an_unusable_token(
    tmp_path, monkeypatch, analyst, reason
):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", analyst)
    with pytest.raises(RuntimeError) as caught:
        create_runtime_app()
    message = str(caught.value)
    assert reason in message
    assert "openssl rand -hex 24" in message
    for other in ("producer", "reviewer"):  # the roles with good tokens are not blamed
        assert f": {other}" not in message and f", {other}" not in message
    if analyst:
        assert analyst not in message  # a token is never printed


def test_runtime_api_reports_every_unusable_role_at_once(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.delenv("FABGUARD_PRODUCER_TOKEN")
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "short")
    monkeypatch.setenv("FABGUARD_REVIEWER_TOKEN", "z" * 20)
    with pytest.raises(RuntimeError) as caught:
        create_runtime_app()
    message = str(caught.value)
    assert "not set: producer" in message
    assert "shorter than 16 characters: analyst" in message
    assert "fewer than 8 distinct characters: reviewer" in message
    assert "zzzz" not in message and "short;" not in message


def test_runtime_api_accepts_a_token_of_exactly_sixteen_characters(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    # Sixteen characters, eight of them distinct: the shortest and plainest token the API accepts.
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "a1b2c3d4" * 2)
    assert create_runtime_app().state.database is not None


def test_a_token_from_openssl_rand_hex_passes_the_variety_rule(tmp_path, monkeypatch):
    import secrets

    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", secrets.token_hex(24))
    assert create_runtime_app().state.database is not None


@pytest.mark.parametrize(
    "token",
    [
        "insecure-local-producer-token",
        "insecure-local-analyst-token",
        "insecure-local-reviewer-token",
        "example-producer-token-not-a-secret",
        "example-analyst-token-not-a-secret",
        "example-reviewer-token-not-a-secret",
        "producer-fixture-012345",
        "analyst-fixture-012345",
        "reviewer-fixture-012345",
    ],
)
def test_the_published_and_fixture_tokens_pass_the_variety_rule(token):
    from fabguard.api import MIN_TOKEN_DISTINCT_CHARACTERS, MIN_TOKEN_LENGTH

    assert len(token) >= MIN_TOKEN_LENGTH
    assert len(set(token)) >= MIN_TOKEN_DISTINCT_CHARACTERS


def test_the_database_url_has_no_default(monkeypatch):
    monkeypatch.delenv("FABGUARD_DATABASE_URL", raising=False)
    monkeypatch.delenv("FABGUARD_CHECKPOINT_DATABASE_URL", raising=False)
    settings = RuntimeSettings(_env_file=None)
    assert settings.database_url is None
    with pytest.raises(ConfigurationError, match="FABGUARD_DATABASE_URL"):
        settings.require_database_url()
    with pytest.raises(ConfigurationError, match="FABGUARD_DATABASE_URL"):
        _ = settings.checkpoint_url


def test_a_configured_database_url_is_returned_unchanged(monkeypatch):
    monkeypatch.setenv("FABGUARD_DATABASE_URL", "postgresql+psycopg://u:p@db:5432/fabguard")
    assert (
        RuntimeSettings(_env_file=None).require_database_url()
        == "postgresql+psycopg://u:p@db:5432/fabguard"
    )


def test_a_checkpoint_url_alone_does_not_hide_a_missing_database_url(monkeypatch):
    monkeypatch.delenv("FABGUARD_DATABASE_URL", raising=False)
    monkeypatch.setenv("FABGUARD_CHECKPOINT_DATABASE_URL", "postgresql://u:p@db:5432/fabguard")
    settings = RuntimeSettings(_env_file=None)
    assert settings.checkpoint_url == "postgresql://u:p@db:5432/fabguard"
    with pytest.raises(ConfigurationError, match="FABGUARD_DATABASE_URL"):
        settings.require_database_url()


def test_runtime_api_fails_at_startup_without_a_database_url(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.delenv("FABGUARD_DATABASE_URL")
    with pytest.raises(ConfigurationError, match="FABGUARD_DATABASE_URL"):
        create_runtime_app()


def test_the_api_entry_point_reports_a_configuration_error_in_one_line(
    tmp_path, monkeypatch, capsys
):
    import uvicorn

    from fabguard import api

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.delenv("FABGUARD_DATABASE_URL")
    # uvicorn calls the factory itself; stand in for that and let the factory's error escape.
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: api.create_runtime_app())
    with pytest.raises(SystemExit) as stopped:
        api.main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("fabguard-api: configuration error:") and "FABGUARD_DATABASE_URL" in err
    assert "Traceback" not in err


def test_init_and_the_worker_exit_with_one_line_when_the_database_url_is_missing(
    tmp_path, monkeypatch, capsys
):
    import sys

    from fabguard import initialize, worker

    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("FABGUARD_DATABASE_URL", raising=False)
    monkeypatch.setenv("FABGUARD_LLM_PROVIDER", "offline")
    for module, program in ((initialize, "fabguard-init"), (worker, "fabguard-worker")):
        monkeypatch.setattr(sys, "argv", [program])
        with pytest.raises(SystemExit) as stopped:
            module.main()
        assert stopped.value.code == 2
        err = capsys.readouterr().err
        assert err.startswith(f"{program}: configuration error:")
        assert "FABGUARD_DATABASE_URL" in err and "Traceback" not in err


def test_commands_that_need_no_database_start_without_a_database_url(monkeypatch, tmp_path):
    """Loading the settings and building the provider client need no database."""
    from fabguard.llm import OpenAICompatibleLLM

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FABGUARD_DATABASE_URL", raising=False)
    monkeypatch.setenv("FABGUARD_LLM_API_KEY", "not-a-real-key")
    assert RuntimeSettings().llm_api_key == "not-a-real-key"
    assert OpenAICompatibleLLM.from_env().api_key == "not-a-real-key"


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_model_pin_means_no_pin(monkeypatch, value):
    monkeypatch.setenv("FABGUARD_MODEL_SHA256", value)
    assert RuntimeSettings(_env_file=None).model_sha256 is None


def test_a_model_pin_is_kept_when_set(monkeypatch):
    monkeypatch.setenv("FABGUARD_MODEL_SHA256", "ab" * 32)
    assert RuntimeSettings(_env_file=None).model_sha256 == "ab" * 32


def test_an_invalid_setting_names_the_variable_and_not_its_value(monkeypatch):
    monkeypatch.setenv("FABGUARD_LLM_TIMEOUT_SECONDS", "secret-looking-abc")
    monkeypatch.setenv("FABGUARD_LOG_LEVEL", "bogus")
    with pytest.raises(ConfigurationError) as raised:
        RuntimeSettings(_env_file=None)
    message = str(raised.value)
    assert "FABGUARD_LLM_TIMEOUT_SECONDS" in message and "FABGUARD_LOG_LEVEL" in message
    assert "secret-looking-abc" not in message and "bogus" not in message


@pytest.mark.parametrize(
    ("module", "program"),
    [
        ("worker", "fabguard-worker"),
        ("initialize", "fabguard-init"),
        ("replay", "fabguard-replay"),
        ("monitor", "fabguard-monitor"),
        ("retrieval", "fabguard-index-references"),
        ("retrieval_eval", "fabguard-eval-retrieval"),
        ("evaluate", "fabguard-evaluate"),
    ],
)
def test_every_entry_point_reports_an_invalid_setting_in_one_line(
    tmp_path, monkeypatch, capsys, module, program
):
    """A mistyped value used to end in a pydantic traceback and exit 1, unlike a missing one."""
    import importlib
    import sys

    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv("FABGUARD_LOG_LEVEL", "bogus")
    monkeypatch.setattr(sys, "argv", [program])
    with pytest.raises(SystemExit) as stopped:
        importlib.import_module(f"fabguard.{module}").main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith(f"{program}: configuration error:") and "FABGUARD_LOG_LEVEL" in err
    assert "Traceback" not in err


def test_the_api_reports_an_invalid_setting_in_one_line(tmp_path, monkeypatch, capsys):
    import uvicorn

    from fabguard import api

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_WORKER_SHUTDOWN_GRACE_SECONDS", "-1")
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: api.create_runtime_app())
    with pytest.raises(SystemExit) as stopped:
        api.main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "FABGUARD_WORKER_SHUTDOWN_GRACE_SECONDS" in err and "Traceback" not in err


BAD_DATABASE_URLS = {
    "missing-colon": "postgresql//u:S3cret@h/db",
    "quoted": '"postgresql://u:S3cret@h/db"',
    "driver-typo": "postgresql+pyscopg://u:S3cret@h/db",
    "postgres-scheme": "postgres://u:S3cret@h/db",
    "no-scheme": "localhost:5432",
    "bad-port": "postgresql://u:S3cret@h:abc/db",
    "port-out-of-range": "postgresql://u:S3cret@h:70000/db",
    "no-host": "postgresql://u:S3cret@/db",
    "space-in-password": "postgresql://u:S3cret pw@h/db",
    "bad-percent": "postgresql://u:S3cret%zz@h/db",
    "at-in-password": "postgresql://u:pw@S3cret@h/db",
    # SQLAlchemy reads the password "12/S3cret"; libpq reads the host "u" and the port "12".
    "digits-then-slash-in-password": "postgresql://u:12/S3cret@h/db",
    "open-bracket": "postgresql://u:S3cret@[::1/db",
}


@pytest.mark.parametrize("url", BAD_DATABASE_URLS.values(), ids=BAD_DATABASE_URLS.keys())
@pytest.mark.parametrize(
    "program", ["fabguard-init", "fabguard-index-references", "fabguard-api", "fabguard-worker"]
)
def test_a_malformed_database_url_is_one_line_that_never_quotes_it(
    tmp_path, monkeypatch, capsys, program, url
):
    import sys

    import uvicorn

    from fabguard import api, initialize, retrieval, worker

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_DATABASE_URL", url)
    monkeypatch.setenv("FABGUARD_LLM_PROVIDER", "offline")
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: api.create_runtime_app())
    monkeypatch.setattr(sys, "argv", [program])
    main = {
        "fabguard-init": initialize.main,
        "fabguard-index-references": retrieval.main,
        "fabguard-api": api.main,
        "fabguard-worker": worker.main,
    }[program]
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith(f"{program}: configuration error:") and err.count("\n") == 1
    assert "FABGUARD_DATABASE_URL" in err
    assert "S3cret" not in err and url not in err


@pytest.mark.parametrize("url", BAD_DATABASE_URLS.values(), ids=BAD_DATABASE_URLS.keys())
def test_the_retrieval_evaluation_refuses_a_malformed_url_flag_without_quoting_it(
    monkeypatch, capsys, url
):
    import sys

    from fabguard import retrieval_eval

    monkeypatch.setattr(
        retrieval_eval, "run_evaluation", lambda *args: pytest.fail("used a malformed URL")
    )
    monkeypatch.setattr(sys, "argv", ["fabguard-eval-retrieval", "--database-url", url])
    with pytest.raises(SystemExit) as stopped:
        retrieval_eval.main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "error: --database-url " in err.splitlines()[-1]
    assert "S3cret" not in err and url not in err


def test_a_malformed_checkpoint_url_is_named_without_its_value(monkeypatch):
    monkeypatch.setenv("FABGUARD_CHECKPOINT_DATABASE_URL", "postgres://u:S3cret@h/db")
    with pytest.raises(ConfigurationError, match="FABGUARD_CHECKPOINT_DATABASE_URL") as raised:
        RuntimeSettings(_env_file=None)
    assert "S3cret" not in str(raised.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p%40ss@db:5432/fabguard",
        "postgresql+psycopg://u@db/fabguard?sslmode=require",
        "postgresql+psycopg://u:p@[::1]:5432/fabguard",
        "postgresql:///fabguard?host=/var/run/postgresql",
    ],
)
def test_usable_database_urls_are_accepted(monkeypatch, url):
    monkeypatch.setenv("FABGUARD_DATABASE_URL", f"{url}\n")  # as read from a secret file
    assert RuntimeSettings(_env_file=None).require_database_url() == url


def test_a_bare_postgresql_url_uses_the_installed_driver(tmp_path):
    from fabguard.storage import Database

    database = Database("postgresql://u:p@db.invalid/fabguard", artifact_root=tmp_path)
    assert database.engine.dialect.driver == "psycopg"


def test_evaluate_reports_an_unusable_api_key_in_one_line(tmp_path, monkeypatch, capsys):
    import sys

    from fabguard import evaluate

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FABGUARD_LLM_API_KEY", "gsk_abc\u2019")
    monkeypatch.setattr(
        evaluate, "run_evaluation", lambda **kwargs: evaluate.OpenAICompatibleLLM.from_env()
    )
    monkeypatch.setattr(sys, "argv", ["fabguard-evaluate", "--provider", "groq"])
    with pytest.raises(SystemExit) as stopped:
        evaluate.main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("fabguard-evaluate: configuration error:") and "gsk_" not in err
