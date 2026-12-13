import asyncio

import httpx
import pytest

from app.ai_engine import AIEngine, AIEngineError, ProviderConfig, _ADAPTERS, provider_status


class FakeAdapter:
    def __init__(self, chunks, error=None, usage=None):
        self.chunks = chunks
        self.error = error
        self.usage = usage
        self.calls = []
        self.check_calls = []

    async def stream(self, config, model, messages, usage=None):
        self.calls.append((config.name, model, messages))
        if self.error:
            raise self.error
        for chunk in self.chunks:
            yield chunk
        if self.usage and usage is not None:
            usage.update(self.usage)

    async def check(self, config):
        self.check_calls.append(config.name)
        return {"provider": config.name, "available": True, "message": "Connected."}


def _configured_provider(name, model):
    return ProviderConfig(name, model, "http://127.0.0.1:11434" if name == "ollama" else "https://provider.test", "key")


def test_local_only_never_attempts_cloud_provider(monkeypatch):
    ollama = FakeAdapter(["local answer"])
    openai = FakeAdapter(["should not be called"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, "model"))
    monkeypatch.setitem(_ADAPTERS, "ollama", ollama)
    monkeypatch.setitem(_ADAPTERS, "openai", openai)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "private text"}],
        mode="local-only",
    ))

    assert result.provider == "ollama"
    assert result.text == "local answer"
    assert len(ollama.calls) == 1
    assert openai.calls == []


def test_generate_forwards_ollama_retry_status_to_caller(monkeypatch):
    from app.ai_engine import ProviderNotice

    local = FakeAdapter([ProviderNotice("Local Ollama temporarily failed before responding. Retrying..."), "answer"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, "llama3.2:3b"))
    monkeypatch.setitem(_ADAPTERS, "ollama", local)
    status_messages = []
    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "hi"}], mode="local-only", on_status=status_messages.append,
    ))
    assert result.text == "answer"
    assert status_messages == ["Local Ollama temporarily failed before responding. Retrying..."]


def test_local_only_rejects_manually_selected_cloud_provider():
    with pytest.raises(AIEngineError, match="only allows the local Ollama"):
        asyncio.run(AIEngine().generate(
            [{"role": "user", "content": "private text"}],
            mode="local-only",
            provider="openai",
        ))


def test_local_first_falls_back_to_configured_cloud_provider(monkeypatch):
    local = FakeAdapter([], httpx.ConnectError("unavailable"))
    cloud = FakeAdapter(["cloud", " answer"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "ollama", local)
    monkeypatch.setitem(_ADAPTERS, "openai", cloud)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "request"}],
        mode="local-first",
        provider="ollama",
    ))

    assert result.provider == "openai"
    assert result.model == "openai-model"
    assert result.text == "cloud answer"
    assert result.fallback_from and "Could not connect to Ollama" in result.fallback_from


def test_automatic_coding_agent_uses_selected_ollama_then_falls_back_to_gemini(monkeypatch):
    local = FakeAdapter([], httpx.ConnectError("local Ollama is unavailable"))
    gemini = FakeAdapter(["Gemini coding response"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "ollama", local)
    monkeypatch.setitem(_ADAPTERS, "gemini", gemini)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "inspect the test project"}],
        mode="automatic",
        provider="ollama",
        model="llama3.2:3b",
        allow_local_fallback=True,
    ))

    assert local.calls[0][1] == "llama3.2:3b"
    assert result.provider == "gemini"
    assert result.text == "Gemini coding response"
    assert result.fallback_from and "Could not connect to Ollama" in result.fallback_from


def test_cloud_first_stream_reports_provider_and_tokens(monkeypatch):
    cloud = FakeAdapter(["hello", " world"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "openai", cloud)
    events = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "request"}],
        mode="cloud-first",
    )))

    assert events[0] == {"type": "meta", "provider": "openai", "model": "openai-model"}
    assert [event.get("text") for event in events if event["type"] == "token"] == ["hello", " world"]
    assert events[-1] == {"type": "done", "usage": None}


def test_gemini_adapter_streams_mocked_generation_and_usage(monkeypatch):
    lines = [
        'data: {"candidates":[{"content":{"parts":[{"text":"Gemini"}]}}],"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":2}}',
        'data: {"candidates":[{"content":{"parts":[{"text":" reply"}]}}]}',
    ]
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", _fake_client_factory(lines))
    usage = {}
    config = ProviderConfig("gemini", "gemini-test", "https://generativelanguage.test/v1beta", "test-key")

    chunks = asyncio.run(_collect(_ADAPTERS["gemini"].stream(
        config, "gemini-test", [{"role": "user", "content": "test prompt"}], usage,
    )))

    assert "".join(chunks) == "Gemini reply"
    assert usage == {"prompt_tokens": 4, "completion_tokens": 2}


