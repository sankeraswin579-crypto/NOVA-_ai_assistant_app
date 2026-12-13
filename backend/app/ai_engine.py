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
    # Native Ollama function calls are kept separate from assistant text.
    tool_calls: list[dict] | None = None
    assistant_message: dict | None = None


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


def _normalize_messages(messages: list[dict]) -> list[dict]:
    """Keep the Ollama chat fields required for native tool-call round trips.

    Other providers still receive their own adapter-specific message formats; this
    normalizer is used only by Ollama. In particular, do not drop assistant
    ``tool_calls`` or ``tool`` role messages between function-call turns.
    """
    normalized: list[dict] = []
    for item in messages:
        if not isinstance(item, dict) or item.get("role") not in {"system", "user", "assistant", "tool"}:
            continue
        content = item.get("content", "")
        if not isinstance(content, str):
            continue
        message = {"role": item["role"], "content": content}
        if item["role"] == "assistant" and isinstance(item.get("tool_calls"), list):
            message["tool_calls"] = item["tool_calls"]
        if item["role"] == "tool":
            tool_name = item.get("tool_name") or item.get("name")
            if isinstance(tool_name, str) and tool_name.strip():
                message["tool_name"] = tool_name.strip()
        normalized.append(message)
    return normalized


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


_EMBEDDING_MODEL_MARKERS = (
    "embed",
    "nomic-embed",
    "mxbai-embed",
    "bge-",
    "snowflake-arctic-embed",
    "all-minilm",
)
_CODING_MODEL_MARKERS = (
    "coder",
    "codellama",
    "codestral",
    "deepseek-coder",
    "devstral",
    "qwen2.5-coder",
    "qwen3-coder",
    "starcoder",
    "codegemma",
    "opencoder",
    "granite-code",
)
RECOMMENDED_CODING_MODELS = [
    {"name": "qwen2.5-coder:7b", "label": "Qwen 2.5 Coder 7B", "note": "Strong local tool calling & code patching (~4.7 GB)"},
    {"name": "qwen2.5-coder:3b", "label": "Qwen 2.5 Coder 3B", "note": "Fast lightweight coding model (~1.9 GB)"},
    {"name": "qwen2.5-coder:14b", "label": "Qwen 2.5 Coder 14B", "note": "High-accuracy multi-file reasoning (~9.0 GB)"},
    {"name": "llama3.2:3b", "label": "Llama 3.2 3B", "note": "Compact general chat & light coding (~2.0 GB)"},
    {"name": "nomic-embed-text", "label": "Nomic Embed Text", "note": "Local embeddings for Knowledge files (~274 MB)"},
]


def _is_embedding_model(name: str) -> bool:
    lower = name.lower()
    return any(marker in lower for marker in _EMBEDDING_MODEL_MARKERS)


def _is_coding_model(name: str) -> bool:
    lower = name.lower()
    return any(marker in lower for marker in _CODING_MODEL_MARKERS)


