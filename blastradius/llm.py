"""Shared chat completion transport and response handling."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import requests

CONNECT_TIMEOUT = 10.0
NON_RETRYABLE_STATUSES = frozenset({400, 401, 402, 403, 404})


class LLMError(Exception):
    def __init__(self, message: str, *, retryable: bool = True, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


@dataclass
class Reply:
    content: str
    cost_usd: float = 0.0
    citations: list[dict] = field(default_factory=list)


Chat = Callable[[str, str, str, float], Reply]


def _error_code(error: dict) -> int | None:
    code = error.get("code")
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return None


def post(
    url: str,
    headers: dict[str, str],
    provider: str,
    body: dict,
    timeout: float,
    max_retries: int = 2,
) -> dict:
    last_error: LLMError | None = None
    for attempt in range(max_retries + 1):
        try:
            response = requests.post(
                url,
                headers=headers,
                json=body,
                timeout=(CONNECT_TIMEOUT, timeout),
            )
        except requests.RequestException as exc:
            last_error = LLMError(f"{type(exc).__name__}: {exc}", retryable=True)
        else:
            if not response.ok:
                retryable = response.status_code not in NON_RETRYABLE_STATUSES
                err = LLMError(
                    f"HTTP {response.status_code} from {provider}: {response.text[:500]}",
                    retryable=retryable,
                    status_code=response.status_code,
                )
                if not retryable:
                    raise err
                last_error = err
            else:
                try:
                    data = response.json()
                except ValueError as exc:
                    # Do not echo the body: it can be a large, truncated model answer.
                    raise LLMError(
                        f"{provider} returned invalid JSON ({len(response.content)} bytes)",
                        retryable=True,
                    ) from exc
                if not isinstance(data, dict):
                    raise LLMError(f"{provider} returned an unexpected JSON response")
                if isinstance(data.get("error"), dict):
                    code = _error_code(data["error"])
                    retryable = code not in NON_RETRYABLE_STATUSES if code is not None else True
                    err = LLMError(
                        f"{provider} error: {json.dumps(data['error'])[:500]}",
                        retryable=retryable,
                        status_code=code,
                    )
                    if not retryable:
                        raise err
                    last_error = err
                else:
                    return data
        if attempt < max_retries:
            time.sleep(1.5 * (attempt + 1))
    assert last_error is not None
    raise last_error


def cost(data: dict) -> float:
    try:
        return float((data.get("usage") or {}).get("cost") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def message(data: dict) -> dict:
    choices = data.get("choices") or [{}]
    return choices[0].get("message") or {}


def json_request(model: str, system: str, user: str) -> dict:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
    }


def json_reply(data: dict) -> Reply:
    # An empty answer can still incur a charge. The caller validates the content.
    return Reply(content=message(data).get("content") or "", cost_usd=cost(data))
