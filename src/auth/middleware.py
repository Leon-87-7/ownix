"""Session middleware — gates /api/* routes; exempts /webhook, /health, login, Mini App bootstrap, and Google callback."""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from src import database
from src.auth import extension_tokens, mcp_tokens
from src.auth import session as session_store
from src.config import settings

COOKIE_NAME = "vig_session"
VIEW_AS_COOKIE = "ownix_view_as"
_BEARER_PREFIX = "bearer "

# Paths that bypass the session gate entirely
_OPEN_PATHS = frozenset(["/webhook", "/webhook/ops", "/health"])

# Login/bootstrap endpoints — must be reachable without a session.
_OPEN_API_PATHS = frozenset(
    [
        "/api/auth/telegram",
        "/api/auth/dev-login",
        "/api/auth/reviewer-login",
        "/api/auth/viewer-login",
        "/api/auth/miniapp/session",
        "/api/auth/handoff",
        "/api/auth/github/connect",
        "/api/auth/github/callback",
        "/api/auth/google/connect",
        "/api/auth/google/callback",
        "/api/auth/email/request",
        "/api/auth/email/callback",
        "/api/google/callback",
        # The pairing code itself is the credential here (issue #479) — there
        # is no session to check yet when the extension redeems it.
        "/api/extension/token",
        "/api/mcp/token",
    ]
)
# OAuth front door for MCP connectors (src/api/mcp_oauth.py): register/token
# carry their own client credentials, and authorize resolves the session
# cookie itself so it can render a sign-in page instead of a bare 401.
_OPEN_API_PREFIXES = ("/api/preview/", "/api/oauth/")

_PRE_APPROVAL_AUTH_PATHS = frozenset(
    [
        "/api/auth/me",
        "/api/auth/email",
        "/api/auth/logout",
        "/api/auth/dev-approve",
    ]
)

# Mini App "Connect Google" opens this path via Telegram's openLink, which hands off
# to the system browser — a separate cookie jar with no access to the webview session.
# The Mini App page appends a single-use handoff token (not the session id itself) as
# a query param so this one path can authenticate without the cookie.
_HANDOFF_TOKEN_PATHS = frozenset(["/api/google/connect"])

# A bearer extension token (issue #479) is scoped to Intake only — it must
# never carry the same authority as a full dashboard session (account email
# changes, Google disconnect, job deletes, minting more pairing codes, …).
# Least-privilege: only these prefixes will even attempt bearer resolution.
_BEARER_ALLOWED_PREFIXES = ("/api/intake/", "/api/mcp/")


class SessionMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        path = request.url.path

        if path in _OPEN_PATHS or path in _OPEN_API_PATHS or path.startswith(_OPEN_API_PREFIXES):
            return await call_next(request)

        if not path.startswith("/api/"):
            return await call_next(request)

        session_id = request.cookies.get(COOKIE_NAME)
        user = await session_store.resolve(session_id) if session_id else None

        # Bearer traffic (Chrome extension, issue #479) is distinct from
        # session-cookie traffic — checked only when no session cookie
        # resolved, so a same-site request can't be confused for one. Scoped
        # to _BEARER_ALLOWED_PREFIXES: a stolen/leaked extension token must
        # not double as a full-account session on unrelated routes.
        if user is None and path.startswith(_BEARER_ALLOWED_PREFIXES):
            auth_header = request.headers.get("authorization", "")
            if auth_header.lower().startswith(_BEARER_PREFIX):
                token = auth_header[len(_BEARER_PREFIX) :].strip()
                if path.startswith("/api/mcp/"):
                    chat_id = await mcp_tokens.resolve_mcp_token(token) if token else None
                    auth_source = "mcp_token"
                else:
                    chat_id = await extension_tokens.resolve_extension_token(token) if token else None
                    auth_source = "extension_token"
                if chat_id is not None:
                    user = {"id": chat_id, "auth": auth_source}

        # A stale/expired same-origin cookie must not block the handoff-token
        # fallback — fall back to it whenever cookie resolution didn't yield a user.
        if user is None and path in _HANDOFF_TOKEN_PATHS:
            token = request.query_params.get("token")
            if token:
                handoff_session_id = await session_store.redeem_handoff(token)
                if handoff_session_id:
                    user = await session_store.resolve(handoff_session_id)
        if user is None:
            headers = None
            if path.startswith("/api/mcp/") or path == "/api/mcp":
                # RFC 9728 discovery hint — how OAuth clients (claude.ai
                # connectors) find the authorization server.
                from src.api.mcp_oauth import www_authenticate_header

                headers = {"WWW-Authenticate": www_authenticate_header(path)}
            return JSONResponse({"detail": "Not authenticated"}, status_code=401, headers=headers)
        if (
            not settings.REVIEWER_LOGIN_ENABLED
            and (
                user.get("source") == "reviewer_login"
                or user.get("username") == "chrome_reviewer"
            )
        ):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        if (
            not settings.VIEWER_LOGIN_ENABLED
            and (
                user.get("source") == "viewer_login"
                or user.get("id") == settings.VIEWER_LOGIN_USER_ID
            )
        ):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)

        real_id = int(user["id"])
        user = {**user, "real_id": real_id}
        if (
            settings.is_operator(real_id)
            and settings.VIEWER_LOGIN_ENABLED
            and request.cookies.get(VIEW_AS_COOKIE)
        ):
            user["id"] = settings.VIEWER_LOGIN_USER_ID
        request.state.user = user
        # Only these auth routes are intentionally reachable before approval.
        if path in _PRE_APPROVAL_AUTH_PATHS:
            return await call_next(request)

        status = await database.get_user_status(int(user["id"]))
        if status != "approved":
            return JSONResponse({"detail": "Approval required"}, status_code=403)

        if path.startswith("/api/newsletter") and not settings.is_operator(int(user["id"])):
            return JSONResponse({"detail": "Not found"}, status_code=404)

        return await call_next(request)