def test_gemini_simple_hi_uses_documented_default_generation_parameters(monkeypatch):
    lines = ['data: {"candidates":[{"content":{"parts":[{"text":"Hello!"}]}}]}']
    captured = {}

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, method, endpoint, **kwargs):
            captured.update(method=method, endpoint=endpoint, **kwargs)
            return _FakeSSEResponse(lines)

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    config = ProviderConfig("gemini", "gemini-3.8-flash", "https://generativelanguage.test/v1beta", "test-key")
    chunks = asyncio.run(_collect(_ADAPTERS["gemini"].stream(
        config, config.model, [{"role": "user", "content": "hi"}],
    )))

    assert "".join(chunks) == "Hello!"
    assert captured["endpoint"].endswith("/models/gemini-3.8-flash:streamGenerateContent?alt=sse")
    assert captured["json"] == {
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}},
    }
    assert not {"temperature", "topP", "topK", "candidateCount"} & captured["json"].keys()
    assert captured["headers"]["x-goog-api-key"] == "test-key"


@pytest.mark.parametrize(("status", "payload", "expected"), [
    (404, {"error": {"status": "NOT_FOUND", "message": "models/bad-model not found"}}, "models/bad-model not found"),
    (401, {"error": {"status": "UNAUTHENTICATED", "message": "Invalid API key secret-value"}}, "Invalid API key [redacted]"),
    (403, {"error": {"status": "PERMISSION_DENIED", "message": "quota exceeded for project"}}, "quota exceeded"),
    (429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "rate limit exceeded"}}, "rate limit exceeded"),
    (400, {"error": {"status": "INVALID_ARGUMENT", "message": "Invalid JSON request: malformed contents"}}, "malformed contents"),
    (503, {"error": {"status": "UNAVAILABLE", "message": "model is experiencing high demand"}}, "temporarily unavailable"),
])
def test_gemini_http_errors_include_safe_diagnostic(status, payload, expected):
    from app.ai_engine import _provider_error

    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:streamGenerateContent")
    response = httpx.Response(status, request=request, json=payload)
    mapped = _provider_error("gemini", httpx.HTTPStatusError("upstream error", request=request, response=response), secret="secret-value")
    assert expected in str(mapped)
    assert "secret-value" not in str(mapped)
    assert f"HTTP {status}" in str(mapped)


def test_gemini_retry_after_header_is_respected():
    from app.ai_engine import _gemini_retry_after

    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:streamGenerateContent")
    response = httpx.Response(503, request=request, headers={"Retry-After": "7"})
    error = httpx.HTTPStatusError("unavailable", request=request, response=response)
    assert _gemini_retry_after(error) == 7.0


