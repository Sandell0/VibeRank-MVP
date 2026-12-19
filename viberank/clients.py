from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_MAX_TOKENS = 60_000

# Every completed call is appended to a JSON-lines log: one line with the
# tokens and the provider's charge, so each benchmark question's cost can be
# recovered whatever its runner keeps. Set VIBERANK_USAGE_LOG to a directory
# to move the log, or to "off" to disable it.
USAGE_LOG_ENV = "VIBERANK_USAGE_LOG"
_USAGE_LOG_LOCK = threading.Lock()


class ProviderError(RuntimeError):
    pass


@dataclass(frozen=True)
class ChatResult:
    content: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    finish_reason: str | None = None
    refusal: str | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None
    generation_id: str | None = None

    def usage_dict(self) -> dict[str, int | None]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass(frozen=True)
class ChatClient:
    endpoint: str
    api_key: str
    model: str
    provider_name: str

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.2,
        json_mode: bool = False,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> str:
        return self.complete_with_usage(
            messages,
            temperature=temperature,
            json_mode=json_mode,
            max_tokens=max_tokens,
        ).content

    def complete_with_usage(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.2,
        json_mode: bool = False,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        extra: dict[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> ChatResult:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if extra:
            payload.update(extra)
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "VibeRank/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise ProviderError(f"{self.provider_name} returned HTTP {exc.code}: {detail}") from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            http.client.HTTPException,
            ConnectionError,
        ) as exc:
            raise ProviderError(f"Could not reach {self.provider_name}: {exc}") from exc
        try:
            content = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"Unexpected {self.provider_name} response: {result}") from exc
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        usage = result.get("usage") or {}
        choice = result["choices"][0] if isinstance(result.get("choices"), list) else {}
        message = choice.get("message") if isinstance(choice, dict) else None
        refusal = message.get("refusal") if isinstance(message, dict) else None
        details = usage.get("completion_tokens_details")
        chat_result = ChatResult(
            content=str(content),
            prompt_tokens=_optional_int(usage.get("prompt_tokens")),
            completion_tokens=_optional_int(usage.get("completion_tokens")),
            total_tokens=_optional_int(usage.get("total_tokens")),
            finish_reason=choice.get("finish_reason") if isinstance(choice, dict) else None,
            refusal=str(refusal) if refusal else None,
            reasoning_tokens=_optional_int(
                details.get("reasoning_tokens") if isinstance(details, dict) else None
            ),
            cost_usd=_optional_float(usage.get("cost")),
            generation_id=str(result["id"]) if result.get("id") else None,
        )
        _log_usage(self, messages, max_tokens, result, usage, chat_result)
        return chat_result


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def usage_log_path(now: float | None = None) -> Path | None:
    """This month's call log, or None when logging is switched off."""
    configured = os.environ.get(USAGE_LOG_ENV, "").strip()
    if configured.lower() == "off":
        return None
    folder = (
        Path(configured)
        if configured
        else Path(__file__).resolve().parents[1] / "work" / "usage-log"
    )
    return folder / f"calls-{time.strftime('%Y-%m', time.gmtime(now))}.jsonl"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _log_usage(
    client: ChatClient,
    messages: list[dict[str, str]],
    max_tokens: int,
    raw: dict[str, Any],
    usage: dict[str, Any],
    result: ChatResult,
) -> None:
    """Append one line per completed call. A log failure never fails the call."""
    path = usage_log_path()
    if path is None:
        return
    prompts = [m.get("content") for m in messages if m.get("role") == "user"]
    cost_details = usage.get("cost_details")
    line = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "caller": Path(sys.argv[0]).stem if sys.argv and sys.argv[0] else None,
        "provider": client.provider_name,
        "model": client.model,
        "served_model": raw.get("model"),
        "generation_id": result.generation_id,
        # The question is identified by its prompt, never stored here.
        "prompt_sha256": _sha256(str(prompts[-1])) if prompts else None,
        "request_sha256": _sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False)),
        "max_tokens": max_tokens,
        "finish_reason": result.finish_reason,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "reasoning_tokens": result.reasoning_tokens,
        "cost_usd": result.cost_usd,
        "upstream_cost_usd": _optional_float(
            cost_details.get("upstream_inference_cost") if isinstance(cost_details, dict) else None
        ),
    }
    try:
        with _USAGE_LOG_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"usage log not written ({path}): {exc}", file=sys.stderr)


def mistral_client(model: str | None = None) -> ChatClient:
    key = os.environ.get("MISTRAL_API_KEY")
    if not key:
        raise ProviderError("MISTRAL_API_KEY is not set")
    return ChatClient(
        endpoint="https://api.mistral.ai/v1/chat/completions",
        api_key=key,
        model=model or os.environ.get("MISTRAL_GRADER_MODEL", "mistral-medium-3.5"),
        provider_name="Mistral",
    )


def openrouter_client(model: str) -> ChatClient:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise ProviderError("OPENROUTER_API_KEY is not set")
    return ChatClient(
        endpoint="https://openrouter.ai/api/v1/chat/completions",
        api_key=key,
        model=model,
        provider_name="OpenRouter",
    )
