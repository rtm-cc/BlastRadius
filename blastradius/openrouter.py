"""The two OpenRouter calls: curation, and the web search behind web_search
sources. Both report OpenRouter's own cost figure, which the run report adds
up - unlike an estimate, it includes the search fee.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import requests

from . import llm
from .llm import LLMError as OpenRouterError
from .llm import Reply as Reply

URL = "https://openrouter.ai/api/v1/chat/completions"
KEY_URL = "https://openrouter.ai/api/v1/key"
# OpenRouter's app attribution; shows up on its activity page.
HEADERS: dict[str, str] = {}
FALLBACKS: dict[str, str] = {}

AUTH_OR_BILLING_STATUSES = frozenset({401, 402, 403})
_LOG = logging.getLogger(__name__)


def attribute(app_name: str, app_url: str) -> None:
    """Name the app on OpenRouter's activity page (site.title and
    site.repo_url), so two boards on one key can be told apart."""
    HEADERS.clear()
    if app_name:
        HEADERS["X-Title"] = app_name
    if app_url:
        HEADERS["HTTP-Referer"] = app_url


def configure_fallbacks(*, curate: str = "", search: str = "") -> None:
    """Register fallback model ids used if the primary model is unavailable."""
    FALLBACKS.clear()
    if curate:
        FALLBACKS["curate"] = curate
    if search:
        FALLBACKS["search"] = search


@dataclass(frozen=True)
class KeyStatus:
    limit_usd: float | None = None
    spend_usd: float | None = None
    remaining_usd: float | None = None
    resets_at: str | None = None
    limit_reset: str | None = None

    @property
    def exhausted(self) -> bool:
        return self.remaining_usd is not None and self.remaining_usd <= 0

    def describe(self) -> str:
        parts: list[str] = []
        if self.spend_usd is not None and self.limit_usd is not None:
            parts.append(f"${self.spend_usd:.2f} of ${self.limit_usd:.2f} used")
        elif self.remaining_usd is not None:
            parts.append(f"${self.remaining_usd:.2f} remaining")
        if self.limit_reset:
            parts.append(f"limit_reset={self.limit_reset}")
        if self.resets_at:
            parts.append(f"resets {self.resets_at}")
        return ", ".join(parts) or "no budget limit"


def api_key() -> str:
    return os.environ.get("OPENROUTER_API_KEY", "").strip()


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def check_key(timeout: float = 5.0) -> KeyStatus | None:
    """Best-effort pre-flight check of the OpenRouter API key and budget.

    Raises non-retryable OpenRouterError on definitive auth/permission errors
    (401/403). Returns None on transient network or server errors so a hiccup on
    the key-info endpoint never blocks a run.
    """
    key = api_key()
    if not key:
        return None
    try:
        response = requests.get(
            KEY_URL,
            headers={"Authorization": f"Bearer {key}", **HEADERS},
            timeout=(min(llm.CONNECT_TIMEOUT, timeout), timeout),
        )
    except requests.RequestException:
        return None
    if response.status_code in (401, 403):
        raise OpenRouterError(
            f"HTTP {response.status_code} from OpenRouter key check: {response.text[:500]}",
            retryable=False,
            status_code=response.status_code,
        )
    if not response.ok:
        return None
    try:
        data = response.json().get("data")
    except (ValueError, AttributeError):
        return None
    if not isinstance(data, dict):
        return None

    raw_budget = data.get("effective_budget")
    budget: dict = raw_budget if isinstance(raw_budget, dict) else {}
    limit_usd = _as_float(budget.get("limit_usd"))
    if limit_usd is None:
        limit_usd = _as_float(data.get("limit"))
    remaining_usd = _as_float(budget.get("remaining_usd"))
    if remaining_usd is None:
        remaining_usd = _as_float(data.get("limit_remaining"))
    spend_usd = _as_float(budget.get("spend_usd"))
    if spend_usd is None:
        spend_usd = _as_float(data.get("usage_monthly"))
    resets_at = str(budget.get("resets_at") or "") or None
    limit_reset = str(budget.get("reset_interval") or data.get("limit_reset") or "") or None
    return KeyStatus(
        limit_usd=limit_usd,
        spend_usd=spend_usd,
        remaining_usd=remaining_usd,
        resets_at=resets_at,
        limit_reset=limit_reset,
    )


def _post(body: dict, timeout: float, max_retries: int = 2) -> dict:
    key = api_key()
    if not key:
        raise OpenRouterError("OPENROUTER_API_KEY is not set", retryable=False)
    return llm.post(URL, {"Authorization": f"Bearer {key}", **HEADERS}, "OpenRouter", body, timeout, max_retries)


def _post_with_fallback(body: dict, timeout: float, fallback_model: str) -> dict:
    try:
        return _post(body, timeout)
    except OpenRouterError as exc:
        if not fallback_model or fallback_model == body.get("model") or exc.status_code in AUTH_OR_BILLING_STATUSES:
            raise
        _LOG.warning("Primary model %s failed (%s); falling back to %s", body.get("model"), exc, fallback_model)
        return _post({**body, "model": fallback_model}, timeout)


def chat_json(model: str, system: str, user: str, timeout: float) -> Reply:
    """One call asking for a JSON object.

    `response_format: json_object` rather than a strict schema, because the
    model is any OpenRouter id and plenty do not support strict structured
    output. The caller validates and retries instead - and plenty of models
    ignore json_object too, which is what curate.extract_json is for.
    """
    data = _post_with_fallback(llm.json_request(model, system, user), timeout, FALLBACKS.get("curate", ""))
    return llm.json_reply(data)


def web_search(model: str, query: str, engine: str, max_results: int, timeout: float) -> Reply:
    """One search through OpenRouter's `web` plugin.

    The plugin rather than the agentic web_search tool on purpose: the plugin
    searches exactly once per request, so one web_search source is one paid
    search per run, every run. The model's answer is thrown away; the
    citations are the result.
    """
    plugin: dict = {"id": "web", "max_results": max_results}
    if engine:
        plugin["engine"] = engine
    data = _post_with_fallback(
        {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": f"Search the web for: {query}\n\n"
                    "Just perform the search - a one-sentence acknowledgement is enough, no report needed.",
                }
            ],
            "plugins": [plugin],
        },
        timeout,
        FALLBACKS.get("search", ""),
    )
    citations = [
        a["url_citation"]
        for a in llm.message(data).get("annotations") or []
        if a.get("type") == "url_citation" and (a.get("url_citation") or {}).get("url")
    ]
    return Reply(content="", cost_usd=llm.cost(data), citations=citations)
