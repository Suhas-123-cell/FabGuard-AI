import pytest

from fabguard.config import ExperimentConfig, RuntimeSettings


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
        f"FABGUARD_DATABASE_URL=sqlite:///{tmp_path / 'runtime.db'}\n"
        "FABGUARD_GRAPH_VERSION=dotenv-graph-v2\n"
    )
    app = create_runtime_app()
    assert app.state.database.engine.url.database == str(tmp_path / "runtime.db")


def _runtime_env(monkeypatch, tmp_path, producer="producer-0123456789", allow=None):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FABGUARD_PRODUCER_TOKEN", producer)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "analyst-0123456789")
    monkeypatch.setenv("FABGUARD_REVIEWER_TOKEN", "reviewer-0123456789")
    monkeypatch.setenv("FABGUARD_DATABASE_URL", f"sqlite:///{tmp_path / 'runtime.db'}")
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


@pytest.mark.parametrize(
    ("analyst", "message"),
    [
        ("producer-0123456789", "must be distinct"),
        ("short-token", "tokens are required"),
        ("", "tokens are required"),
    ],
)
def test_runtime_api_refuses_duplicate_or_short_role_tokens(
    tmp_path, monkeypatch, analyst, message
):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", analyst)
    with pytest.raises(RuntimeError, match=message):
        create_runtime_app()


def test_runtime_api_accepts_a_token_of_exactly_sixteen_characters(tmp_path, monkeypatch):
    from fabguard.api import create_runtime_app

    _runtime_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FABGUARD_ANALYST_TOKEN", "a" * 16)
    assert create_runtime_app().state.database is not None


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_model_pin_means_no_pin(monkeypatch, value):
    monkeypatch.setenv("FABGUARD_MODEL_SHA256", value)
    assert RuntimeSettings(_env_file=None).model_sha256 is None


def test_a_model_pin_is_kept_when_set(monkeypatch):
    monkeypatch.setenv("FABGUARD_MODEL_SHA256", "ab" * 32)
    assert RuntimeSettings(_env_file=None).model_sha256 == "ab" * 32