def _pick_best_chat_model(models: list[dict]) -> str:
    chat_models = [item for item in models if not item.get("is_embedding")]
    if not chat_models:
        return ""
    coding = [item for item in chat_models if item.get("coding_capable")]
    if coding:
        return coding[0]["name"]
    return chat_models[0]["name"]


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

    async def list_running_models(self, config: ProviderConfig) -> list[dict]:
        try:
            async with httpx.AsyncClient(timeout=4) as client:
                response = await client.get(f"{config.base_url.rstrip('/')}/api/ps")
                if response.status_code == 404:
                    return []
                response.raise_for_status()
            models = response.json().get("models", [])
            return [
                {
                    "name": item["name"],
                    "size": item.get("size"),
                    "size_vram": item.get("size_vram"),
                    "expires_at": item.get("expires_at"),
                }
                for item in models
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            ]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return []

    async def list_models(self, config: ProviderConfig) -> list[dict]:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(f"{config.base_url.rstrip('/')}/api/tags")
            response.raise_for_status()
        models = response.json().get("models", [])
        running_list = await self.list_running_models(config)
        running_by_name = {item["name"]: item for item in running_list}
        enriched = []
        for item in models:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            name = item["name"]
            details = item.get("details") if isinstance(item.get("details"), dict) else {}
            running_info = running_by_name.get(name)
            enriched.append({
                "name": name,
                "size": item.get("size"),
                "modified_at": item.get("modified_at"),
                "family": details.get("family"),
                "parameter_size": details.get("parameter_size"),
                "quantization_level": details.get("quantization_level"),
                "running": running_info is not None,
                "size_vram": running_info.get("size_vram") if running_info else None,
                "is_embedding": _is_embedding_model(name),
                "coding_capable": _is_coding_model(name),
            })
        return enriched

    async def pull_model(self, config: ProviderConfig, model: str) -> AsyncIterator[dict]:
        timeout = httpx.Timeout(600, connect=10, read=120)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST",
                f"{config.base_url.rstrip('/')}/api/pull",
                json={"model": model, "stream": True},
            ) as response:
                if response.is_error:
                    await response.aread()
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    data = json.loads(line)
                    if data.get("error"):
                        raise AIEngineError(f"Ollama pull failed: {_safe_provider_message(data['error'])}")
                    total = data.get("total")
                    completed = data.get("completed")
                    percent = (
                        round((completed / total) * 100, 1)
                        if isinstance(total, (int, float)) and total > 0 and isinstance(completed, (int, float))
                        else None
                    )
                    yield {
                        "type": "progress",
                        "status": data.get("status", "pulling"),
                        "completed": completed,
                        "total": total,
                        "percent": percent,
                    }

    async def generate_with_tools(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict],
        tools: list[dict],
        usage: dict | None = None,
        temperature: float | None = None,
    ) -> tuple[str, list[dict], dict]:
        """Request one non-streaming Ollama response with native function tools.

        A non-streaming response avoids exposing partial tool-call argument JSON to
        the execution loop. Streaming remains unchanged for normal chat responses.
        """
        if not tools:
            raise AIEngineError("Ollama native tool calling requires at least one tool definition.")

        timeout = httpx.Timeout(300, connect=10, read=300)
        options: dict[str, int | float] = {
            "num_ctx": settings.ollama_num_ctx,
            "num_predict": settings.ollama_num_predict,
            "temperature": temperature if temperature is not None else settings.ollama_coding_temperature,
        }
        request_body: dict = {
            "model": model,
            "messages": _normalize_messages(messages),
            "tools": tools,
            "stream": False,
            "options": options,
        }
        if settings.ollama_keep_alive:
            request_body["keep_alive"] = settings.ollama_keep_alive

        attempt = 0
        while True:
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        f"{config.base_url.rstrip('/')}/api/chat",
                        json=request_body,
                    )
                    response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or data.get("error"):
                    error = data.get("error") if isinstance(data, dict) else "invalid response"
                    raise AIEngineError(f"Ollama reported an error: {_safe_provider_message(error)}")
                message = data.get("message")
                if not isinstance(message, dict):
                    raise AIEngineError("Ollama returned a response without an assistant message.")
                content = message.get("content", "")
                if not isinstance(content, str):
                    content = ""
                raw_tool_calls = message.get("tool_calls", [])
                if raw_tool_calls is None:
                    raw_tool_calls = []
                if not isinstance(raw_tool_calls, list):
                    raise AIEngineError("Ollama returned malformed native tool calls.")
                tool_calls = [call for call in raw_tool_calls if isinstance(call, dict)]
                if len(tool_calls) != len(raw_tool_calls):
                    raise AIEngineError("Ollama returned a malformed native tool call entry.")
                _record_usage(usage, data.get("prompt_eval_count"), data.get("eval_count"))
                assistant_message = {"role": "assistant", "content": content}
                if tool_calls:
                    assistant_message["tool_calls"] = tool_calls
                if data.get("done_reason") in {"length", "max_tokens"}:
                    raise AIEngineError(
                        "Ollama stopped at its output token limit. Reduce the task scope or increase OLLAMA_NUM_PREDICT."
                    )
                if not content.strip() and not tool_calls:
                    raise AIEngineError("Ollama returned an empty response without a tool call.")
                return content, tool_calls, assistant_message
            except (httpx.HTTPError, AIEngineError) as exc:
                retryable = self._retryable(exc)
                if not retryable or attempt + 1 >= _OLLAMA_MAX_ATTEMPTS:
                    if isinstance(exc, httpx.HTTPError):
                        raise _provider_error("ollama", exc) from exc
                    raise
                delay = self._retry_after(exc.response) if isinstance(exc, httpx.HTTPStatusError) else None
                if delay is None:
                    delay = min(4.0, 0.5 * (2**attempt)) + random.uniform(0, 0.25)
                logger.warning(
                    "Ollama native tool request failed before a response (attempt %d/%d); retrying in %.2fs",
                    attempt + 1, _OLLAMA_MAX_ATTEMPTS, delay,
                )
                attempt += 1
                await asyncio.sleep(delay)

    async def stream(
        self,
        config: ProviderConfig,
        model: str,
        messages: list[dict[str, str]],
        usage: dict | None = None,
        response_format: str | None = None,
        temperature: float | None = None,
    ) -> AsyncIterator[str | ProviderNotice]:
        delivered_content = False
        attempt = 0
        timeout = httpx.Timeout(300, connect=10, read=300)
        while True:
            retry_delay: float | None = None
            buffered_json: list[str] = []
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    options: dict[str, int | float] = {
                        "num_ctx": settings.ollama_num_ctx,
                        "num_predict": settings.ollama_num_predict,
                    }
                    effective_temp = (
                        temperature
                        if temperature is not None
                        else (settings.ollama_coding_temperature if response_format == "json" else None)
                    )
                    if effective_temp is not None:
                        options["temperature"] = effective_temp
                    request_body: dict = {
                        "model": model,
                        "messages": _normalize_messages(messages),
                        "stream": True,
                        "options": options,
                    }
                    if settings.ollama_keep_alive:
                        request_body["keep_alive"] = settings.ollama_keep_alive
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
    async def _resolve_ollama_model(self, config: ProviderConfig, requested_model: str | None) -> str:
        if requested_model and requested_model.strip():
            return requested_model.strip()
        if config.model:
            return config.model
        if not _is_loopback_url(config.base_url):
            return ""
        adapter = _ADAPTERS.get("ollama")
        if not isinstance(adapter, OllamaAdapter):
            return ""
        try:
            models = await adapter.list_models(config)
            return _pick_best_chat_model(models)
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            return ""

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
        temperature: float | None = None,
        tools: list[dict] | None = None,
    ) -> AIResult:
        if model and not provider:
            raise AIEngineError("Select a provider when choosing a specific model.", status_code=422)
        result = ""
        last_error: AIEngineError | None = None
        first_error: str | None = None
        for name in _provider_order(mode, provider):
            # A native tool-call transcript is specific to Ollama's function-call
            # protocol. Do not send it to a text-only cloud adapter as a fallback.
            if tools and name != "ollama":
                continue
            if mode == "automatic" and name == "ollama" and not allow_local_fallback:
                continue
            config = provider_config(name)
            selected_model = model.strip() if model and name == provider else config.model
            if (
                name == "ollama"
                and not selected_model
                and (mode == "local-only" or provider == "ollama" or (mode == "automatic" and allow_local_fallback))
            ):
                selected_model = await self._resolve_ollama_model(config, model if name == provider else None)
            if not config.configured and not (
                name == "ollama"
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
                if name == "ollama" and tools:
                    adapter = _ADAPTERS[name]
                    if not isinstance(adapter, OllamaAdapter):
                        raise AIEngineError("The configured Ollama adapter does not support native tool calling.")
                    native_text, native_tool_calls, assistant_message = await adapter.generate_with_tools(
                        config, selected_model, messages, tools, usage, temperature=temperature,
                    )
                    return AIResult(
                        native_text.strip(), name, selected_model, first_error, usage or None,
                        native_tool_calls or None, assistant_message,
                    )

                stream_kwargs: dict = {}
                if response_format and name in {"ollama", "gemini"}:
                    stream_kwargs["response_format"] = response_format
                if temperature is not None and isinstance(_ADAPTERS[name], OllamaAdapter):
                    stream_kwargs["temperature"] = temperature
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
        if tools and not last_error:
            raise AIEngineError(
                "Native coding-agent tool calling requires a configured local Ollama model. "
                "Select Ollama or switch the coding agent to JSON-action mode with a cloud provider."
            )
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
            if (
                name == "ollama"
                and not selected_model
                and (mode == "local-only" or provider == "ollama" or (mode == "automatic" and allow_local_fallback))
            ):
                selected_model = await self._resolve_ollama_model(config, model if name == provider else None)
            if not config.configured and not (
                name == "ollama"
                and bool(selected_model)
                and _is_loopback_url(config.base_url)
            ):
                continue
            partial = ""
            usage: dict = {}
            try:
                if mode == "automatic" and name == "ollama":
                    local_status = await _ADAPTERS[name].check(
                        ProviderConfig(config.name, selected_model, config.base_url, config.api_key)
                    )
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

    def get_ollama_config(self) -> dict:
        return {
            "base_url": settings.ollama_base_url,
            "model": settings.ollama_model,
            "embedding_model": settings.ollama_embedding_model,
            "num_ctx": settings.ollama_num_ctx,
            "num_predict": settings.ollama_num_predict,
            "keep_alive": settings.ollama_keep_alive,
            "coding_temperature": settings.ollama_coding_temperature,
        }

    def update_ollama_config(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        embedding_model: str | None = None,
        num_ctx: int | None = None,
        num_predict: int | None = None,
        keep_alive: str | None = None,
        coding_temperature: float | None = None,
    ) -> dict:
        if base_url is not None:
            cleaned_url = base_url.strip().rstrip("/")
            if not _is_loopback_url(cleaned_url):
                raise AIEngineError("Ollama must use a loopback URL (127.0.0.1, localhost, or ::1).", status_code=403)
            settings.ollama_base_url = cleaned_url
        if model is not None:
            settings.ollama_model = model.strip()
        if embedding_model is not None:
            settings.ollama_embedding_model = embedding_model.strip() or "nomic-embed-text"
        if num_ctx is not None:
            settings.ollama_num_ctx = max(2048, min(131072, int(num_ctx)))
        if num_predict is not None:
            settings.ollama_num_predict = max(256, min(32768, int(num_predict)))
        if keep_alive is not None:
            settings.ollama_keep_alive = keep_alive.strip() or "10m"
        if coding_temperature is not None:
            settings.ollama_coding_temperature = max(0.0, min(1.0, float(coding_temperature)))
        return self.get_ollama_config()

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
        running_models = [item for item in models if item.get("running")]
        embedding_ready = any(
            settings.ollama_embedding_model == n
            or f"{settings.ollama_embedding_model}:latest" == n
            or item.get("is_embedding")
            for item, n in zip(models, names)
        )
        configured_model_available = (
            not config.model
            or config.model in names
            or f"{config.model}:latest" in names
        )
        suggested_model = _pick_best_chat_model(models)
        if names and not configured_model_available:
            message = f"Ollama is running, but configured chat model '{config.model}' is not installed."
        elif not names:
            message = "Ollama is running, but no models are installed. Pull qwen2.5-coder:7b or llama3.2:3b for coding, and nomic-embed-text for embeddings."
        else:
            message = "Connected."
        return {
            "provider": "ollama",
            "available": bool(models) and configured_model_available,
            "base_url": config.base_url,
            "configured_model": config.model or suggested_model,
            "embedding_model": settings.ollama_embedding_model,
            "embedding_ready": embedding_ready,
            "models": models,
            "running_models": running_models,
            "recommended_models": RECOMMENDED_CODING_MODELS,
            "config": self.get_ollama_config(),
            "message": message,
        }

    async def pull_ollama_model(self, model: str) -> AsyncIterator[dict]:
        config = provider_config("ollama")
        if not _is_loopback_url(config.base_url):
            raise AIEngineError("Ollama must use a loopback URL for local model access.", status_code=403)
        clean_model = model.strip()
        if not clean_model or len(clean_model) > 160 or any(ch.isspace() for ch in clean_model):
            raise AIEngineError("Enter a valid Ollama model tag (for example qwen2.5-coder:7b).", status_code=422)
        try:
            async for event in OllamaAdapter().pull_model(config, clean_model):
                yield event
            yield {"type": "done", "model": clean_model}
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
            raise _provider_error("ollama", error) from error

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
