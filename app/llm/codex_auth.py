"""Credentials for the "use my ChatGPT subscription" provider.

Piggybacks on the login the official Codex CLI already did (`codex login`,
"Sign in with ChatGPT"): Codex keeps an OAuth access/refresh token pair in
$CODEX_HOME/auth.json (default ~/.codex/auth.json). We read that file,
refresh the access token when it's about to expire, and write the new
tokens back so Codex itself keeps working — OpenAI rotates refresh tokens,
so a refresh we didn't persist would log Codex out.

UNOFFICIAL: OpenAI doesn't document or support this for third-party apps.
It can break whenever OpenAI changes the backend, and usage counts against
the ChatGPT plan's Codex limits.

Concurrency: several reader windows can run at once (separate processes),
so every read-check-refresh-write cycle holds an exclusive flock. Codex
itself doesn't take our lock; if Codex and the reader happen to refresh in
the same instant, one of them ends up with a dead refresh token and the
fix is a `codex login`.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

# Codex CLI's public OAuth client id (it's in every Codex install; it
# identifies the app, not the user).
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
TOKEN_URL = "https://auth.openai.com/oauth/token"

# Refresh this long before the access token actually expires, so a token
# can't run out partway through a long streamed answer.
REFRESH_MARGIN_S = 300


class CodexAuthError(Exception):
    """Something the user has to fix (usually: run `codex login`)."""


def auth_path() -> Path:
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    return Path(home) / "auth.json"


def _lock_path() -> Path:
    from app import settings
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    return settings.DATA_DIR / "codex-auth.lock"


def available() -> bool:
    """Cheap check (no network): is there a ChatGPT login to use?"""
    try:
        data = json.loads(auth_path().read_text())
    except (OSError, ValueError):
        return False
    tokens = data.get("tokens") or {}
    return bool(tokens.get("refresh_token") and tokens.get("account_id"))


def _jwt_exp(token: str) -> float:
    """Expiry (unix seconds) from a JWT's payload; 0 if unreadable, which
    makes the caller refresh — the safe direction."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0.0


def _write_back(path: Path, data: dict) -> None:
    """Atomic replace, keeping auth.json private (0600) like Codex does."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".auth.json.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _refresh(data: dict) -> dict:
    tokens = data["tokens"]
    try:
        r = httpx.post(
            TOKEN_URL,
            json={
                "client_id": CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "scope": "openid profile email",
            },
            timeout=30.0,
        )
    except httpx.HTTPError as e:
        raise CodexAuthError(f"Couldn't reach auth.openai.com to refresh the ChatGPT login: {e}") from e
    if r.status_code >= 400:
        raise CodexAuthError(
            f"ChatGPT login refresh failed (HTTP {r.status_code}). "
            "Run `codex login` in a terminal to sign in again."
        )
    fresh = r.json()
    for key in ("access_token", "refresh_token", "id_token"):
        if fresh.get(key):
            tokens[key] = fresh[key]
    data["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return data


def get_credentials(force_refresh: bool = False) -> tuple[str, str]:
    """Return (access_token, account_id), refreshing first if needed.
    Blocking (may do one HTTP call) — call from a worker thread."""
    path = auth_path()
    with open(_lock_path(), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Re-read under the lock: another window (or Codex) may have just
        # refreshed, in which case our in-hand refresh token is already dead.
        try:
            data = json.loads(path.read_text())
        except OSError:
            raise CodexAuthError(f"No Codex login found at {path}. Run `codex login` first.")
        except ValueError:
            raise CodexAuthError(f"{path} isn't valid JSON. Run `codex login` to recreate it.")
        tokens = data.get("tokens") or {}
        if not tokens.get("refresh_token") or not tokens.get("account_id"):
            raise CodexAuthError(
                "Codex isn't signed in with a ChatGPT account. Run `codex login` and pick "
                "'Sign in with ChatGPT'."
            )
        access = tokens.get("access_token") or ""
        if force_refresh or _jwt_exp(access) - time.time() < REFRESH_MARGIN_S:
            data = _refresh(data)
            _write_back(path, data)
            tokens = data["tokens"]
        return tokens["access_token"], tokens["account_id"]