def test_gemini_health_checks_selected_model(monkeypatch):
    response = type("Response", (), {
        "json": lambda self: {"models": [{"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]}]},
        "raise_for_status": lambda self: None,
    })()

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["timeout"].read == 20

        async def __aenter__(self): return self
        async def __aexit__(self, *args): return None
        async def get(self, *args, **kwargs): return response

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    config = ProviderConfig("gemini", "gemini-3.8-flash", "https://generativelanguage.test/v1beta", "test-key")
    result = asyncio.run(_ADAPTERS["gemini"].check(config))
    assert result["available"] is True
    assert result["message"] == "Connected to Gemini (gemini-3.8-flash)."


def test_gemini_health_reports_model_not_enabled(monkeypatch):
    response = type("Response", (), {
        "json": lambda self: {"models": [{"name": "models/gemini-3.8-flash"}]},
        "raise_for_status": lambda self: None,
    })()

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return None
        async def get(self, *args, **kwargs): return response

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    config = ProviderConfig("gemini", "gemini-3-not-enabled", "https://generativelanguage.test/v1beta", "test-key")
    result = asyncio.run(_ADAPTERS["gemini"].check(config))
    assert result["available"] is False
    assert "not available to this key" in result["message"]


def test_gemini_health_rejects_model_without_generate_content(monkeypatch):
    response = type("Response", (), {
        "json": lambda self: {"models": [{"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["embedContent"]}]},
        "raise_for_status": lambda self: None,
    })()
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return None
        async def get(self, *args, **kwargs): return response
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    result = asyncio.run(_ADAPTERS["gemini"].check(ProviderConfig(
        "gemini", "gemini-3.8-flash", "https://generativelanguage.test/v1beta", "test-key",
    )))
    assert result["available"] is False
    assert "does not support generateContent" in result["message"]


def _gemini_http_response(status, message="model is experiencing high demand", retry_after=None, lines=None, fail_after_lines=False, reason=None, request_id=None):
    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:streamGenerateContent")
    reason = reason or {
        400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED",
        404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED", 503: "UNAVAILABLE",
    }.get(status, "UNKNOWN")
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    if request_id:
        headers["x-goog-request-id"] = request_id
    body = httpx.Response(status, request=request, json={
        "error": {"code": status, "status": reason, "message": message},
    }, headers=headers)

    class Response:
        is_error = status >= 400
        headers = body.headers
        status_code = status

        def json(self): return body.json()

        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): await body.aread()
        def raise_for_status(self): body.raise_for_status()
        async def aiter_lines(self):
            for line in lines or []:
                yield line
            if fail_after_lines:
                raise httpx.HTTPStatusError("late stream error", request=request, response=body)

    return Response()


def _gemini_response_client_factory(responses):
    calls = {"count": 0}
    class Client:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs):
            response = responses[min(calls["count"], len(responses) - 1)]
            calls["count"] += 1
            return response
    return Client, calls


def test_gemini_retries_503_and_succeeds_on_third_attempt(monkeypatch):
    from app.ai_engine import ProviderNotice

    responses = [
        _gemini_http_response(503, retry_after="0"),
        _gemini_http_response(503),
        _gemini_http_response(200, lines=['data: {"candidates":[{"content":{"parts":[{"text":"hello"}]}}]}']),
    ]
    client, calls = _gemini_response_client_factory(responses)
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", client)
    monkeypatch.setattr("app.ai_engine._gemini_retry_delay", lambda attempt: 0)
    config = ProviderConfig("gemini", "gemini-test", "https://generativelanguage.test/v1beta", "test-key")

    chunks = asyncio.run(_collect(_ADAPTERS["gemini"].stream(
        config, config.model, [{"role": "user", "content": "hi"}],
    )))

    assert isinstance(chunks[0], ProviderNotice)
    assert chunks[0].details == "Gemini is temporarily overloaded. Retrying..."
    assert isinstance(chunks[1], ProviderNotice)
    assert chunks[2] == "hello"
    assert calls["count"] == 3


def test_gemini_logs_sanitized_upstream_body_and_request_id(monkeypatch):
    from app.ai_engine import _log_gemini_upstream_error

    logged = []
    monkeypatch.setattr("app.ai_engine.logger.warning", lambda template, value: logged.append(template % value))
    response = _gemini_http_response(
        503, "Service busy; api_key=private-upstream-value", request_id="google-request-123",
    )
    diagnostic = _log_gemini_upstream_error(response, "private-upstream-value", "gemini-3.8-flash", 2)

    assert diagnostic["upstream_status"] == 503
    assert diagnostic["category"] == "temporary_overload"
    assert diagnostic["request_id"] == "google-request-123"
    log_text = "\n".join(logged)
    assert "google-request-123" in log_text
    assert "Service busy" in log_text
    assert "private-upstream-value" not in log_text
    assert "prompt" not in log_text.lower()


def test_gemini_retries_transient_429_rate_limit_but_not_quota(monkeypatch):
    client, calls = _gemini_response_client_factory([
        _gemini_http_response(429, "Rate limit exceeded for requests per minute", retry_after="0"),
        _gemini_http_response(200, lines=['data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}']),
    ])
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", client)
    monkeypatch.setattr("app.ai_engine._gemini_retry_delay", lambda attempt: 0)
    config = ProviderConfig("gemini", "gemini-test", "https://generativelanguage.test/v1beta", "test-key")
    chunks = asyncio.run(_collect(_ADAPTERS["gemini"].stream(config, config.model, [{"role": "user", "content": "synthetic"}])))
    assert "".join(item for item in chunks if isinstance(item, str)) == "ok"
    assert calls["count"] == 2

    client, calls = _gemini_response_client_factory([
        _gemini_http_response(429, "Quota exceeded for this project", retry_after="0"),
    ])
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", client)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_collect(_ADAPTERS["gemini"].stream(config, config.model, [{"role": "user", "content": "synthetic"}])))
    assert calls["count"] == 1


@pytest.mark.parametrize(("code", "reason", "message", "category"), [
    (401, "UNAUTHENTICATED", "Invalid API key", "authentication_or_permission"),
    (404, "NOT_FOUND", "models/missing not found", "invalid_model_or_endpoint"),
    (400, "INVALID_ARGUMENT", "Unsupported generation configuration", "request_compatibility"),
    (429, "RESOURCE_EXHAUSTED", "Quota exceeded", "quota_exhausted"),
])
def test_gemini_error_categories_are_distinguished(code, reason, message, category):
    from app.ai_engine import _gemini_response_diagnostic

    response = _gemini_http_response(code, message, reason=reason)
    assert _gemini_response_diagnostic(response, "private-key")["category"] == category


def test_gemini_exhausted_503_preserves_status_and_google_details(monkeypatch):
    from app.ai_engine import AIEngine, _ADAPTERS

    client, calls = _gemini_response_client_factory([
        _gemini_http_response(503, "model is experiencing high demand") for _ in range(3)
    ])
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", client)
    monkeypatch.setattr("app.ai_engine._gemini_retry_delay", lambda attempt: 0)
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, "gemini-test"))
    events = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "hi"}], mode="cloud-only", provider="gemini",
    )))

    assert calls["count"] == 3
    assert sum(event["type"] == "status" for event in events) == 2
    assert events[-1]["type"] == "error"
    assert "temporarily unavailable (HTTP 503)" in events[-1]["details"]
    assert "UNAVAILABLE" in events[-1]["details"]
    assert "high demand" in events[-1]["details"]


