import asyncio
import email.utils
import ipaddress
import json
import logging
import random
from dataclasses import dataclass
from typing import AsyncIterator, Callable, Literal, Protocol
from urllib.parse import urlparse

import httpx

from .config import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Gemini retry helpers
# ---------------------------------------------------------------------------

_GEMINI_MAX_ATTEMPTS = 3
_OLLAMA_MAX_ATTEMPTS = 3


def _gemini_response_diagnostic(response: httpx.Response, secret: str = "") -> dict[str, str | int | None]:
    """Return a bounded, credential-safe summary of a Gemini error response.

    Only Google error metadata is retained. Request contents and response headers
    other than known request-ID fields are never logged.
    """
    import re

    payload: dict = {}
    try:
        decoded = response.json()
        if isinstance(decoded, dict):
            payload = decoded
    except (ValueError, TypeError):
        pass

    error = payload.get("error", {})
    if not isinstance(error, dict):
        error = {}
    status_name = _safe_provider_message(str(error.get("status", "")), secret)
    message = _safe_provider_message(str(error.get("message", "")), secret)
    code = error.get("code") if isinstance(error.get("code"), (int, str)) else response.status_code
    reason = status_name.upper()
    lower_message = message.lower()

    if "quota exceeded" in lower_message or "quota exhausted" in lower_message or "quota limit" in lower_message:
        category = "quota_exhausted"
    elif response.status_code == 429 or "rate limit" in lower_message or "too many requests" in lower_message:
        category = "rate_limited"
    elif reason == "RESOURCE_EXHAUSTED":
        category = "quota_exhausted"
    elif response.status_code in (401, 403) or reason in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
        category = "authentication_or_permission"
    elif response.status_code == 404 or reason == "NOT_FOUND":
        category = "invalid_model_or_endpoint"
    elif response.status_code == 400 or reason == "INVALID_ARGUMENT":
        category = "request_compatibility"
    elif response.status_code == 503 or reason == "UNAVAILABLE":
        category = "temporary_overload"
    elif response.status_code >= 500:
        category = "upstream_failure"
    else:
        category = "provider_rejection"

    request_id = None
    for header_name in ("x-goog-request-id", "x-request-id", "x-guploader-uploadid"):
        candidate = response.headers.get(header_name, "")
        if candidate:
            request_id = candidate
            break
    if not request_id:
        details = error.get("details", [])
        if isinstance(details, list):
            for item in details:
                if isinstance(item, dict) and isinstance(item.get("requestId"), str):
                    request_id = item["requestId"]
                    break
    if request_id:
        request_id = re.sub(r"[^A-Za-z0-9._:/-]", "", request_id)[:128] or None

    safe_error_body = {
        "code": code,
        "status": status_name[:80] or None,
        "message": message[:400] or None,
    }
    return {
        "upstream_status": response.status_code,
        "category": category,
        "request_id": request_id,
        "safe_body": json.dumps({"error": safe_error_body}, ensure_ascii=False, separators=(",", ":")),
    }


def _gemini_retryable(error: Exception) -> bool:
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    category = _gemini_response_diagnostic(error.response).get("category")
    return category in {"temporary_overload", "rate_limited"}


