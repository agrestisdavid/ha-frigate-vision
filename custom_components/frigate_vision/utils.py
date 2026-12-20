"""Dependency-light helpers for Frigate Vision."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_EVENT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_THINK_OPEN = re.compile(r"<\s*think\s*>", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</\s*think\s*>", re.IGNORECASE)


def normalize_chat_completions_url(endpoint: str) -> str:
    """Return a full OpenAI-compatible chat-completions URL."""
    value = endpoint.strip().rstrip("/")
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("Endpoint must be an absolute HTTP(S) URL")

    path = parts.path.rstrip("/")
    if path.endswith("/chat/completions"):
        final_path = path
    elif path.endswith("/v1"):
        final_path = f"{path}/chat/completions"
    else:
        final_path = f"{path}/v1/chat/completions"

    return urlunsplit((parts.scheme, parts.netloc, final_path, parts.query, ""))


def validate_event_id(event_id: str) -> str:
    """Validate one opaque Frigate event ID before URL construction."""
    value = event_id.strip()
    if not _EVENT_ID_PATTERN.fullmatch(value):
        raise ValueError("Invalid Frigate event ID")
    return value


def validate_go2rtc_url(url: str) -> str:
    """Validate a non-secret HTTP(S) URL that is safe to expose to the Card."""
    value = url.strip().rstrip("/")
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Invalid non-secret go2rtc URL")
    return value


def extract_response_text(payload: Any) -> str:
    """Extract text from an OpenAI-compatible response."""
    if not isinstance(payload, Mapping):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return ""
    message = choice.get("message")
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return _strip_leading_think_blocks(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(item["text"].strip())
        return _strip_leading_think_blocks("\n".join(part for part in parts if part))
    return ""


def _strip_leading_think_blocks(text: str) -> str:
    """Remove leading ``<think>...</think>`` blocks from answer text.

    Some servers return thinking inline at the start of ``content``
    instead of in a separate ``reasoning_content`` field. Thinking is
    never a description, so leading blocks are dropped. An unclosed
    opening tag swallows the remainder, which then counts as empty.
    Blocks after the answer are left untouched. When a chat template
    already seeded ``<think>`` into the prompt, the server may emit
    only a closing ``</think>``: everything up to and including the
    first closing tag (before any opening tag) is then thinking.
    """
    result = text.strip()
    while True:
        opening = _THINK_OPEN.match(result)
        if opening is not None:
            closing = _THINK_CLOSE.search(result, opening.end())
            if closing is None:
                return ""
            result = result[closing.end() :].lstrip()
            continue
        stray_close = _THINK_CLOSE.search(result)
        opening_anywhere = _THINK_OPEN.search(result)
        if stray_close is not None and (
            opening_anywhere is None or stray_close.start() < opening_anywhere.start()
        ):
            result = result[stray_close.end() :].lstrip()
            continue
        return result


def extract_finish_reason(payload: Any) -> str | None:
    """Return the first choice's ``finish_reason`` when it is a string."""
    if not isinstance(payload, Mapping):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return None
    finish_reason = choice.get("finish_reason")
    return finish_reason if isinstance(finish_reason, str) else None


def extract_usage(payload: Any) -> dict[str, int] | None:
    """Return integer prompt/completion token counts, when present."""
    if not isinstance(payload, Mapping):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        return None
    counts: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            counts[key] = value
    return counts or None


def event_description(event: Mapping[str, Any]) -> str:
    """Return Frigate's canonical event description."""
    data = event.get("data")
    if isinstance(data, Mapping) and isinstance(data.get("description"), str):
        return data["description"].strip()
    return ""


def sanitize_go2rtc_modes(value: str | None) -> str:
    """Normalize a go2rtc fallback list without inventing modes."""
    from .const import DEFAULT_GO2RTC_MODES, VALID_GO2RTC_MODES

    if not value:
        return DEFAULT_GO2RTC_MODES
    modes = [
        token.strip().lower()
        for token in value.split(",")
        if token.strip().lower() in VALID_GO2RTC_MODES
    ]
    return ",".join(dict.fromkeys(modes)) or DEFAULT_GO2RTC_MODES