def test_gemini_does_not_retry_after_first_streamed_chunk(monkeypatch):
    client, calls = _gemini_response_client_factory([_gemini_http_response(
        200,
        lines=['data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}'],
        fail_after_lines=True,
    )])
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", client)
    monkeypatch.setattr("app.ai_engine._gemini_retry_delay", lambda attempt: 0)
    config = ProviderConfig("gemini", "gemini-test", "https://generativelanguage.test/v1beta", "test-key")

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_collect(_ADAPTERS["gemini"].stream(
            config, config.model, [{"role": "user", "content": "hi"}],
        )))
    assert calls["count"] == 1


def test_automatic_local_fallback_requires_local_desktop_and_available_ollama(monkeypatch):
    from app.ai_engine import AIEngine

    client, _ = _gemini_response_client_factory([
        _gemini_http_response(503) for _ in range(3)
    ])
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", client)
    monkeypatch.setattr("app.ai_engine._gemini_retry_delay", lambda attempt: 0)
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    ollama = FakeAdapter(["local answer"])
    monkeypatch.setitem(_ADAPTERS, "ollama", ollama)

    blocked = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "hi"}], mode="automatic", provider="gemini",
    )))
    assert ollama.calls == []
    assert blocked[-1]["type"] == "error"

    allowed = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "hi"}], mode="automatic", provider="gemini",
        allow_local_fallback=True,
    )))
    assert ollama.calls
    assert ollama.check_calls == ["ollama"]
    assert allowed[-1]["type"] == "done"
    assert any(event.get("type") == "fallback" for event in allowed)

    class UnavailableOllama(FakeAdapter):
        async def check(self, config):
            self.check_calls.append(config.name)
            return {"provider": config.name, "available": False, "message": "Model is not installed."}

    unavailable_local = UnavailableOllama(["must not be generated"])
    monkeypatch.setitem(_ADAPTERS, "ollama", unavailable_local)
    unavailable = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "hi"}], mode="automatic", provider="gemini",
        allow_local_fallback=True,
    )))
    assert unavailable_local.check_calls == ["ollama"]
    assert unavailable_local.calls == []
    assert unavailable[-1]["type"] == "error"
    assert "Model is not installed" in unavailable[-1]["details"]


def test_selected_cloud_provider_failure_is_reported(monkeypatch):
    unavailable = FakeAdapter([], httpx.ConnectError("unavailable"))

    def provider_config(name):
        if name == "gemini":
            return _configured_provider(name, "gemini-test")
        return ProviderConfig(name, "", "http://127.0.0.1:11434" if name == "ollama" else "https://provider.test")

    monkeypatch.setattr("app.ai_engine.provider_config", provider_config)
    monkeypatch.setitem(_ADAPTERS, "gemini", unavailable)

    with pytest.raises(AIEngineError, match="Could not connect to Gemini"):
        asyncio.run(AIEngine().generate(
            [{"role": "user", "content": "request"}],
            mode="cloud-first",
            provider="gemini",
            model="gemini-test",
        ))


