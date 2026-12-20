"""OAuth 2.1 front door for the MCP server, so claude.ai custom connectors can sign in.

claude.ai's custom-connector form only offers OAuth or no sign-in, so the
pairing-code + static bearer flow in `src/api/mcp_auth.py` cannot be used
there. This module is a thin OAuth layer over that same token store — it does
not introduce a new credential type:

- Discovery: RFC 9728 protected-resource metadata and RFC 8414
  authorization-server metadata under `/.well-known/`.
- Dynamic client registration (RFC 7591) at `/api/oauth/register`.
- Authorization-code + PKCE (S256 only) at `/api/oauth/authorize`. The
  advertised authorize URL lives on the *dashboard* host, because the
  `vig_session` cookie is host-only there (the dashboard reaches this API
  through Next's `/api/*` rewrite). The signed-in dashboard session is the
  login; the user clicks Approve on a minimal consent page.
- `/api/oauth/token` issues a normal MCP bearer token
  (`mcp_tokens.issue_mcp_token`) as the access token — the existing
  middleware already resolves it on `/api/mcp/*` — plus a rotating,
  single-use refresh token bound to that access token. Access tokens expire
  after an hour (`expires_in`), so a leaked one is short-lived; the refresh
  token rotates on every use.
- Registration only accepts claude.ai / claude.com (or loopback) redirect
  URIs, and unused client records age out.

Revoking the connector's token in the dashboard is authoritative: a refresh
token whose linked access token is gone is rejected, so the client cannot
silently mint a replacement.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from string import Template
from typing import Any
from urllib.parse import unquote_plus, urlencode, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from src import database
from src.auth import mcp_tokens
from src.auth import session as session_store
from src.config import settings
from src.intake import rate_limit
from src.intake.client_key import resolve_client_key

COOKIE_NAME = "vig_session"

_CLIENT_PREFIX = "oauth_client:"
_CODE_PREFIX = "oauth_code:"
_CONSENT_PREFIX = "oauth_consent:"
_REFRESH_PREFIX = "oauth_refresh:"
_GRANT_PREFIX = "oauth_grant:"
_REVOKED_GRANT_PREFIX = "oauth_grant_revoked:"

CODE_TTL_SECONDS = 600
CONSENT_TTL_SECONDS = 600
ACCESS_TTL_SECONDS = 3600
REFRESH_TTL_SECONDS = 90 * 24 * 3600
# A registered client that never completes a grant ages out; every
# successful token grant pushes this back out.
CLIENT_TTL_SECONDS = REFRESH_TTL_SECONDS

# Registration accepts redirect URIs only on these hosts (plus loopback for
# local/native clients). Ownix has one intended OAuth client — claude.ai's
# connector — so open registration to any https host would only serve to
# let a third party collect codes through a consent page it named itself.
_ALLOWED_REDIRECT_HOSTS = frozenset({"claude.ai", "claude.com"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_CONNECTOR_LABEL = "OAuth connector"
_BEARER_SCHEME = "Bearer"
_SCOPES = ["offline_access"]
_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
_BLOCKED_SESSION_SOURCES = frozenset({"reviewer_login", "viewer_login"})

oauth_router = APIRouter(tags=["mcp-oauth"])


# --- URLs ---------------------------------------------------------------------


def api_base() -> str:
    return settings.WEBHOOK_URL.rstrip("/")


def dashboard_base() -> str:
    return (settings.DASHBOARD_URL or settings.WEBHOOK_URL).rstrip("/")


def mcp_resource_url() -> str:
    """The URL users paste into the connector form (trailing slash: the MCP
    app is mounted at /api/mcp with streamable_http_path="/")."""
    return f"{api_base()}/api/mcp/"


def resource_metadata_url(*, trailing_slash: bool = True) -> str:
    suffix = "/" if trailing_slash else ""
    return f"{api_base()}/.well-known/oauth-protected-resource/api/mcp{suffix}"


def www_authenticate_header(path: str = "/api/mcp/") -> str:
    """Point at the metadata document whose `resource` matches the URL the
    client actually called, with or without the trailing slash — clients
    compare the two, and users paste either form."""
    url = resource_metadata_url(trailing_slash=path != "/api/mcp")
    return f'Bearer resource_metadata="{url}"'


# --- Discovery ----------------------------------------------------------------


def _protected_resource_metadata(*, trailing_slash: bool = True) -> dict[str, Any]:
    resource = mcp_resource_url() if trailing_slash else mcp_resource_url().rstrip("/")
    return {
        "resource": resource,
        "authorization_servers": [api_base()],
        "scopes_supported": _SCOPES,
        "bearer_methods_supported": ["header"],
        "resource_name": "Ownix",
    }


@oauth_router.get("/.well-known/oauth-protected-resource")
@oauth_router.get("/.well-known/oauth-protected-resource/api/mcp/")
async def protected_resource_metadata() -> dict[str, Any]:
    return _protected_resource_metadata()


@oauth_router.get("/.well-known/oauth-protected-resource/api/mcp")
async def protected_resource_metadata_no_slash() -> dict[str, Any]:
    # RFC 9728 §3.1: the metadata URL is derived from the resource URL, so
    # `/api/mcp` (no slash) gets a document naming exactly that resource.
    return _protected_resource_metadata(trailing_slash=False)


@oauth_router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata() -> dict[str, Any]:
    return {
        "issuer": api_base(),
        "authorization_endpoint": f"{dashboard_base()}/api/oauth/authorize",
        "token_endpoint": f"{api_base()}/api/oauth/token",
        "registration_endpoint": f"{api_base()}/api/oauth/register",
        "scopes_supported": _SCOPES,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(_AUTH_METHODS),
    }


# --- Helpers ------------------------------------------------------------------


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _valid_redirect_uri(uri: str) -> bool:
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    if parsed.fragment or not parsed.netloc:
        return False
    if parsed.scheme == "https" and parsed.hostname in _ALLOWED_REDIRECT_HOSTS:
        return True
    # Loopback redirects for local/native clients (RFC 8252 §7.3).
    return parsed.scheme in {"http", "https"} and parsed.hostname in _LOOPBACK_HOSTS


async def _get_client(client_id: str) -> dict[str, Any] | None:
    if not client_id or len(client_id) > 128:
        return None
    raw = await session_store.kv_get(f"{_CLIENT_PREFIX}{client_id}")
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _pkce_matches(verifier: str, challenge: str) -> bool:
    if not 43 <= len(verifier) <= 128:
        return False
    digest = hashlib.sha256(verifier.encode("ascii", "ignore")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


def _with_query(uri: str, params: dict[str, str]) -> str:
    separator = "&" if urlparse(uri).query else "?"
    return "".join((uri, separator, urlencode(params)))


async def _session_chat_id(request: Request) -> int | None:
    """The approved, real (non-reviewer/viewer) dashboard user, or None."""
    session_id = request.cookies.get(COOKIE_NAME)
    user = await session_store.resolve(session_id) if session_id else None
    if user is None or user.get("source") in _BLOCKED_SESSION_SOURCES:
        return None
    chat_id = int(user["id"])
    if await database.get_user_status(chat_id) != "approved":
        return None
    return chat_id


# Pages are fixed `Template`s; every value substituted into one is
# `html.escape`d by `_render` — nothing reaches the markup unescaped.
_PAGE = Template(
    """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>$title</title>