def _log_gemini_upstream_error(response: httpx.Response, secret: str, model: str, attempt: int) -> dict:
    diagnostic = _gemini_response_diagnostic(response, secret)
    record = {
        "provider": "gemini",
        "model": model,
        "attempt": attempt,
        **diagnostic,
    }
    logger.warning("Gemini upstream error %s", json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return diagnostic


def _gemini_retry_delay(attempt: int) -> float:
    """Exponential back-off with jitter before the next request."""
    return min(30, 2**attempt) + random.uniform(0, 1)


def _gemini_retry_after(error: httpx.HTTPStatusError) -> float | None:
    value = error.response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return min(30.0, max(0.0, float(value)))
    except ValueError:
        try:
            retry_at = email.utils.parsedate_to_datetime(value)
            now = email.utils.parsedate_to_datetime(email.utils.formatdate(usegmt=True))
            return min(30.0, max(0.0, (retry_at - now).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return None


ProviderName = Literal["ollama", "gemini", "openai", "groq", "anthropic"]
RoutingMode = Literal["local-only", "cloud-only", "automatic", "local-first", "cloud-first"]


class AIEngineError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ProviderNotice:
    details: str


@dataclass(frozen=True)
class ProviderConfig:
    name: ProviderName
    model: str
    base_url: str
    api_key: str = ""

    @property
    def configured(self) -> bool:
        if self.name == "ollama":
            return bool(self.model) and _is_loopback_url(self.base_url)
        return bool(self.model and self.api_key)


@dataclass(frozen=True)
class AIResult:
    text: str
    provider: ProviderName
    model: str
    fallback_from: str | None = None
    # Token counts as reported by the provider, when it reports them:
    # {"prompt_tokens": int, "completion_tokens": int}
    usage: dict | None = None


def _is_loopback_url(value: str) -> bool:
    try:
        host = urlparse(value).hostname
        if not host:
            return False
        if host.lower() == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def provider_config(name: ProviderName) -> ProviderConfig:
    if name == "ollama":
        return ProviderConfig(name, settings.ollama_model, settings.ollama_base_url)
    if name == "gemini":
        return ProviderConfig(
            name, settings.gemini_model, "https://generativelanguage.googleapis.com/v1beta",
            settings.gemini_api_key,
        )
    if name == "openai":
        return ProviderConfig(name, settings.openai_model, settings.openai_base_url, settings.openai_api_key)
    if name == "anthropic":
        return ProviderConfig(
            name, settings.anthropic_model, settings.anthropic_base_url, settings.anthropic_api_key,
        )
    return ProviderConfig(name, settings.groq_model, settings.groq_base_url, settings.groq_api_key)


def provider_status() -> list[dict]:
    names: tuple[ProviderName, ...] = ("ollama", "gemini", "openai", "groq", "anthropic")
    return [
        {
            "provider": config.name,
            "model": config.model,
            "configured": config.configured,
            "local": config.name == "ollama",
        }
        for config in (provider_config(name) for name in names)
    ]


def _provider_order(mode: RoutingMode, preferred: ProviderName | None) -> list[ProviderName]:
    if mode == "local-only":
        if preferred and preferred != "ollama":
            raise AIEngineError("Local-only mode only allows the local Ollama provider.", status_code=422)
        return ["ollama"]
    if mode == "cloud-only":
        if preferred and preferred != "gemini":
            raise AIEngineError("Cloud-only mode only allows the Gemini provider.", status_code=422)
        return ["gemini"]
    if mode == "automatic":
        if preferred and preferred not in {"ollama", "gemini"}:
            raise AIEngineError("Automatic mode only allows Ollama and Gemini providers.", status_code=422)
        order: list[ProviderName] = ["ollama", "gemini"]
    elif mode == "local-first":
        order: list[ProviderName] = ["ollama", "openai", "gemini", "groq", "anthropic"]
    else:
        order = ["openai", "anthropic", "gemini", "groq", "ollama"]
    if preferred:
        order = [preferred] + [item for item in order if item != preferred]
    return order


def _normalize_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    return [
        {"role": item["role"], "content": item["content"]}
        for item in messages
        if item.get("role") in {"system", "user", "assistant"} and isinstance(item.get("content"), str)
    ]


def _record_usage(usage: dict | None, prompt_tokens, completion_tokens) -> None:
    """Copy provider-reported token counts into the caller's sink, ignoring absences."""
    if usage is None:
        return
    if isinstance(prompt_tokens, int) and prompt_tokens >= 0:
        usage["prompt_tokens"] = prompt_tokens
    if isinstance(completion_tokens, int) and completion_tokens >= 0:
        usage["completion_tokens"] = completion_tokens


def _safe_provider_message(message: str, secret: str = "") -> str:
    """Reduce an upstream error to safe, bounded text suitable for the UI."""
    import re

    message = message if isinstance(message, str) else ""
    if secret:
        message = message.replace(secret, "[redacted]")
    message = re.sub(r"(?i)([?&]key=)[^&\s]+", r"\1[redacted]", message)
    message = re.sub(r"(?i)(api[_ -]?key\s*[:=]\s*)[^\s,;]+", r"\1[redacted]", message)
    message = " ".join(message.split())
    return message[:400]


def _provider_error(provider: ProviderName, error: Exception, *, secret: str = "") -> AIEngineError:
    if isinstance(error, httpx.TimeoutException):
        if provider == "gemini":
            return AIEngineError("Gemini API request timed out. Check outbound access from the Nova API host and retry.")
        return AIEngineError(f"{provider.title()} request timed out. Check that the service is running and retry.")
    if isinstance(error, httpx.ConnectError):
        return AIEngineError(f"Could not connect to {provider.title()}. Check its URL and availability.")
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        detail = ""
        if provider == "ollama":
            try:
                payload = error.response.json()
                if isinstance(payload, dict):
                    detail = _safe_provider_message(payload.get("error", ""))
            except (ValueError, TypeError):
                pass
            if status in {408, 429} or status >= 500:
                return AIEngineError(
                    f"Ollama returned a temporary HTTP {status} error. "
                    f"{detail or 'Check that Ollama has enough memory and the model is loaded.'}",
                    status_code=503,
                )
            if status in {400, 404, 413, 422}:
                return AIEngineError(
                    f"Ollama rejected the request (HTTP {status}). "
                    f"{detail or 'Check the installed model and request size.'}",
                    status_code=502,
                )
        if provider == "gemini":
            diagnostic = _gemini_response_diagnostic(error.response, secret)
            try:
                safe_error = json.loads(diagnostic["safe_body"])["error"]
                detail = safe_error.get("message") or ""
                reason = safe_error.get("status") or ""
                if reason and detail and reason.lower() not in detail.lower():
                    detail = f"{reason}: {detail}"
                elif reason and not detail:
                    detail = reason
            except (KeyError, TypeError, ValueError):
                pass
        if provider == "gemini" and diagnostic["category"] == "quota_exhausted":
            return AIEngineError(
                f"Gemini quota exhausted (HTTP {status}). {detail or 'Check the Google AI project quota and billing.'}",
                status_code=502,
            )
        if provider == "gemini" and diagnostic["category"] == "rate_limited":
            return AIEngineError(
                f"Gemini rate limit reached (HTTP {status}). {detail or 'Wait briefly and retry.'}",
                status_code=502,
            )
        if provider == "gemini" and diagnostic["category"] == "temporary_overload":
            return AIEngineError(
                f"Gemini is temporarily unavailable (HTTP 503). {detail or 'Google reports temporary high demand. Please retry shortly.'}",
                status_code=503,
            )
        if provider == "gemini" and diagnostic["category"] == "invalid_model_or_endpoint":
            return AIEngineError(
                f"Gemini model or endpoint was not found (HTTP {status}). {detail or 'Verify GEMINI_MODEL and API version.'}",
                status_code=502,
            )
        if provider == "gemini" and diagnostic["category"] == "request_compatibility":
            return AIEngineError(
                f"Gemini rejected the request format (HTTP {status}). {detail or 'Check the GenerateContent request parameters.'}",
                status_code=502,
            )
        if status in {401, 403}:
            if provider == "gemini":
                return AIEngineError(
                    "Gemini denied API access (HTTP %d). %s Verify GEMINI_API_KEY and model access on the Nova API host." % (
                        status, detail or "Check the API key and Google AI API access."),
                    status_code=502,
                )
            return AIEngineError(f"{provider.title()} rejected its API credentials.", status_code=502)
        if status == 429:
            if provider == "gemini":
                return AIEngineError(
                    f"Gemini rate limit or quota reached (HTTP 429). {detail or 'Check project quota and billing, then retry.'}",
                    status_code=502,
                )
            return AIEngineError(f"{provider.title()} rate limit reached. Try again later.")
        if status in {400, 404, 413, 422}:
            if provider == "gemini" and status == 404:
                return AIEngineError(
                    f"Gemini model or endpoint was not found (HTTP 404). {detail or 'Verify GEMINI_MODEL and API version.'}",
                    status_code=502,
                )
            return AIEngineError(
                f"{provider.title()} rejected the request (HTTP {status}). {detail or 'Check the selected model and input.'}",
                status_code=502,
            )
        return AIEngineError(f"{provider.title()} returned an error (HTTP {status}).")
    if isinstance(error, (KeyError, ValueError, TypeError)):
        return AIEngineError(f"{provider.title()} returned an invalid response.")
    return AIEngineError(f"{provider.title()} could not complete the request.")


class ProviderAdapter(Protocol):
    async def stream(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict[str, str]],
        usage: dict | None = None,
    ) -> AsyncIterator[str | ProviderNotice]: ...

    async def check(self, config: ProviderConfig) -> dict: ...


class OllamaAdapter:
    @staticmethod
    def _retryable(error: Exception) -> bool:
        if isinstance(error, (httpx.TimeoutException, httpx.ConnectError)):
            return True
        return isinstance(error, httpx.HTTPStatusError) and (
            error.response.status_code in {408, 429} or error.response.status_code >= 500
        )

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        value = response.headers.get("Retry-After")
        if not value:
            return None
        try:
            return min(30.0, max(0.0, float(value)))
        except ValueError:
            return None

    async def list_models(self, config: ProviderConfig) -> list[dict]:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(f"{config.base_url.rstrip('/')}/api/tags")
            response.raise_for_status()
        models = response.json().get("models", [])
        return [
            {
                "name": item["name"],
                "size": item.get("size"),
                "modified_at": item.get("modified_at"),
            }
            for item in models
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]

    async def stream(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict[str, str]],
        usage: dict | None = None,
        response_format: str | None = None,
    ) -> AsyncIterator[str | ProviderNotice]:
        delivered_content = False
        attempt = 0
        timeout = httpx.Timeout(300, connect=10, read=300)
        while True:
            retry_delay: float | None = None
            buffered_json: list[str] = []
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    request_body = {
                        "model": model,
                        "messages": _normalize_messages(messages),
                        "stream": True,
                        "options": {
                            "num_ctx": settings.ollama_num_ctx,
                            "num_predict": settings.ollama_num_predict,
                        },
                    }
                    if response_format:
                        request_body["format"] = response_format
                    async with client.stream(
                        "POST",
                        f"{config.base_url.rstrip('/')}/api/chat",
                        json=request_body,
                    ) as response:
                        if response.is_error:
                            await response.aread()
                        response.raise_for_status()
                        saw_done = False
                        done_reason = None
                        async for line in response.aiter_lines():
                            if not line:
                                continue
                            try:
                                data = json.loads(line)
                            except json.JSONDecodeError as exc:
                                raise AIEngineError("Ollama returned malformed streaming JSON before completing the response.") from exc
                            if data.get("error"):
                                raise AIEngineError(f"Ollama reported an error: {_safe_provider_message(data['error'])}")
                            _record_usage(usage, data.get("prompt_eval_count"), data.get("eval_count"))
                            message = data.get("message") or {}
                            text = message.get("content", "") if isinstance(message, dict) else ""
                            if text:
                                if response_format == "json":
                                    buffered_json.append(text)
                                else:
                                    delivered_content = True
                                    yield text
                            if data.get("done") is True:
                                saw_done = True
                                done_reason = data.get("done_reason")
                        if not saw_done:
                            raise AIEngineError("Ollama stream ended before its completion marker; the response may be truncated.")
                        if done_reason in {"length", "max_tokens"}:
                            raise AIEngineError(
                                "Ollama stopped at its output token limit. Reduce the change to one file or increase OLLAMA_NUM_PREDICT."
                            )
                        if response_format == "json":
                            result = "".join(buffered_json)
                            if result:
                                delivered_content = True
                                yield result
                        return
            except (httpx.HTTPError, AIEngineError) as exc:
                retryable = self._retryable(exc) or (
                    response_format == "json"
                    and isinstance(exc, AIEngineError)
                    and any(phrase in str(exc) for phrase in (
                        "before its completion marker",
                        "malformed streaming JSON before completing the response",
                    ))
                )
                if delivered_content or not retryable or attempt + 1 >= _OLLAMA_MAX_ATTEMPTS:
                    if isinstance(exc, httpx.HTTPError):
                        raise _provider_error("ollama", exc) from exc
                    raise
                retry_delay = self._retry_after(exc.response) if isinstance(exc, httpx.HTTPStatusError) else None
                if retry_delay is None:
                    retry_delay = min(4.0, 0.5 * (2**attempt)) + random.uniform(0, 0.25)
                logger.warning("Ollama temporary failure before content (attempt %d/%d); retrying in %.2fs", attempt + 1, _OLLAMA_MAX_ATTEMPTS, retry_delay)
                yield ProviderNotice("Local Ollama temporarily failed before responding. Retrying...")
            attempt += 1
            await asyncio.sleep(retry_delay or 0)

    async def check(self, config: ProviderConfig) -> dict:
        models = await self.list_models(config)
        names = [item["name"] for item in models]
        if not config.model:
            return {
                "provider": config.name,
                "available": bool(names),
                "message": "Connected." if names else "Connected, but no Ollama models are installed.",
            }
        available = config.model in names or f"{config.model}:latest" in names
        return {
            "provider": config.name,
            "available": available,
            "message": "Connected." if available else f"Connected, but model '{config.model}' is not installed.",
        }


class GeminiAdapter:
    async def stream(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict[str, str]],
        usage: dict | None = None,
        response_format: str | None = None,
    ) -> AsyncIterator[str]:
        contents = []
        system = []
        for item in _normalize_messages(messages):
            if item["role"] == "system":
                system.append(item["content"])
            else:
                contents.append({
                    "role": "model" if item["role"] == "assistant" else "user",
                    "parts": [{"text": item["content"]}],
                })
        # Gemini 3.x uses thinkingLevel (not thinkingBudget). Keep sampling
        # parameters unset; they are unsupported by the current Flash generation API.
        body = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
        if model.startswith(("gemini-3", "gemini-4")):
            body["generationConfig"] = {
                "thinkingConfig": {"thinkingLevel": settings.gemini_thinking_level}
            }
        if response_format == "json":
            body.setdefault("generationConfig", {})["responseMimeType"] = "application/json"
        endpoint = f"{config.base_url}/models/{model}:streamGenerateContent?alt=sse"

        attempt = 0
        delivered_content = False
        while attempt < _GEMINI_MAX_ATTEMPTS:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10)) as client:
                    async with client.stream(
                        "POST",
                        endpoint,
                        headers={"x-goog-api-key": config.api_key},
                        json=body,
                    ) as response:
                        if response.is_error:
                            # Streaming responses otherwise raise before their body is
                            # consumed, losing Google's useful structured error details.
                            await response.aread()
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = json.loads(line[5:].strip())
                            metadata = data.get("usageMetadata") or {}
                            _record_usage(
                                usage,
                                metadata.get("promptTokenCount"),
                                metadata.get("candidatesTokenCount"),
                            )
                            for candidate in data.get("candidates", []):
                                for part in candidate.get("content", {}).get("parts", []):
                                    if part.get("text"):
                                        delivered_content = True
                                        yield part["text"]
                return  # stream finished cleanly — exit retry loop
            except httpx.HTTPStatusError as exc:
                diagnostic = _log_gemini_upstream_error(exc.response, config.api_key, model, attempt + 1)
                retryable = _gemini_retryable(exc)
                if retryable and not delivered_content and attempt + 1 < _GEMINI_MAX_ATTEMPTS:
                    delay = _gemini_retry_after(exc)
                    if delay is None:
                        delay = _gemini_retry_delay(attempt)
                    notice = (
                        "Gemini is rate-limited. Retrying shortly..."
                        if diagnostic["category"] == "rate_limited"
                        else "Gemini is temporarily overloaded. Retrying..."
                    )
                    yield ProviderNotice(notice)
                    logger.warning(
                        "Gemini retry scheduled attempt=%d/%d delay=%.1fs category=%s request_id=%s",
                        attempt + 1, _GEMINI_MAX_ATTEMPTS, delay,
                        diagnostic["category"], diagnostic["request_id"],
                    )
                    attempt += 1
                    await asyncio.sleep(delay)
                else:
                    raise

    async def check(self, config: ProviderConfig) -> dict:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=8)) as client:
            response = await client.get(
                f"{config.base_url}/models",
                headers={"x-goog-api-key": config.api_key},
            )
            response.raise_for_status()
            payload = response.json()
        models = {
            item.get("name", "").removeprefix("models/"): item
            for item in payload.get("models", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        selected = models.get(config.model)
        if selected is None:
            return {
                "provider": config.name,
                "available": False,
                "message": f"Gemini API key is valid, but model '{config.model}' is not available to this key.",
            }
        methods = selected.get("supportedGenerationMethods")
        if isinstance(methods, list) and "generateContent" not in methods:
            return {
                "provider": config.name,
                "available": False,
                "message": f"Gemini model '{config.model}' is available but does not support generateContent.",
            }
        return {"provider": config.name, "available": True, "message": f"Connected to Gemini ({config.model})."}


ANTHROPIC_API_VERSION = "2023-06-01"


def _anthropic_payload(model: str, messages: list[dict[str, str]], max_tokens: int) -> dict:
    """Build an Anthropic Messages request body.

    Anthropic differs from the OpenAI shape: the system prompt is a top-level field, roles
    are user/assistant only, the turns must alternate, and the conversation must open with
    a user turn. Consecutive same-role turns are merged and any leading assistant turn is
    dropped, so a truncated history cannot produce a 400.
    """
    system_parts: list[str] = []
    contents: list[dict[str, str]] = []
    for item in _normalize_messages(messages):
        if item["role"] == "system":
            system_parts.append(item["content"])
            continue
        role = "assistant" if item["role"] == "assistant" else "user"
        if contents and contents[-1]["role"] == role:
            contents[-1]["content"] += "\n\n" + item["content"]
        else:
            contents.append({"role": role, "content": item["content"]})
    while contents and contents[0]["role"] != "user":
        contents.pop(0)
    if not contents:
        contents = [{"role": "user", "content": "(no message)"}]
    payload: dict = {"model": model, "max_tokens": max_tokens, "messages": contents, "stream": True}
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    return payload


class AnthropicAdapter:
    async def stream(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict[str, str]],
        usage: dict | None = None,
    ) -> AsyncIterator[str]:
        endpoint = f"{config.base_url.rstrip('/')}/v1/messages"
        headers = {"x-api-key": config.api_key, "anthropic-version": ANTHROPIC_API_VERSION}
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10)) as client:
            async with client.stream(
                "POST",
                endpoint,
                headers=headers,
                json=_anthropic_payload(model, messages, settings.anthropic_max_tokens),
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = json.loads(line[5:].strip())
                    event_type = data.get("type")
                    if event_type == "error":
                        detail = (data.get("error") or {}).get("message", "request failed")
                        raise AIEngineError(f"Anthropic: {detail}")
                    if event_type == "message_start":
                        start = (data.get("message") or {}).get("usage") or {}
                        _record_usage(usage, start.get("input_tokens"), start.get("output_tokens"))
                    elif event_type == "message_delta":
                        _record_usage(usage, None, (data.get("usage") or {}).get("output_tokens"))
                    delta = data.get("delta") or {}
                    if event_type == "content_block_delta" and delta.get("type") == "text_delta":
                        text = delta.get("text")
                        if text:
                            yield text

    async def check(self, config: ProviderConfig) -> dict:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(
                f"{config.base_url.rstrip('/')}/v1/models",
                headers={"x-api-key": config.api_key, "anthropic-version": ANTHROPIC_API_VERSION},
            )
            response.raise_for_status()
        names = [item.get("id") for item in response.json().get("data", [])]
        available = not names or config.model in names
        return {
            "provider": config.name,
            "available": available,
            "message": "Connected." if available else (
                f"Connected, but model '{config.model}' is not available to this API key."
            ),
        }


class OpenAICompatibleAdapter:
    async def stream(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict[str, str]],
        usage: dict | None = None,
    ) -> AsyncIterator[str]:
        endpoint = f"{config.base_url.rstrip('/')}/chat/completions"
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10)) as client:
            async with client.stream(
                "POST",
                endpoint,
                headers={"Authorization": "Bearer " + config.api_key},
                json={
                    "model": model,
                    "messages": _normalize_messages(messages),
                    "stream": True,
                    # Both OpenAI and Groq report token usage on the final chunk only
                    # when this option is set.
                    "stream_options": {"include_usage": True},
                },
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    data = json.loads(payload)
                    reported = data.get("usage") or {}
                    _record_usage(
                        usage, reported.get("prompt_tokens"), reported.get("completion_tokens"),
                    )
                    for choice in data.get("choices", []):
                        text = choice.get("delta", {}).get("content")
                        if isinstance(text, str) and text:
                            yield text

    async def check(self, config: ProviderConfig) -> dict:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(
                f"{config.base_url.rstrip('/')}/models",
                headers={"Authorization": "Bearer " + config.api_key},
            )
            response.raise_for_status()
        return {"provider": config.name, "available": True, "message": "Connected."}


_ADAPTERS: dict[ProviderName, ProviderAdapter] = {
    "ollama": OllamaAdapter(),
    "gemini": GeminiAdapter(),
    "openai": OpenAICompatibleAdapter(),
    "groq": OpenAICompatibleAdapter(),
    "anthropic": AnthropicAdapter(),
}


class AIEngine:
    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        mode: RoutingMode = "local-only",
        provider: ProviderName | None = None,
        model: str | None = None,
        allow_local_fallback: bool = False,
        on_status: Callable[[str], None] | None = None,
        response_format: str | None = None,
    ) -> AIResult:
        if model and not provider:
            raise AIEngineError("Select a provider when choosing a specific model.", status_code=422)
        result = ""
        last_error: AIEngineError | None = None
        first_error: str | None = None
        for name in _provider_order(mode, provider):
            if mode == "automatic" and name == "ollama" and not allow_local_fallback:
                continue
            config = provider_config(name)
            selected_model = model.strip() if model and name == provider else config.model
            if not config.configured and not (
                name == "ollama"
                and provider == "ollama"
                and bool(selected_model)
                and _is_loopback_url(config.base_url)
            ):
                continue
            usage: dict = {}
            try:
                if mode == "automatic" and name == "ollama":
                    local_status = await _ADAPTERS[name].check(
                        ProviderConfig(config.name, selected_model, config.base_url, config.api_key)
                    )
                    if not local_status.get("available"):
                        last_error = AIEngineError(local_status.get("message") or "Local Ollama is not available.")
                        if first_error is None:
                            first_error = str(last_error)
                        continue
                stream_kwargs = {"response_format": response_format} if response_format and name in {"ollama", "gemini"} else {}
                async for part in _ADAPTERS[name].stream(config, selected_model, messages, usage, **stream_kwargs):
                    if isinstance(part, ProviderNotice):
                        logger.info("%s", part.details)
                        if on_status:
                            on_status(part.details)
                    else:
                        result += part
                if not result.strip():
                    raise AIEngineError(f"{name.title()} returned an empty response.")
                return AIResult(result.strip(), name, selected_model, first_error, usage or None)
            except AIEngineError as error:
                last_error = error
                if first_error is None:
                    first_error = str(error)
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
                last_error = _provider_error(name, error, secret=config.api_key if name == "gemini" else "")
                if first_error is None:
                    first_error = str(last_error)
            result = ""
        if last_error:
            if mode != "local-only" and first_error and str(last_error) != first_error:
                raise AIEngineError(f"All configured AI providers failed. {last_error}")
            raise last_error
        if mode == "local-only":
            raise AIEngineError(
                "Local Ollama is not configured or available. Set OLLAMA_MODEL and start Ollama."
            )
        if mode == "cloud-only":
            raise AIEngineError(
                "Gemini is not configured or available. Configure Gemini on this API host."
            )
        raise AIEngineError(
            "No AI provider is configured. Configure Ollama locally or add a cloud provider API key on the API host."
        )

    async def stream(
        self,
        messages: list[dict[str, str]],
        *,
        mode: RoutingMode = "local-only",
        provider: ProviderName | None = None,
        model: str | None = None,
        allow_local_fallback: bool = False,
    ) -> AsyncIterator[dict]:
        if model and not provider:
            yield {"type": "error", "details": "Select a provider when choosing a specific model."}
            return
        try:
            order = _provider_order(mode, provider)
        except AIEngineError as error:
            yield {"type": "error", "details": str(error)}
            return
        partial = ""
        failures: list[str] = []
        for name in order:
            if mode == "automatic" and name == "ollama" and not allow_local_fallback:
                continue
            config = provider_config(name)
            selected_model = model.strip() if model and name == provider else config.model
            if not config.configured and not (
                name == "ollama"
                and provider == "ollama"
                and bool(selected_model)
                and _is_loopback_url(config.base_url)
            ):
                continue
            partial = ""
            usage: dict = {}
            try:
                if mode == "automatic" and name == "ollama":
                    local_status = await _ADAPTERS[name].check(config)
                    if not local_status.get("available"):
                        failures.append(local_status.get("message") or "Local Ollama is not available.")
                        continue
                yield {"type": "meta", "provider": name, "model": selected_model}
                async for item in _ADAPTERS[name].stream(config, selected_model, messages, usage):
                    if isinstance(item, ProviderNotice):
                        yield {"type": "status", "provider": name, "details": item.details}
                    else:
                        partial += item
                        yield {"type": "token", "text": item}
                if partial.strip():
                    if failures:
                        yield {"type": "fallback", "details": failures[0]}
                    yield {"type": "done", "usage": usage or None}
                    return
                raise AIEngineError(f"{name.title()} returned an empty response.")
            except AIEngineError as error:
                failures.append(str(error))
                if partial:
                    yield {"type": "reset"}
                    yield {"type": "error", "details": str(error)}
                    return
                yield {"type": "provider_error", "provider": name, "details": str(error)}
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
                failure = _provider_error(name, error, secret=config.api_key if name == "gemini" else "")
                failures.append(str(failure))
                if partial:
                    yield {"type": "reset"}
                    yield {"type": "error", "details": str(failure)}
                    return
                yield {"type": "provider_error", "provider": name, "details": str(failure)}
        if not failures:
            if mode == "local-only":
                failures.append("Local Ollama is not configured or available. Set OLLAMA_MODEL and start Ollama.")
            elif mode == "cloud-only":
                failures.append("Gemini is not configured or available. Configure Gemini on this API host.")
            else:
                failures.append(
                    "No AI provider is configured. Configure Ollama locally or add a cloud provider API key on the API host."
                )
        yield {"type": "error", "details": failures[-1]}

    async def list_ollama_models(self) -> dict:
        config = provider_config("ollama")
        if not _is_loopback_url(config.base_url):
            raise AIEngineError("Ollama must use a loopback URL for local model access.", status_code=403)
        try:
            models = await OllamaAdapter().list_models(config)
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
            provider_error = _provider_error("ollama", error)
            raise AIEngineError(
                f"Ollama at {config.base_url} is unavailable: {provider_error}",
                status_code=provider_error.status_code,
            ) from error
        names = [item["name"] for item in models]
        configured_model_available = (
            not config.model
            or config.model in names
            or f"{config.model}:latest" in names
        )
        if names and not configured_model_available:
            message = f"Ollama is running, but configured chat model '{config.model}' is not installed."
        elif not names:
            message = "Ollama is running, but no models are installed. Pull llama3.2:3b for chat and nomic-embed-text for document embeddings."
        else:
            message = "Connected."
        return {
            "provider": "ollama",
            "available": bool(models) and configured_model_available,
            "configured_model": config.model,
            "models": models,
            "message": message,
        }

    async def check_provider(self, name: ProviderName, model: str | None = None) -> dict:
        config = provider_config(name)
        if model and name == "ollama":
            config = ProviderConfig(config.name, model.strip(), config.base_url, config.api_key)
        if not config.configured:
            if name == "gemini":
                message = "Gemini is not configured. Set GEMINI_API_KEY and verify GEMINI_MODEL on the Nova API host."
            elif name == "ollama":
                message = "Ollama is not configured. Set OLLAMA_MODEL and use a loopback OLLAMA_BASE_URL."
            else:
                message = "Provider is not configured."
            return {"provider": name, "available": False, "message": message}
        try:
            return await _ADAPTERS[name].check(config)
        except AIEngineError as error:
            return {"provider": name, "available": False, "message": str(error)}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            return {"provider": name, "available": False, "message": str(_provider_error(
                name, error, secret=config.api_key if name == "gemini" else "",
            ))}


engine = AIEngine()