def test_ollama_retries_transient_http_failure_before_content(monkeypatch):
    from app.ai_engine import _ADAPTERS

    attempts = {"count": 0}
    request = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
    failure = httpx.Response(503, request=request, json={"error": "runner temporarily unavailable"})

    class StreamResponse:
        def __init__(self, status, lines=()):
            self.is_error = status >= 400
            self.headers = {}
            self.lines = lines

        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): return await failure.aread()
        def raise_for_status(self):
            if self.is_error:
                failure.raise_for_status()
        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return StreamResponse(503)
            return StreamResponse(200, [
                '{"message":{"content":"{"},"done":false}',
                '{"message":{"content":"\\\"ok\\\"}"},"done":true,"done_reason":"stop"}',
            ])

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    async def no_sleep(*_):
        return None
    monkeypatch.setattr("app.ai_engine.asyncio.sleep", no_sleep)
    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    chunks = asyncio.run(_collect(_ADAPTERS["ollama"].stream(
        config, config.model, [{"role": "user", "content": "hi"}],
    )))
    from app.ai_engine import ProviderNotice
    assert isinstance(chunks[0], ProviderNotice)
    assert "".join(item for item in chunks if isinstance(item, str)) == '{"ok"}'
    assert attempts["count"] == 2


def test_ollama_does_not_retry_after_delivering_partial_content(monkeypatch):
    from app.ai_engine import _ADAPTERS

    calls = {"count": 0}
    request = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
    failure = httpx.Response(503, request=request, json={"error": "temporary failure"})

    class StreamResponse:
        is_error = False
        headers = {}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): return b""
        def raise_for_status(self): pass
        async def aiter_lines(self):
            yield '{"message":{"content":"partial"},"done":false}'
            raise httpx.HTTPStatusError("stream interrupted", request=request, response=failure)

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs):
            calls["count"] += 1
            return StreamResponse()

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    with pytest.raises(AIEngineError, match="temporary HTTP 503"):
        asyncio.run(_collect(_ADAPTERS["ollama"].stream(
            config, config.model, [{"role": "user", "content": "hi"}],
        )))
    assert calls["count"] == 1


def test_ollama_retries_truncated_json_without_leaking_partial_output(monkeypatch):
    from app.ai_engine import ProviderNotice, _ADAPTERS

    calls = {"count": 0}

    class StreamResponse:
        is_error = False
        headers = {}

        def __init__(self, lines): self.lines = lines
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): return b""
        def raise_for_status(self): pass
        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                return StreamResponse(['{"message":{"content":"{\\"thought\\":"},"done":false}'])
            return StreamResponse([
                '{"message":{"content":"{\\"thought\\":\\"ready\\",\\"action\\":null,\\"is_complete\\":true}"},"done":false}',
                '{"done":true,"done_reason":"stop"}',
            ])

    async def no_sleep(*_): return None
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    monkeypatch.setattr("app.ai_engine.asyncio.sleep", no_sleep)
    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    chunks = asyncio.run(_collect(_ADAPTERS["ollama"].stream(
        config, config.model, [{"role": "user", "content": "hi"}], response_format="json",
    )))

    output = "".join(item for item in chunks if isinstance(item, str))
    assert calls["count"] == 2
    assert output == '{"thought":"ready","action":null,"is_complete":true}'
    assert any(isinstance(item, ProviderNotice) for item in chunks)


def test_ollama_rejects_truncated_and_empty_completions(monkeypatch):
    from app.ai_engine import _ADAPTERS

    class Response:
        is_error = False
        headers = {}
        def __init__(self, lines): self.lines = lines
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): return b""
        def raise_for_status(self): pass
        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs): return Response(['{"message":{"content":"partial"},"done":false}'])

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    with pytest.raises(AIEngineError, match="completion marker"):
        asyncio.run(_collect(_ADAPTERS["ollama"].stream(
            config, config.model, [{"role": "user", "content": "hi"}],
        )))

    class EmptyClient(Client):
        def stream(self, *args, **kwargs): return Response(['{"done":true,"done_reason":"stop"}'])

    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", EmptyClient)
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: config)
    with pytest.raises(AIEngineError, match="empty response"):
        asyncio.run(AIEngine().generate([{"role": "user", "content": "hi"}], mode="local-only"))