<style>
body{font-family:system-ui,sans-serif;background:#0f1115;color:#e8e8ea;display:grid;
place-items:center;min-height:100vh;margin:0;padding:16px;box-sizing:border-box}
main{max-width:420px;width:100%;background:#181b21;border:1px solid #2a2e37;border-radius:12px;padding:24px}
h1{font-size:1.2rem;margin:0 0 12px} p{line-height:1.5;color:#b8bac2}
.row{display:flex;gap:12px;margin-top:20px}
button,a.btn{flex:1;padding:10px 14px;border-radius:8px;border:1px solid #2a2e37;font-size:1rem;
cursor:pointer;text-align:center;text-decoration:none;color:#e8e8ea;background:transparent}
button.primary,a.primary{background:#e8e8ea;color:#0f1115;border-color:#e8e8ea}
</style></head><body><main>$body</main></body></html>"""
)
_MESSAGE_BODY = Template("<h1>$heading</h1><p>$text</p>")
_SIGN_IN_BODY = Template(
    "<h1>Sign in to Ownix first</h1>"
    "<p>Sign in to the Ownix dashboard in this browser, then come back to this tab "
    "and press Continue.</p>"
    '<div class="row"><a class="btn" href="$login" target="_blank" rel="noopener">Sign in</a>'
    '<a class="btn primary" href="$retry">Continue</a></div>'
)
_CONSENT_BODY = Template(
    "<h1>Connect $name to Ownix?</h1>"
    "<p><strong>$name</strong> ($host) will be able to read your Index, manage your "
    "Spaces and delete links you approve, using the Ownix MCP tools.</p>"
    "<p>You can revoke access any time from the dashboard's MCP tokens list.</p>"
    '<form method="post" action="/api/oauth/authorize" class="row">'
    '<input type="hidden" name="ticket" value="$ticket">'
    '<button type="submit" name="decision" value="deny">Cancel</button>'
    '<button type="submit" name="decision" value="approve" class="primary">Approve</button>'
    "</form>"
)


def _render(template: Template, **values: str) -> str:
    return template.substitute({k: html.escape(v, quote=True) for k, v in values.items()})


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """`body` must already be rendered markup (from `_render`)."""
    return HTMLResponse(
        _PAGE.substitute(title=html.escape(title), body=body),
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
    )


def _message_page(heading: str, text: str, status: int) -> HTMLResponse:
    return _page("Ownix", _render(_MESSAGE_BODY, heading=heading, text=text), status)


# --- Registration -------------------------------------------------------------


@oauth_router.post("/api/oauth/register")
async def register_client(request: Request) -> Response:
    rate_limit.enforce(f"oauth_register:{resolve_client_key(request)}", max_requests=10)
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _oauth_error("invalid_client_metadata", "Body must be JSON")
    if not isinstance(body, dict):
        return _oauth_error("invalid_client_metadata", "Body must be a JSON object")

    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not 1 <= len(redirect_uris) <= 10
        or not all(isinstance(u, str) and len(u) <= 2048 and _valid_redirect_uri(u) for u in redirect_uris)
    ):
        return _oauth_error(
            "invalid_redirect_uri", "redirect_uris must be claude.ai/claude.com or loopback URLs"
        )

    auth_method = body.get("token_endpoint_auth_method", "none")
    if auth_method not in _AUTH_METHODS:
        auth_method = "none"
    client_name = body.get("client_name")
    if not isinstance(client_name, str) or not client_name.strip():
        client_name = "MCP client"
    client_name = client_name.strip()[:100]

    client_id = secrets.token_urlsafe(24)
    record: dict[str, Any] = {
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": auth_method,
        "created_at": time.time(),
    }
    response: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": int(record["created_at"]),
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
    }
    if auth_method != "none":
        client_secret = secrets.token_urlsafe(32)
        record["client_secret_hash"] = _hash(client_secret)
        response["client_secret"] = client_secret
        response["client_secret_expires_at"] = 0
    await session_store.kv_set(
        f"{_CLIENT_PREFIX}{client_id}", json.dumps(record), ex=CLIENT_TTL_SECONDS
    )
    return JSONResponse(response, status_code=201, headers={"Cache-Control": "no-store"})


# --- Authorization ------------------------------------------------------------


@oauth_router.get("/api/oauth/authorize")
async def authorize(request: Request) -> Response:
    params = request.query_params
    client = await _get_client(params.get("client_id", ""))
    redirect_uri = params.get("redirect_uri", "")
    # Until client_id + redirect_uri are verified, errors render here instead
    # of redirecting — never bounce to an unregistered URI (open redirect).
    if client is None:
        return _message_page("Unknown application", "This sign-in link is invalid.", 400)
    if redirect_uri not in client["redirect_uris"]:
        return _message_page("Invalid redirect", "This sign-in link is invalid.", 400)

    state = params.get("state", "")

    def fail(error: str) -> RedirectResponse:
        query = {"error": error}
        if state:
            query["state"] = state
        return RedirectResponse(_with_query(redirect_uri, query), status_code=302)

    if params.get("response_type") != "code":
        return fail("unsupported_response_type")
    challenge = params.get("code_challenge", "")
    if params.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
        return fail("invalid_request")

    chat_id = await _session_chat_id(request)
    if chat_id is None:
        # Build Continue on the dashboard host: behind Next's `/api/*` rewrite,
        # `request.url` names the API host, where the host-only `vig_session`
        # cookie never exists — linking there would loop on this page forever.
        retry_url = f"{dashboard_base()}{request.url.path}"
        if request.url.query:
            retry_url = f"{retry_url}?{request.url.query}"
        body = _render(_SIGN_IN_BODY, login=f"{dashboard_base()}/login", retry=retry_url)
        return _page("Sign in to Ownix", body)

    ticket = await session_store._mint_token(
        _CONSENT_PREFIX,
        json.dumps(
            {
                "chat_id": chat_id,
                "client_id": params["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "state": state,
            }
        ),
        CONSENT_TTL_SECONDS,
    )
    body = _render(
        _CONSENT_BODY,
        name=client["client_name"],
        host=urlparse(redirect_uri).netloc,
        ticket=ticket,
    )
    return _page("Connect to Ownix", body)


@oauth_router.post("/api/oauth/authorize")
async def authorize_decision(request: Request) -> Response:
    form = await request.form()
    ticket = str(form.get("ticket", ""))
    raw = await session_store._redeem_token(_CONSENT_PREFIX, ticket) if ticket else None
    if raw is None:
        return _message_page("This request expired", "Start the connection again.", 400)
    consent = json.loads(raw)
    # The ticket alone is not enough: the browser submitting it must still be
    # signed in as the same user who saw the consent page.
    if await _session_chat_id(request) != consent["chat_id"]:
        return _message_page("Session mismatch", "Start the connection again.", 403)

    query: dict[str, str] = {}
    if form.get("decision") == "approve":
        code = await session_store._mint_token(
            _CODE_PREFIX,
            json.dumps(
                {
                    "chat_id": consent["chat_id"],
                    "client_id": consent["client_id"],
                    "redirect_uri": consent["redirect_uri"],
                    "code_challenge": consent["code_challenge"],
                }
            ),
            CODE_TTL_SECONDS,
        )
        query["code"] = code
    else:
        query["error"] = "access_denied"
    if consent["state"]:
        query["state"] = consent["state"]
    return RedirectResponse(_with_query(consent["redirect_uri"], query), status_code=302)


# --- Token --------------------------------------------------------------------


def _client_credentials(request: Request, form: Any) -> tuple[str, str | None]:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header[6:].strip()).decode()
            client_id, _, secret = decoded.partition(":")
            # RFC 6749 §2.3.1: both halves are form-urlencoded before base64.
            return unquote_plus(client_id), unquote_plus(secret)
        except (ValueError, UnicodeDecodeError):
            return "", None
    secret = form.get("client_secret")
    return str(form.get("client_id", "")), (str(secret) if secret is not None else None)


# A grant is one user's consent to one client: it survives every refresh
# rotation, and its record names the access token currently live for it, so
# replay detection can revoke the token actually in use — not the one the
# replayed credential originally carried.


async def _get_grant(grant_id: str) -> dict[str, Any] | None:
    raw = await session_store.kv_get(f"{_GRANT_PREFIX}{grant_id}")
    return json.loads(raw) if raw is not None else None


async def _save_grant(grant_id: str, grant: dict[str, Any]) -> None:
    await session_store.kv_set(f"{_GRANT_PREFIX}{grant_id}", json.dumps(grant), ex=REFRESH_TTL_SECONDS)


async def _grant_revoked(grant_id: str) -> bool:
    return await session_store.kv_get(f"{_REVOKED_GRANT_PREFIX}{grant_id}") is not None


async def _revoke_grant(grant_id: str) -> None:
    """Replay detected: mark the grant dead and revoke its current access token
    now. Bearer auth never consults the grant, so the live token must go too.

    The revoked flag is its own key, never rewritten by rotation, and is set
    *before* the grant record is read; `_bind_tokens_to_grant` writes the
    record *before* reading the flag. Whichever order a concurrent rotation
    and revocation interleave in, one side sees the other's write: either
    this read finds the new access token, or the rotation finds the flag.
    """
    await session_store.kv_set(f"{_REVOKED_GRANT_PREFIX}{grant_id}", "1", ex=REFRESH_TTL_SECONDS)
    grant = await _get_grant(grant_id)
    if grant is not None:
        await mcp_tokens.revoke_mcp_token(int(grant["chat_id"]), grant["access_token_id"])


async def revoke_token_and_grant(chat_id: int, token_id: str) -> bool:
    """Dashboard revocation of an MCP token. False if `chat_id` has no such token.

    An OAuth connector token takes its whole grant down with it.

    Deleting only the clicked token is not enough: a refresh already past its
    checks could still bind a replacement. Going through `_revoke_grant`
    (flag first, then the grant's live token) gives the same ordering
    guarantee as replay revocation. Pairing-flow tokens carry no grant and
    are simply deleted.
    """
    metadata = await mcp_tokens.mcp_token_metadata(token_id)
    if metadata is None or int(metadata["chat_id"]) != chat_id:
        return False
    grant_id = metadata.get("grant_id")
    if grant_id:
        await _revoke_grant(grant_id)
    await mcp_tokens.revoke_mcp_token(chat_id, token_id)
    return True


async def _issue_tokens(chat_id: int, client_id: str, grant_id: str) -> dict[str, Any]:
    access_token = await mcp_tokens.issue_mcp_token(
        chat_id,
        label=_CONNECTOR_LABEL,
        ttl=ACCESS_TTL_SECONDS,
        retain=REFRESH_TTL_SECONDS,
        extra={"grant_id": grant_id},
    )
    access_token_id = mcp_tokens.mcp_token_id(access_token)
    refresh_token = await session_store._mint_token(
        _REFRESH_PREFIX,
        json.dumps(
            {
                "chat_id": chat_id,
                "client_id": client_id,
                "grant_id": grant_id,
                "access_token_id": access_token_id,
            }
        ),
        REFRESH_TTL_SECONDS,
    )
    return {
        "access_token": access_token,
        "token_type": _BEARER_SCHEME,
        "expires_in": ACCESS_TTL_SECONDS,
        "refresh_token": refresh_token,
        "scope": " ".join(_SCOPES),
        "_access_token_id": access_token_id,
    }


async def _bind_tokens_to_grant(
    grant_id: str, chat_id: int, client_id: str, tokens: dict[str, Any]
) -> bool:
    """Record the new access token as the grant's live one, then check the
    revoked flag (order matters — see `_revoke_grant`). Returns False, after
    revoking the new token, if the grant was revoked meanwhile."""
    await _save_grant(
        grant_id,
        {"chat_id": chat_id, "client_id": client_id, "access_token_id": tokens["_access_token_id"]},
    )
    if await _grant_revoked(grant_id):
        await mcp_tokens.revoke_mcp_token(chat_id, tokens["_access_token_id"])
        return False
    return True


def _token_response(tokens: dict[str, Any]) -> JSONResponse:
    body = {k: v for k, v in tokens.items() if not k.startswith("_")}
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


async def _touch_client(client_id: str, client: dict[str, Any]) -> None:
    """Keep an in-use client registered: push its record's TTL back out."""
    await session_store.kv_set(
        f"{_CLIENT_PREFIX}{client_id}", json.dumps(client), ex=CLIENT_TTL_SECONDS
    )


# Codes and refresh tokens are consumed by atomically swapping their record
# for a tombstone naming the grant (`kv_swap_if_exists`), not by deleting it.
# Whoever gets the live record back is the one redemption; anyone who gets a
# tombstone back presented a used credential — revoke that grant. There is
# no moment where the credential is gone but not yet marked used.
_TOMBSTONE_KEY = "consumed_by_grant"


async def _consume(prefix: str, credential: str, grant_id: str) -> dict[str, Any] | None:
    """Consume a single-use credential. Returns its record on first use; on
    reuse revokes the grant the first use created and returns None; None
    too for an unknown or expired credential."""
    tombstone = json.dumps({_TOMBSTONE_KEY: grant_id})
    raw = await session_store.kv_swap_if_exists(f"{prefix}{credential}", tombstone)
    if raw is None:
        return None
    record = json.loads(raw)
    if _TOMBSTONE_KEY in record:
        await _revoke_grant(record[_TOMBSTONE_KEY])
        return None
    return record


async def _grant_authorization_code(
    form: Any, client_id: str, client: dict[str, Any]
) -> Response:
    code = str(form.get("code", ""))
    grant_id = secrets.token_urlsafe(16)
    # RFC 6749 §4.1.2: a code presented twice means it leaked — `_consume`
    # revokes the grant its first redemption created.
    grant = await _consume(_CODE_PREFIX, code, grant_id) if code else None
    if grant is None:
        return _oauth_error("invalid_grant", "Invalid or expired code")
    if grant["client_id"] != client_id or grant["redirect_uri"] != form.get("redirect_uri"):
        return _oauth_error("invalid_grant", "Code was issued to another client")
    if not _pkce_matches(str(form.get("code_verifier", "")), grant["code_challenge"]):
        return _oauth_error("invalid_grant", "PKCE verification failed")
    chat_id = int(grant["chat_id"])
    if await database.get_user_status(chat_id) != "approved":
        return _oauth_error("invalid_grant", "Account is not active")
    tokens = await _issue_tokens(chat_id, client_id, grant_id)
    if not await _bind_tokens_to_grant(grant_id, chat_id, client_id, tokens):
        return _oauth_error("invalid_grant", "Authorization code was reused")
    await _touch_client(client_id, client)
    return _token_response(tokens)


async def _grant_refresh_token(form: Any, client_id: str, client: dict[str, Any]) -> Response:
    refresh = str(form.get("refresh_token", ""))
    if not refresh:
        return _oauth_error("invalid_grant", "Invalid or expired refresh token")
    # Validate before consuming: a refresh token presented by the wrong client
    # must not be burned out from under its real owner.
    peeked_raw = await session_store.kv_get(f"{_REFRESH_PREFIX}{refresh}")
    if peeked_raw is None:
        return _oauth_error("invalid_grant", "Invalid or expired refresh token")
    peeked = json.loads(peeked_raw)
    # Every record a refresh token ever holds (live or tombstone) names the
    # same grant, so the peek's grant id is the one to tombstone with.
    peeked_grant = peeked.get("grant_id") or peeked.get(_TOMBSTONE_KEY)
    if "client_id" in peeked and peeked["client_id"] != client_id:
        return _oauth_error("invalid_grant", "Invalid or expired refresh token")
    # RFC 9700 §4.14.2: an already-rotated refresh token came back, so one of
    # its two holders is not the client — `_consume` revokes the whole grant.
    grant = await _consume(_REFRESH_PREFIX, refresh, peeked_grant)
    if grant is None:
        return _oauth_error("invalid_grant", "Invalid or expired refresh token")
    chat_id = int(grant["chat_id"])
    grant_id = grant["grant_id"]
    if await _grant_revoked(grant_id):
        return _oauth_error("invalid_grant", "Access was revoked")
    # Dashboard revocation is authoritative: once the linked access token is
    # revoked (not merely expired), its refresh token must not mint a
    # replacement.
    if not await mcp_tokens.mcp_token_exists(grant["access_token_id"]):
        return _oauth_error("invalid_grant", "Access was revoked")
    if await database.get_user_status(chat_id) != "approved":
        return _oauth_error("invalid_grant", "Account is not active")
    # Issue first, then revoke: a failure in between leaves the client with
    # a working new pair instead of locking it out with nothing.
    tokens = await _issue_tokens(chat_id, client_id, grant_id)
    bound = await _bind_tokens_to_grant(grant_id, chat_id, client_id, tokens)
    # The old access token goes either way: replaced on success, and on a lost
    # race a concurrent revocation may have read the new id instead of it.
    await mcp_tokens.revoke_mcp_token(chat_id, grant["access_token_id"])
    if not bound:
        return _oauth_error("invalid_grant", "Access was revoked")
    await _touch_client(client_id, client)
    return _token_response(tokens)


@oauth_router.post("/api/oauth/token")
async def token(request: Request) -> Response:
    rate_limit.enforce(f"oauth_token:{resolve_client_key(request)}", max_requests=30)
    form = await request.form()
    client_id, client_secret = _client_credentials(request, form)
    client = await _get_client(client_id)
    if client is None:
        return _oauth_error("invalid_client", "Unknown client", 401)
    expected_secret = client.get("client_secret_hash")
    if expected_secret is not None and (
        client_secret is None or not hmac.compare_digest(_hash(client_secret), expected_secret)
    ):
        return _oauth_error("invalid_client", "Client authentication failed", 401)

    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        return await _grant_authorization_code(form, client_id, client)
    if grant_type == "refresh_token":
        return await _grant_refresh_token(form, client_id, client)
    return _oauth_error("unsupported_grant_type", "Use authorization_code or refresh_token")
