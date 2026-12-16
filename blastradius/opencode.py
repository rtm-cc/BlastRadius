"""OpenCode Go curation through its Chat Completions endpoint."""

from __future__ import annotations

import os
from uuid import uuid4

from . import __version__, llm

URL = "https://opencode.ai/inference/go/openai/v1/chat/completions"


def api_key() -> str:
    return os.environ.get("OPENCODE_API_KEY", "").strip()


def new_chat(key: str) -> llm.Chat:
    """Keep the same Go session for one topic or review, including repairs."""
    headers = {
        "Authorization": f"Bearer {key}",
        "User-Agent": f"BlastRadius/{__version__}",
        "x-opencode-session": f"ses_{uuid4().hex}",
    }

    def chat(model: str, system: str, user: str, timeout: float) -> llm.Reply:
        body = llm.json_request(model, system, user)
        return llm.json_reply(llm.post(URL, headers, "OpenCode Go", body, timeout))

    return chat