def test_ollama_json_response_mode_is_forwarded_for_coder_requests(monkeypatch):
    from app.ai_engine import _ADAPTERS

    captured = {}
    class Response:
        is_error = False
        headers = {}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): return b""
        def raise_for_status(self): pass
        async def aiter_lines(self):
            yield '{"message":{"content":"{\\\"action\\\":null,\\\"is_complete\\\":true,\\\"thought\\\":\\\"done\\\"}"},"done":true}'
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, method, url, **kwargs):
            captured.update(method=method, url=url, **kwargs)
            return Response()

    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: config)
    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "return JSON"}],
        mode="local-only", response_format="json",
    ))
    assert result.text.startswith("{")
    assert captured["json"]["format"] == "json"
    assert captured["json"]["options"]["num_ctx"] == 8192


def test_gemini_coding_generation_requests_json_mime_type(monkeypatch):
    from app.ai_engine import AIEngine, AIResult

    captured = {}

    class JsonGemini:
        async def stream(self, config, model, messages, usage=None, response_format=None):
            captured["response_format"] = response_format
            yield '{"thought":"ok","action":null,"is_complete":true}'

        async def check(self, config):
            return {"provider": "gemini", "available": True, "message": "ready"}

    monkeypatch.setitem(_ADAPTERS, "gemini", JsonGemini())
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: ProviderConfig("gemini", "gemini-test", "https://provider.test", "test-key"))
    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "return json"}], mode="cloud-only", provider="gemini", response_format="json",
    ))
    assert result.provider == "gemini"
    assert captured["response_format"] == "json"


def test_ollama_retries_timeout_before_content(monkeypatch):
    from app.ai_engine import _ADAPTERS

    calls = {"count": 0}

    class Response:
        is_error = False
        headers = {}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aread(self): return b""
        def raise_for_status(self): pass
        async def aiter_lines(self):
            yield '{"message":{"content":"ok"},"done":true,"done_reason":"stop"}'

    class StreamRequest:
        def __init__(self, should_timeout): self.should_timeout = should_timeout
        async def __aenter__(self):
            if self.should_timeout:
                raise httpx.ReadTimeout("local Ollama did not respond")
            return Response()
        async def __aexit__(self, *args): return False

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs):
            calls["count"] += 1
            return StreamRequest(calls["count"] == 1)

    async def no_sleep(*_): return None
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    monkeypatch.setattr("app.ai_engine.asyncio.sleep", no_sleep)
    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    chunks = asyncio.run(_collect(_ADAPTERS["ollama"].stream(
        config, config.model, [{"role": "user", "content": "hi"}],
    )))
    from app.ai_engine import ProviderNotice
    assert isinstance(chunks[0], ProviderNotice)
    assert chunks[1:] == ["ok"]
    assert calls["count"] == 2


def test_cloud_only_uses_only_gemini(monkeypatch):
    gemini = FakeAdapter(["cloud answer"])
    ollama = FakeAdapter(["should not be called"])
    openai = FakeAdapter(["should not be called"])

    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "gemini", gemini)
    monkeypatch.setitem(_ADAPTERS, "ollama", ollama)
    monkeypatch.setitem(_ADAPTERS, "openai", openai)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "request"}],
        mode="cloud-only",
    ))

    assert result.provider == "gemini"
    assert result.text == "cloud answer"
    assert ollama.calls == []
    assert openai.calls == []


def test_cloud_only_unavailable_gemini_does_not_fall_back_to_ollama(monkeypatch):
    unavailable_gemini = FakeAdapter([], httpx.ConnectError("unavailable"))
    ollama = FakeAdapter(["should not be called"])

    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "gemini", unavailable_gemini)
    monkeypatch.setitem(_ADAPTERS, "ollama", ollama)

    with pytest.raises(AIEngineError, match="Could not connect to Gemini"):
        asyncio.run(AIEngine().generate(
            [{"role": "user", "content": "request"}],
            mode="cloud-only",
        ))

    assert ollama.calls == []


def test_cloud_only_stream_reports_gemini_failure_without_local_fallback(monkeypatch):
    unavailable_gemini = FakeAdapter([], httpx.ConnectError("unavailable"))
    ollama = FakeAdapter(["should not be called"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "gemini", unavailable_gemini)
    monkeypatch.setitem(_ADAPTERS, "ollama", ollama)

    events = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "request"}],
        mode="cloud-only",
    )))

    assert events[-1]["type"] == "error"
    assert "Could not connect to Gemini" in events[-1]["details"]
    assert ollama.calls == []


