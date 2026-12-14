"""Streaming against the ChatGPT-subscription Codex backend
(chatgpt.com/backend-api/codex/responses). This is the endpoint the Codex
CLI uses when you're signed in with ChatGPT. It speaks the OpenAI
*Responses* API rather than /chat/completions, so it gets its own request
builder and SSE parser. The events it yields have the same shape as
base.stream_chat, which is what lets stream_chat_with_retry and the chat
panel treat it like any other provider.

Unofficial; see codex_auth.py. Check it from a terminal with:
    python -m app.llm.codex
"""
from __future__ import annotations

import json
import uuid
from typing import Iterator, Optional

import httpx

from app.llm import codex_auth
from app.llm.base import (
    RETRYABLE_STATUS,
    SYSTEM_PROMPT,
    TRUNCATION_NOTICE,
    Provider,
    _user_content,
)

ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"

# Error types where an identical retry is pointless even though the
# status (429) is normally in RETRYABLE_STATUS: the plan's Codex quota
# is used up until a reset that's typically hours away.
_NON_RETRYABLE_TYPES = {"usage_limit_reached", "usage_not_included"}


def _to_parts(content, role: str) -> list[dict]:
    """Chat-completions content (a str, or a list of text/image_url parts)
    -> Responses API content parts."""
    text_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(content, str):
        return [{"type": text_type, "text": content}]
    parts = []
    for p in content:
        if p.get("type") == "text":
            parts.append({"type": text_type, "text": p["text"]})
        elif p.get("type") == "image_url":
            parts.append({"type": "input_image", "image_url": p["image_url"]["url"]})
    return parts


def _build_input(question, anchor_text, page_text, history, image_data_url) -> list[dict]:
    items = []
    for turn in history[-16:]:
        if turn["role"] not in ("user", "assistant"):
            continue
        items.append({
            "type": "message",
            "role": turn["role"],
            "content": _to_parts(turn["content"], turn["role"]),
        })
    items.append({
        "type": "message",
        "role": "user",
        "content": _to_parts(_user_content(anchor_text, page_text, question, image_data_url), "user"),
    })
    return items


def _error_event(status: Optional[int], body: bytes) -> dict:
    msg = body.decode("utf-8", "replace")
    err_type = None
    try:
        obj = json.loads(body)
        err = obj.get("error") or obj.get("detail") or {}
        if isinstance(err, dict):
            err_type = err.get("type") or err.get("code")
            msg = err.get("message") or msg
            if err.get("resets_in_seconds"):
                msg += f" (resets in ~{int(err['resets_in_seconds']) // 60} min)"
        elif isinstance(err, str):
            msg = err
    except Exception:
        pass
    return {
        "type": "error",
        "message": f"HTTP {status}: {msg}" if status else msg,
        "status": status,
        "retryable": status in RETRYABLE_STATUS and err_type not in _NON_RETRYABLE_TYPES,
    }


def stream_codex(
    provider: Provider,
    question: str,
    anchor_text: Optional[str],
    page_text: Optional[str],
    history: list[dict],
    image_data_url: Optional[str] = None,
) -> Iterator[dict]:
    body = {
        "model": provider.model,
        "instructions": SYSTEM_PROMPT,
        "input": _build_input(question, anchor_text, page_text, history, image_data_url),
        "tools": [],
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "reasoning": {"effort": provider.reasoning_effort},
        # The backend rejects requests that ask it to keep the response.
        "store": False,
        "stream": True,
    }

    for attempt in range(2):
        try:
            token, account_id = codex_auth.get_credentials(force_refresh=attempt > 0)
        except codex_auth.CodexAuthError as e:
            yield {"type": "error", "message": str(e), "status": None, "retryable": False}
            return
        headers = {
            "Authorization": f"Bearer {token}",
            "chatgpt-account-id": account_id,
            "OpenAI-Beta": "responses=experimental",
            "originator": "codex_cli_rs",
            "session_id": str(uuid.uuid4()),
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        try:
            with httpx.Client(timeout=httpx.Timeout(120.0, read=180.0)) as client:
                with client.stream("POST", ENDPOINT, headers=headers, json=body) as r:
                    if r.status_code == 401 and attempt == 0:
                        # Token revoked or expired early: refresh once, resend.
                        r.read()
                        continue
                    if r.status_code >= 400:
                        yield _error_event(r.status_code, r.read())
                        return
                    yield from _parse_stream(r)
                    return
        except httpx.HTTPError as e:
            yield {"type": "error", "message": str(e), "status": None, "retryable": True}
            return


def _parse_stream(r: httpx.Response) -> Iterator[dict]:
    truncated = False
    for line in r.iter_lines():
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        kind = obj.get("type")
        if kind == "response.output_text.delta":
            if obj.get("delta"):
                yield {"type": "token", "text": obj["delta"]}
        elif kind == "response.incomplete":
            reason = ((obj.get("response") or {}).get("incomplete_details") or {}).get("reason")
            truncated = truncated or reason == "max_output_tokens"
        elif kind in ("response.failed", "error"):
            err = (obj.get("response") or {}).get("error") or obj.get("error") or obj
            msg = err.get("message") if isinstance(err, dict) else str(err)
            yield {"type": "error", "message": msg or "Response failed", "status": None, "retryable": True}
            return
    if truncated:
        yield {"type": "token", "text": TRUNCATION_NOTICE}
    yield {"type": "done"}


if __name__ == "__main__":
    # Quick check from a terminal: python -m app.llm.codex
    import sys
    from app.llm.providers import chatgpt_provider

    p = chatgpt_provider()
    if p is None:
        sys.exit(f"No usable Codex ChatGPT login at {codex_auth.auth_path()} — run `codex login`.")
    print(f"model={p.model} effort={p.reasoning_effort}\n")
    for ev in stream_codex(p, "In one sentence: what is an eigenvector?", None, None, []):
        if ev["type"] == "token":
            print(ev["text"], end="", flush=True)
        elif ev["type"] == "error":
            sys.exit(f"\nERROR: {ev['message']}")
    print("\n\nOK")
