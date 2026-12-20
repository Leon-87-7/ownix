"""Opaque session store (ADR-0016 — Redis in production, memory for local dev)."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Any

import redis.asyncio as redis

from src.config import settings
from src.utils.logger import get_logger

log = get_logger(__name__)

_SESSION_PREFIX = "session:"
_TTL_SECONDS = 30 * 24 * 3600  # 30 days

_HANDOFF_PREFIX = "connect_handoff:"
_HANDOFF_TTL_SECONDS = 60

_DASHBOARD_HANDOFF_PREFIX = "dashboard_handoff:"
_GITHUB_OAUTH_STATE_PREFIX = "github_oauth_state:"
_GOOGLE_LOGIN_STATE_PREFIX = "google_login_state:"
_EMAIL_MAGIC_LINK_PREFIX = "email_magic_link:"
_DISCORD_PAIRING_PREFIX = "discord_pairing:"

# Per-account index of minted session ids, so account deletion can invalidate
# every device's session (not just the one that triggered deletion) — closes
# the window where a stale second-device session could resurrect a just-deleted
# account via a pre-approval route like PUT /api/auth/email.
_ACCOUNT_SESSIONS_PREFIX = "account_sessions:"

_redis: redis.Redis | None = None
_memory: dict[str, tuple[str, float | None]] = {}
# ponytail: memory backend is local-dev only (Redis backs prod) — no TTL on
# this index, since dev processes restart often enough that unbounded growth
# never matters in practice.
_memory_account_sessions: dict[int, set[str]] = {}


def _client() -> redis.Redis:
    """Return the module-level Redis client, recreating it if the event loop
    that owns it has moved on. A client is a set of sockets bound to the loop
    running when it was first created; reusing it after that loop closes
    raises `RuntimeError: Event loop is closed`. Long-running processes (the
    API, the worker) run one loop for their whole lifetime so this never
    triggers there, but anything that opens a new loop per call — notably
    starlette's TestClient, which spins up a fresh loop per request when not
    used as a context manager — needs the client re-bound each time.

    The owning loop is tagged on the client instance itself (not a
    module-level side-channel) so a client swapped in directly — e.g. tests
    monkeypatching `_redis` to a fake — is never second-guessed here: it
    carries no tag, so it's returned as-is.
    """
    global _redis
    loop = asyncio.get_running_loop()
    owning_loop = getattr(_redis, "_vig_owning_loop", None) if _redis is not None else None
    if _redis is None or (owning_loop is not None and owning_loop is not loop):
        _redis = redis.from_url(settings.REDIS_URL, decode_responses=True)
        _redis._vig_owning_loop = loop
    return _redis


def _use_memory() -> bool:
    return settings.SESSION_BACKEND.lower() == "memory"


def _memory_set(key: str, value: str, *, ex: int | None = None) -> None:
    expires_at = time.monotonic() + ex if ex is not None else None
    _memory[key] = (value, expires_at)


def _memory_get(key: str) -> str | None:
    item = _memory.get(key)
    if item is None:
        return None
    value, expires_at = item
    if expires_at is not None and time.monotonic() >= expires_at:
        _memory.pop(key, None)
        return None
    return value


# Public dual-backend (Redis/memory) primitives for callers that need their
# own key namespace without standing up a third store — e.g.
# `src.auth.bearer_token_store`. Session/handoff/OAuth-state logic above
# keeps using the private helpers directly; these exist so a second module
# never has to re-derive the `_use_memory()` branch itself.


async def kv_get(key: str) -> str | None:
    return _memory_get(key) if _use_memory() else await _client().get(key)


async def kv_set(key: str, value: str, *, ex: int | None = None) -> None:
    if _use_memory():
        _memory_set(key, value, ex=ex)
    else:
        await _client().set(key, value, ex=ex)


async def kv_set_if_exists(key: str, value: str) -> None:
    """Write only if `key` is still present — no-op if it was deleted
    concurrently (guards a revoke racing a read-then-write elsewhere).

    Any expiry already on `key` is kept (Redis `KEEPTTL`; the memory backend
    reuses the stored deadline), so touching a key written with
    `kv_set(..., ex=...)` never makes it permanent. The memory branch goes
    through `_memory_get` first so a lazily-expired entry counts as absent,
    matching Redis's `XX`.
    """
    if _use_memory():
        if _memory_get(key) is not None:
            _memory[key] = (value, _memory[key][1])
    else:
        await _client().set(key, value, xx=True, keepttl=True)


async def kv_swap_if_exists(key: str, value: str) -> str | None:
    """Atomically replace `key`'s value, keeping its TTL, and return the old
    value — or None (writing nothing) if `key` is absent.

    One Redis command (`SET XX KEEPTTL GET`), so of two concurrent callers
    exactly one gets the original value back; the other gets whatever the
    first wrote. Used to turn a single-use credential into a tombstone in
    the same step that consumes it.
    """
    if _use_memory():
        old = _memory_get(key)
        if old is not None:
            _memory[key] = (value, _memory[key][1])
        return old
    return await _client().set(key, value, xx=True, keepttl=True, get=True)


async def kv_delete(key: str) -> None:
    if _use_memory():
        _memory.pop(key, None)
    else:
        await _client().delete(key)


async def set_add(key: str, member: str) -> None:
    if _use_memory():
        members = json.loads(_memory_get(key) or "[]")
        if member not in members:
            members.append(member)
        _memory_set(key, json.dumps(members))
    else:
        await _client().sadd(key, member)


async def set_remove(key: str, member: str) -> None:
    if _use_memory():
        members = json.loads(_memory_get(key) or "[]")
        if member in members:
            members.remove(member)
            _memory_set(key, json.dumps(members))
    else:
        await _client().srem(key, member)


async def set_members(key: str) -> list[str]:
    if _use_memory():
        return json.loads(_memory_get(key) or "[]")
    return list(await _client().smembers(key))


async def close() -> None:
    global _redis
    if _redis is not None:
        await _redis.close()
        _redis = None
    _memory.clear()


async def mint(user: dict[str, Any]) -> str:
    """Create a new session for user and return the opaque session_id."""
    session_id = secrets.token_urlsafe(32)
    key = f"{_SESSION_PREFIX}{session_id}"
    tg_id = user.get("id")
    if _use_memory():
        _memory_set(key, json.dumps(user), ex=_TTL_SECONDS)
        if tg_id is not None:
            _memory_account_sessions.setdefault(int(tg_id), set()).add(session_id)
    else:
        client = _client()
        await client.set(key, json.dumps(user), ex=_TTL_SECONDS)
        if tg_id is not None:
            index_key = f"{_ACCOUNT_SESSIONS_PREFIX}{tg_id}"
            await client.sadd(index_key, session_id)
            await client.expire(index_key, _TTL_SECONDS)
    log.info("session_minted", tg_id=tg_id)
    return session_id


async def resolve(session_id: str) -> dict[str, Any] | None:
    """Return the user dict for session_id, or None if missing / corrupt."""
    key = f"{_SESSION_PREFIX}{session_id}"
    raw = _memory_get(key) if _use_memory() else await _client().get(key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log.error("session_decode_error", session_id=session_id[:8])
        return None


async def revoke(session_id: str) -> None:
    """Delete the session key immediately (one Redis DEL)."""
    key = f"{_SESSION_PREFIX}{session_id}"
    if _use_memory():
        _memory.pop(key, None)
    else:
        await _client().delete(key)
    log.info("session_revoked")


async def revoke_account(tg_id: int) -> None:
    """Revoke every session ever minted for tg_id, across all devices.

    Used by account deletion: revoking only the triggering session leaves a
    stale-but-valid session on another device able to reach pre-approval
    routes (e.g. PUT /api/auth/email) and re-create the just-deleted account.
    """
    if _use_memory():
        session_ids = _memory_account_sessions.pop(int(tg_id), set())
        for session_id in session_ids:
            _memory.pop(f"{_SESSION_PREFIX}{session_id}", None)
    else:
        client = _client()
        index_key = f"{_ACCOUNT_SESSIONS_PREFIX}{tg_id}"
        session_ids = await client.smembers(index_key)
        if session_ids:
            await client.delete(*(f"{_SESSION_PREFIX}{sid}" for sid in session_ids))
        await client.delete(index_key)
    log.info("account_sessions_revoked", tg_id=tg_id)


async def _mint_token(prefix: str, value: str, ttl: int) -> str:
    token = secrets.token_urlsafe(24)
    key = f"{prefix}{token}"
    if _use_memory():
        _memory_set(key, value, ex=ttl)
    else:
        await _client().set(key, value, ex=ttl)
    return token


async def _redeem_token(prefix: str, token: str) -> str | None:
    """Atomically fetch-and-delete the value for a token.

    Uses GETDEL (single round trip) rather than GET+DELETE so a concurrent retry
    within the TTL can't redeem the same token twice.
    """
    key = f"{prefix}{token}"
    if _use_memory():
        value = _memory_get(key)
        _memory.pop(key, None)
        return value
    return await _client().getdel(key)


async def mint_handoff(session_id: str, ttl: int = _HANDOFF_TTL_SECONDS) -> str:
    """Create a short-lived, single-use token that redeems to session_id.

    Used when a session must cross into a context with no cookie access — Mini App
    openLink hands off to the system browser, a separate cookie jar. Putting the real
    session id in that URL would leak a long-lived, reusable credential via browser
    history and server access logs; this token is single-use and expires after `ttl`
    seconds (default 60s; job dashboard links use a longer ttl since they can sit
    unread in chat history).
    """
    return await _mint_token(_HANDOFF_PREFIX, session_id, ttl)


async def redeem_handoff(token: str) -> str | None:
    """Atomically fetch-and-delete the session id for a handoff token."""
    return await _redeem_token(_HANDOFF_PREFIX, token)


async def mint_dashboard_handoff(chat_id: int, ttl: int) -> str:
    """Create a single-use dashboard handoff token for a Telegram chat id."""
    return await _mint_token(_DASHBOARD_HANDOFF_PREFIX, str(chat_id), ttl)


async def redeem_dashboard_handoff(token: str) -> int | None:
    """Atomically fetch-and-delete the chat id for a dashboard handoff token."""
    value = await _redeem_token(_DASHBOARD_HANDOFF_PREFIX, token)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        log.error("dashboard_handoff_decode_error")
        return None


async def mint_github_oauth_state(value: str, ttl: int = 600) -> str:
    return await _mint_token(_GITHUB_OAUTH_STATE_PREFIX, value, ttl)


async def redeem_github_oauth_state(token: str) -> str | None:
    return await _redeem_token(_GITHUB_OAUTH_STATE_PREFIX, token)


async def mint_google_login_state(value: str, ttl: int = 600) -> str:
    return await _mint_token(_GOOGLE_LOGIN_STATE_PREFIX, value, ttl)


async def redeem_google_login_state(token: str) -> str | None:
    return await _redeem_token(_GOOGLE_LOGIN_STATE_PREFIX, token)


async def mint_email_magic_link(email: str, ttl: int = 900) -> str:
    return await _mint_token(_EMAIL_MAGIC_LINK_PREFIX, email, ttl)


async def redeem_email_magic_link(token: str) -> str | None:
    return await _redeem_token(_EMAIL_MAGIC_LINK_PREFIX, token)


async def mint_discord_pairing(owner_id: int, ttl: int = 300) -> str:
    return await _mint_token(_DISCORD_PAIRING_PREFIX, str(owner_id), ttl)


async def redeem_discord_pairing(token: str) -> int | None:
    value = await _redeem_token(_DISCORD_PAIRING_PREFIX, token)
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None
