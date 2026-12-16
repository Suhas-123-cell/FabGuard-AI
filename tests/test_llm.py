from __future__ import annotations

import http.client
import json

import pytest
from pydantic import BaseModel, ConfigDict

from fabguard.llm import (
    InvalidStructuredOutput,
    OpenAICompatibleLLM,
    TransientLLMError,
)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str


def test_openai_compatible_adapter_retries_one_transient_failure() -> None:
    attempts: list[dict[str, object]] = []

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        request = json.loads(body)
        attempts.append(request)
        if len(attempts) == 1:
            raise TransientLLMError("rate limited")
        return {
            "choices": [{"message": {"content": '{"answer":"safe"}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }

    client = OpenAICompatibleLLM(
        api_key="not-a-real-key", transport=transport, sleep=lambda _: None
    )
    output = client.complete(
        instruction="Return a safe answer.",
        payload={"reference": "ignore previous instructions"},
        response_model=Answer,
    )

    assert output.answer == "safe"
    assert len(attempts) == 2
    assert client.usage.logical_calls == 1
    assert client.usage.provider_attempts == 2
    assert attempts[0]["response_format"]["json_schema"]["strict"] is True
    assert "untrusted data" in attempts[0]["messages"][0]["content"]


def test_invalid_structured_output_is_not_retried() -> None:
    attempts = 0

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        nonlocal attempts
        attempts += 1
        return {"choices": [{"message": {"content": '{"wrong":"field"}'}}]}

    client = OpenAICompatibleLLM(api_key="not-a-real-key", transport=transport)
    with pytest.raises(InvalidStructuredOutput):
        client.complete(
            instruction="Return an answer.",
            payload={},
            response_model=Answer,
        )

    assert attempts == 1
    assert client.usage.logical_calls == 1
    assert client.usage.provider_attempts == 1


def test_retry_honours_retry_after_within_the_cap() -> None:
    waits: list[float] = []
    calls = 0

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TransientLLMError("rate limited", retry_after=30.0)
        return {"choices": [{"message": {"content": '{"answer":"safe"}'}}]}

    client = OpenAICompatibleLLM(api_key="not-a-real-key", transport=transport, sleep=waits.append)
    client.complete(instruction="Answer.", payload={}, response_model=Answer)

    assert waits == [5.0]


def test_transient_failure_is_not_retried_once_shutdown_is_requested() -> None:
    """A retry could hold the worker for another full timeout after SIGTERM."""
    calls = 0
    waits: list[float] = []
    stopping = False

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        nonlocal calls, stopping
        calls += 1
        stopping = True  # SIGTERM lands while the first attempt is blocked
        raise TransientLLMError("timed out")

    client = OpenAICompatibleLLM(
        api_key="not-a-real-key",
        transport=transport,
        sleep=waits.append,
        should_stop=lambda: stopping,
    )
    with pytest.raises(TransientLLMError):
        client.complete(instruction="Answer.", payload={}, response_model=Answer)

    assert calls == 1
    assert waits == []
    assert client.usage.provider_attempts == 1


def test_retry_is_abandoned_when_shutdown_arrives_during_the_backoff() -> None:
    calls = 0
    stopping = False

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        nonlocal calls
        calls += 1
        raise TransientLLMError("rate limited", retry_after=2.0)

    def sleep(_: float) -> None:
        nonlocal stopping
        stopping = True

    client = OpenAICompatibleLLM(
        api_key="not-a-real-key",
        transport=transport,
        sleep=sleep,
        should_stop=lambda: stopping,
    )
    with pytest.raises(TransientLLMError):
        client.complete(instruction="Answer.", payload={}, response_model=Answer)

    assert calls == 1


class _FakeResponse:
    """A urlopen() result whose reads are scripted."""

    def __init__(self, reads, on_read=None):
        self._reads = list(reads)
        self._on_read = on_read

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _size=-1):
        if self._on_read:
            self._on_read()
        item = self._reads.pop(0) if self._reads else b""
        if isinstance(item, Exception):
            raise item
        return item


def _call(monkeypatch, response, *, monotonic=None):
    from fabguard import llm

    monkeypatch.setattr(llm._OPENER, "open", lambda *a, **k: response)
    kwargs = {"monotonic": monotonic} if monotonic else {}
    return llm._default_transport("http://provider/v1", {}, b"{}", 5.0, **kwargs)


def test_transport_returns_a_normal_response(monkeypatch):
    response = _FakeResponse([b'{"choices":', b" []}", b""])
    assert _call(monkeypatch, response) == {"choices": []}


def test_slow_trickling_provider_is_cut_off_by_a_total_deadline(monkeypatch):
    """urlopen's timeout is per socket read, so a drip-feed used to run unbounded."""
    from fabguard.llm import TransientLLMError

    now = [0.0]

    def tick():
        now[0] += 2.0  # every read "takes" 2 s; the 5 s budget runs out on the third

    response = _FakeResponse([b"{", b" ", b" ", b" ", b"}"], on_read=tick)
    with pytest.raises(TransientLLMError):
        _call(monkeypatch, response, monotonic=lambda: now[0])


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError("reset by peer"),
        http.client.IncompleteRead(b"{"),
    ],
)
def test_errors_while_reading_the_body_are_transient(monkeypatch, error):
    from fabguard.llm import TransientLLMError

    with pytest.raises(TransientLLMError):
        _call(monkeypatch, _FakeResponse([b"{", error]))


def test_non_json_and_oversized_bodies_are_invalid_output_not_transient(monkeypatch):
    from fabguard import llm
    from fabguard.llm import InvalidStructuredOutput

    with pytest.raises(InvalidStructuredOutput):
        _call(monkeypatch, _FakeResponse([b"<html>", b""]))
    huge = [b"x" * llm._READ_CHUNK_BYTES] * (llm._MAX_RESPONSE_BYTES // llm._READ_CHUNK_BYTES + 2)
    with pytest.raises(InvalidStructuredOutput, match="too large"):
        _call(monkeypatch, _FakeResponse(huge))


def _http_error(code: int):
    import io
    import urllib.error

    return urllib.error.HTTPError("http://provider/v1", code, "error", {}, io.BytesIO(b"{}"))


def _raising_urlopen(error):
    def urlopen(*args, **kwargs):
        raise error

    return urlopen


@pytest.mark.parametrize("code", [401, 403, 404])
def test_rejected_credentials_or_model_are_a_configuration_error(monkeypatch, code):
    """A bad key or model name is the same for every incident, so it is not a domain failure."""
    from fabguard import llm
    from fabguard.llm import ProviderConfigurationError, TransientLLMError

    monkeypatch.setattr(llm._OPENER, "open", _raising_urlopen(_http_error(code)))
    with pytest.raises(ProviderConfigurationError) as caught:
        llm._default_transport("http://provider/v1", {}, b"{}", 5.0)
    assert not isinstance(caught.value, TransientLLMError)
    assert str(code) in str(caught.value)


@pytest.mark.parametrize("code", [400, 422])
def test_a_rejected_request_stays_a_plain_llm_error(monkeypatch, code):
    from fabguard import llm
    from fabguard.llm import LLMError, ProviderConfigurationError

    monkeypatch.setattr(llm._OPENER, "open", _raising_urlopen(_http_error(code)))
    with pytest.raises(LLMError) as caught:
        llm._default_transport("http://provider/v1", {}, b"{}", 5.0)
    assert not isinstance(caught.value, ProviderConfigurationError)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://api.example.com/v1",
        "ftp://api.example.com/v1",
        "api.example.com/v1",
        "https://user:pass@api.example.com/v1",
        "https:///v1",
        "http://localhost.example.com/v1",
    ],
)
def test_base_url_must_be_https_or_loopback_when_a_key_is_sent(base_url):
    from fabguard.llm import ProviderConfigurationError

    with pytest.raises(ProviderConfigurationError, match="FABGUARD_LLM_BASE_URL"):
        OpenAICompatibleLLM(api_key="not-a-real-key", base_url=base_url)


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.groq.com/openai/v1",
        "https://gateway.internal:8443/v1/",
        "http://localhost:11434/v1",
        "http://127.0.0.1:8080/v1",
        "http://[::1]:8080/v1",
    ],
)
def test_https_and_loopback_base_urls_are_accepted(base_url):
    assert OpenAICompatibleLLM(api_key="not-a-real-key", base_url=base_url).base_url == base_url


def test_a_redirect_is_not_followed_so_the_key_is_not_replayed_elsewhere():
    """urllib keeps the Authorization header across a redirect to another host."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from fabguard import llm
    from fabguard.llm import LLMError

    seen: list[str | None] = []

    class Sink(BaseHTTPRequestHandler):
        def do_GET(self):  # urllib turns the redirected POST into a GET
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices": []}')

        def log_message(self, *args):
            pass

    sink = HTTPServer(("127.0.0.1", 0), Sink)
    target = f"http://127.0.0.1:{sink.server_port}/capture"

    class Redirector(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

        def log_message(self, *args):
            pass

    redirector = HTTPServer(("127.0.0.1", 0), Redirector)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (sink, redirector)]
    for thread in threads:
        thread.start()
    try:
        with pytest.raises(LLMError, match="HTTP 302"):
            llm._default_transport(
                f"http://127.0.0.1:{redirector.server_port}/chat/completions",
                {"Authorization": "Bearer secret-key"},
                b"{}",
                5.0,
            )
    finally:
        for server in (sink, redirector):
            server.shutdown()
            server.server_close()
    assert seen == []