def test_automatic_prefers_ollama_then_falls_back_to_gemini(monkeypatch):
    ollama = FakeAdapter([], httpx.ConnectError("unavailable"))
    gemini = FakeAdapter(["Gemini answer"])
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "ollama", ollama)
    monkeypatch.setitem(_ADAPTERS, "gemini", gemini)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "request"}],
        mode="automatic",
        allow_local_fallback=True,
    ))

    assert result.provider == "gemini"
    assert ollama.calls and gemini.calls


def test_explicit_and_legacy_provider_orders():
    from app.ai_engine import _provider_order

    assert _provider_order("local-only", None) == ["ollama"]
    assert _provider_order("cloud-only", None) == ["gemini"]
    assert _provider_order("automatic", None) == ["ollama", "gemini"]
    assert "openai" in _provider_order("local-first", None)
    assert "openai" in _provider_order("cloud-first", None)
    with pytest.raises(AIEngineError, match="only allows the Gemini"):
        _provider_order("cloud-only", "ollama")


async def _collect(iterator):
    return [event async for event in iterator]


def test_provider_status_never_returns_credentials():
    assert all("api_key" not in provider and "key" not in provider for provider in provider_status())


def test_anthropic_payload_moves_system_out_and_opens_with_a_user_turn():
    from app.ai_engine import _anthropic_payload

    payload = _anthropic_payload(
        "claude-test",
        [
            {"role": "system", "content": "You are Nova."},
            {"role": "assistant", "content": "stale reply from a truncated history"},
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "answer"},
        ],
        max_tokens=1024,
    )

    assert payload["system"] == "You are Nova."
    assert payload["max_tokens"] == 1024
    assert payload["stream"] is True
    assert [turn["role"] for turn in payload["messages"]] == ["user", "assistant"]
    assert payload["messages"][0]["content"] == "first\n\nsecond"
    assert all(turn["role"] != "system" for turn in payload["messages"])


class _FakeSSEResponse:
    def __init__(self, lines):
        self.lines = lines
        self.is_error = False

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _fake_client_factory(lines):
    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeSSEResponse(lines)

    return _FakeClient


def test_anthropic_adapter_streams_text_and_records_usage(monkeypatch):
    lines = [
        'data: {"type":"message_start","message":{"usage":{"input_tokens":12,"output_tokens":1}}}',
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello"}}',
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":" there"}}',
        'data: {"type":"message_delta","usage":{"output_tokens":7}}',
        'data: {"type":"message_stop"}',
    ]
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", _fake_client_factory(lines))
    usage = {}
    config = ProviderConfig("anthropic", "claude-test", "https://api.anthropic.test", "test-key")

    chunks = asyncio.run(_collect(_ADAPTERS["anthropic"].stream(
        config, "claude-test", [{"role": "user", "content": "hi"}], usage,
    )))

    assert "".join(chunks) == "Hello there"
    assert usage == {"prompt_tokens": 12, "completion_tokens": 7}


def test_anthropic_stream_raises_on_error_event(monkeypatch):
    lines = ['data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}']
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", _fake_client_factory(lines))
    config = ProviderConfig("anthropic", "claude-test", "https://api.anthropic.test", "test-key")

    with pytest.raises(AIEngineError, match="Overloaded"):
        asyncio.run(_collect(_ADAPTERS["anthropic"].stream(
            config, "claude-test", [{"role": "user", "content": "hi"}],
        )))


def test_anthropic_routes_only_in_cloud_capable_modes():
    from app.ai_engine import _provider_order

    assert "anthropic" in _provider_order("cloud-first", None)
    assert "anthropic" in _provider_order("local-first", None)
    with pytest.raises(AIEngineError):
        _provider_order("local-only", "anthropic")


def test_generate_and_stream_surface_provider_usage(monkeypatch):
    adapter = FakeAdapter(["answer"], usage={"prompt_tokens": 5, "completion_tokens": 2})
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: _configured_provider(name, f"{name}-model"))
    monkeypatch.setitem(_ADAPTERS, "openai", adapter)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "request"}], mode="cloud-first",
    ))
    assert result.usage == {"prompt_tokens": 5, "completion_tokens": 2}

    events = asyncio.run(_collect(AIEngine().stream(
        [{"role": "user", "content": "request"}], mode="cloud-first",
    )))
    assert events[-1] == {"type": "done", "usage": {"prompt_tokens": 5, "completion_tokens": 2}}


