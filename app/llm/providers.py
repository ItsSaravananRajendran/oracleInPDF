"""Provider selection: ChatGPT subscription (when explicitly enabled) >
OpenRouter > Google AI Studio > MiniMax. The API-key providers keep the
webapp's priority order; the ChatGPT one is opt-in, so it wins when it's on."""
from __future__ import annotations

from app import settings
from app.llm import codex_auth
from app.llm.base import Provider


def chatgpt_provider() -> Provider | None:
    """Uses the Codex CLI's "Sign in with ChatGPT" login (see llm/codex_auth.py)."""
    if not codex_auth.available():
        return None
    return Provider(
        name="chatgpt",
        endpoint="https://chatgpt.com/backend-api/codex/responses",
        model=settings.CHATGPT_MODEL,
        api_key="",  # OAuth token fetched per request by llm/codex.py
        kind="codex",
        reasoning_effort=settings.CHATGPT_REASONING_EFFORT,
    )


def active_provider() -> Provider | None:
    if settings.USE_CHATGPT:
        p = chatgpt_provider()
        if p is not None:
            return p
    if settings.OPENROUTER_API_KEY:
        return Provider(
            name="openrouter",
            endpoint="https://openrouter.ai/api/v1/chat/completions",
            model=settings.OPENROUTER_MODEL,
            api_key=settings.OPENROUTER_API_KEY,
            extra_headers={
                "HTTP-Referer": "https://github.com/ItsSaravananRajendran/customPdfReader",
                "X-Title": "Custom PDF Reader",
            },
            max_tokens=settings.OPENROUTER_MAX_TOKENS,
        )
    if settings.GOOGLE_AI_STUDIO_API_KEY:
        return Provider(
            name="google",
            endpoint="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            model=settings.GOOGLE_MODEL,
            api_key=settings.GOOGLE_AI_STUDIO_API_KEY,
            max_tokens=settings.GOOGLE_MAX_TOKENS,
        )
    if settings.MINIMAX_API_KEY:
        return Provider(
            name="minimax",
            endpoint="https://api.minimax.io/v1/chat/completions",
            model=settings.MINIMAX_MODEL,
            api_key=settings.MINIMAX_API_KEY,
            max_tokens=settings.MINIMAX_MAX_TOKENS,
        )
    return None