def test_ollama_auto_selects_installed_coding_model_when_default_unset(monkeypatch):
    from app.ai_engine import OllamaAdapter

    class AutoOllama(OllamaAdapter):
        def __init__(self):
            self.selected_models = []

        async def list_models(self, config):
            return [
                {"name": "nomic-embed-text:latest", "is_embedding": True, "coding_capable": False},
                {"name": "qwen2.5-coder:7b", "is_embedding": False, "coding_capable": True},
            ]

        async def stream(self, config, model, messages, usage=None, response_format=None, temperature=None):
            self.selected_models.append(model)
            yield "ok"

    adapter = AutoOllama()
    monkeypatch.setitem(_ADAPTERS, "ollama", adapter)
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: ProviderConfig("ollama", "", "http://127.0.0.1:11434"))

    result = asyncio.run(AIEngine().generate([{"role": "user", "content": "hi"}], mode="local-only"))
    assert result.model == "qwen2.5-coder:7b"
    assert adapter.selected_models == ["qwen2.5-coder:7b"]


def test_ollama_config_update_rejects_non_loopback_and_applies_bounds(monkeypatch):
    from app.config import settings

    original_url = settings.ollama_base_url
    original_ctx = settings.ollama_num_ctx
    original_temp = settings.ollama_coding_temperature
    try:
        with pytest.raises(AIEngineError, match="loopback"):
            AIEngine().update_ollama_config(base_url="https://remote-ollama.example.com")

        updated = AIEngine().update_ollama_config(
            base_url="http://127.0.0.1:11434/",
            num_ctx=16384,
            coding_temperature=0.05,
            keep_alive="15m",
        )
        assert updated["base_url"] == "http://127.0.0.1:11434"
        assert updated["num_ctx"] == 16384
        assert updated["coding_temperature"] == 0.05
        assert updated["keep_alive"] == "15m"
    finally:
        settings.ollama_base_url = original_url
        settings.ollama_num_ctx = original_ctx
        settings.ollama_coding_temperature = original_temp



def test_ollama_normalizes_native_tool_call_conversation_without_dropping_fields():
    from app.ai_engine import _normalize_messages

    assistant_tool_call = {
        "id": "call-1",
        "function": {"name": "list_directory", "arguments": {"path": "frontend/src"}},
    }
    normalized = _normalize_messages([
        {"role": "system", "content": "system"},
        {"role": "assistant", "content": "", "tool_calls": [assistant_tool_call]},
        {"role": "tool", "tool_name": "list_directory", "content": '{"status":"success"}'},
        {"role": "user", "content": "continue"},
        {"role": "developer", "content": "must be omitted"},
    ])

    assert normalized == [
        {"role": "system", "content": "system"},
        {"role": "assistant", "content": "", "tool_calls": [assistant_tool_call]},
        {"role": "tool", "content": '{"status":"success"}', "tool_name": "list_directory"},
        {"role": "user", "content": "continue"},
    ]


def test_ollama_native_tool_generation_sends_function_schemas_and_returns_calls(monkeypatch):
    from app.ai_engine import AIEngine, ProviderConfig

    captured = {}
    calls = [{"id": "call-1", "function": {"name": "list_directory", "arguments": {"path": "frontend/src", "depth": 1}}}]

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {
                "message": {"role": "assistant", "content": "", "tool_calls": calls},
                "done": True,
                "done_reason": "tool_calls",
                "prompt_eval_count": 100,
                "eval_count": 10,
            }

    class Client:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, url, **kwargs):
            captured.update(url=url, **kwargs)
            return Response()

    config = ProviderConfig("ollama", "llama3.2:3b", "http://127.0.0.1:11434")
    monkeypatch.setattr("app.ai_engine.httpx.AsyncClient", Client)
    monkeypatch.setattr("app.ai_engine.provider_config", lambda name: config)

    result = asyncio.run(AIEngine().generate(
        [{"role": "user", "content": "inspect frontend/src"}],
        mode="local-only",
        tools=[{"type": "function", "function": {"name": "list_directory", "parameters": {"type": "object"}}}],
        response_format="json",
    ))

    assert captured["url"].endswith("/api/chat")
    assert captured["json"]["stream"] is False
    assert captured["json"]["tools"][0]["function"]["name"] == "list_directory"
    assert "format" not in captured["json"]
    assert result.tool_calls == calls
    assert result.assistant_message["tool_calls"] == calls
    assert result.usage == {"prompt_tokens": 100, "completion_tokens": 10}
