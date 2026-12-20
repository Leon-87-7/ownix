from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

CHAT_ID = 8632
OTHER_CHAT_ID = 9999
API = "https://api.example.test"
DASH = "https://app.example.test"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_file = tmp_path / "mcp-oauth.db"
    monkeypatch.setattr("src.config.settings.DB_PATH", str(db_file))
    monkeypatch.setattr("src.database.settings.DB_PATH", str(db_file))
    monkeypatch.setattr("src.config.settings.SESSION_BACKEND", "memory")
    monkeypatch.setattr("src.config.settings.WEBHOOK_URL", API)
    monkeypatch.setattr("src.config.settings.DASHBOARD_URL", DASH)
    from src import database
    from src.api.mcp_auth import mcp_auth_router
    from src.api.mcp_oauth import oauth_router
    from src.auth import session as session_store
    from src.auth.middleware import SessionMiddleware
    from src.intake import rate_limit

    session_store._memory.clear()
    rate_limit.reset()
    asyncio.run(database.init_db())
    asyncio.run(database.set_user_status(CHAT_ID, "approved"))
    asyncio.run(database.set_user_status(OTHER_CHAT_ID, "approved"))
    app = FastAPI()
    app.add_middleware(SessionMiddleware)
    app.include_router(mcp_auth_router)
    app.include_router(oauth_router)
    return TestClient(app, follow_redirects=False)


def login(client: TestClient, chat_id: int = CHAT_ID, **extra: str) -> None:
    from src.auth import session as session_store

    client.cookies.set("vig_session", asyncio.run(session_store.mint({"id": chat_id, **extra})))


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(client: TestClient, **extra: object) -> dict:
    response = client.post(
        "/api/oauth/register",
        json={"client_name": "Claude", "redirect_uris": [REDIRECT], **extra},
    )
    assert response.status_code == 201
    return response.json()


def authorize_params(client_id: str, challenge: str, **extra: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "scope": "offline_access",
        **extra,
    }


def consent_ticket(page: str) -> str:
    match = re.search(r'name="ticket" value="([^"]+)"', page)
    assert match, page
    return match.group(1)


def get_code(client: TestClient, client_id: str, challenge: str) -> str:
    login(client)
    page = client.get("/api/oauth/authorize", params=authorize_params(client_id, challenge))
    assert page.status_code == 200
    approved = client.post(
        "/api/oauth/authorize", data={"ticket": consent_ticket(page.text), "decision": "approve"}
    )
    assert approved.status_code == 302
    query = parse_qs(urlparse(approved.headers["location"]).query)
    assert query["state"] == ["xyz"]
    client.cookies.clear()
    return query["code"][0]


def exchange(client: TestClient, client_id: str, code: str, verifier: str):
    return client.post(
        "/api/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )


def test_discovery_and_www_authenticate(client: TestClient) -> None:
    unauth = client.get("/api/mcp/ping")
    assert unauth.status_code == 401
    assert "resource_metadata=" in unauth.headers["www-authenticate"]
    resource = client.get("/.well-known/oauth-protected-resource/api/mcp/").json()
    assert resource["resource"] == f"{API}/api/mcp/"
    assert resource["authorization_servers"] == [API]
    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == API
    assert server["authorization_endpoint"] == f"{DASH}/api/oauth/authorize"
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert "offline_access" in server["scopes_supported"]


def test_full_flow_issues_working_mcp_token(client: TestClient) -> None:
    registered = register(client)
    verifier, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    response = exchange(client, registered["client_id"], code, verifier)
    assert response.status_code == 200
    tokens = response.json()
    assert tokens["token_type"] == "Bearer" and tokens["refresh_token"]
    ping = client.get("/api/mcp/ping", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert ping.json() == {"chat_id": CHAT_ID}
    # Codes are single use.
    assert exchange(client, registered["client_id"], code, verifier).status_code == 400


def test_wrong_pkce_verifier_rejected(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    wrong_verifier, _ = pkce()
    response = exchange(client, registered["client_id"], code, wrong_verifier)
    assert response.json()["error"] == "invalid_grant"


def test_refresh_rotates_and_revocation_is_authoritative(client: TestClient) -> None:
    from src.auth import mcp_tokens

    registered = register(client)
    verifier, challenge = pkce()
    tokens = exchange(client, registered["client_id"], get_code(client, registered["client_id"], challenge), verifier).json()

    def refresh(token: str):
        return client.post(
            "/api/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": token, "client_id": registered["client_id"]},
        )

    rotated = refresh(tokens["refresh_token"])
    assert rotated.status_code == 200
    new = rotated.json()
    old_ping = client.get("/api/mcp/ping", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert old_ping.status_code == 401
    assert refresh(tokens["refresh_token"]).status_code == 400  # single use

    asyncio.run(mcp_tokens.revoke_mcp_token(CHAT_ID, mcp_tokens.mcp_token_id(new["access_token"])))
    assert refresh(new["refresh_token"]).json()["error"] == "invalid_grant"


def test_unregistered_redirect_never_redirects(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    login(client)
    params = authorize_params(registered["client_id"], challenge, redirect_uri="https://evil.example/cb")
    response = client.get("/api/oauth/authorize", params=params)
    assert response.status_code == 400
    assert "location" not in response.headers


def test_signed_out_user_sees_sign_in_page(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    response = client.get("/api/oauth/authorize", params=authorize_params(registered["client_id"], challenge))
    assert response.status_code == 200
    assert "Sign in to Ownix" in response.text
    assert 'name="ticket"' not in response.text


def test_viewer_session_cannot_authorize(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    login(client, source="viewer_login")
    response = client.get("/api/oauth/authorize", params=authorize_params(registered["client_id"], challenge))
    assert 'name="ticket"' not in response.text


def test_consent_ticket_bound_to_session(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    login(client)
    page = client.get("/api/oauth/authorize", params=authorize_params(registered["client_id"], challenge))
    ticket = consent_ticket(page.text)
    client.cookies.clear()
    login(client, chat_id=OTHER_CHAT_ID)
    response = client.post("/api/oauth/authorize", data={"ticket": ticket, "decision": "approve"})
    assert response.status_code == 403


def test_deny_redirects_with_access_denied(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    login(client)
    page = client.get("/api/oauth/authorize", params=authorize_params(registered["client_id"], challenge))
    response = client.post("/api/oauth/authorize", data={"ticket": consent_ticket(page.text), "decision": "deny"})
    assert parse_qs(urlparse(response.headers["location"]).query)["error"] == ["access_denied"]


def test_confidential_client_requires_secret(client: TestClient) -> None:
    registered = register(client, token_endpoint_auth_method="client_secret_basic")
    assert registered["client_secret"]
    verifier, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    assert exchange(client, registered["client_id"], code, verifier).status_code == 401
    code = get_code(client, registered["client_id"], challenge)
    basic = base64.b64encode(f"{registered['client_id']}:{registered['client_secret']}".encode()).decode()
    response = client.post(
        "/api/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier},
    )
    assert response.status_code == 200


def test_register_rejects_non_https_redirects(client: TestClient) -> None:
    response = client.post("/api/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]})
    assert response.status_code == 400


def refresh_with(client: TestClient, client_id: str, token: str):
    return client.post(
        "/api/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id},
    )


def full_grant(client: TestClient) -> tuple[dict, dict]:
    registered = register(client)
    verifier, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    tokens = exchange(client, registered["client_id"], code, verifier).json()
    return registered, tokens


def test_signed_out_continue_link_targets_dashboard_host(client: TestClient) -> None:
    registered = register(client)
    _, challenge = pkce()
    response = client.get("/api/oauth/authorize", params=authorize_params(registered["client_id"], challenge))
    match = re.search(r'<a class="btn primary" href="([^"]+)"', response.text)
    assert match, response.text
    continue_url = urlparse(match.group(1).replace("&amp;", "&"))
    assert f"{continue_url.scheme}://{continue_url.netloc}" == DASH
    assert continue_url.path == "/api/oauth/authorize"
    assert parse_qs(continue_url.query)["client_id"] == [registered["client_id"]]


@pytest.mark.parametrize(
    "uri",
    ["https://evil.example/cb", "https://claude.ai.evil.example/cb", "https://evilclaude.ai/cb"],
)
def test_register_rejects_redirect_hosts_outside_allowlist(client: TestClient, uri: str) -> None:
    response = client.post("/api/oauth/register", json={"redirect_uris": [uri]})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "uri", ["https://claude.com/api/mcp/auth_callback", "http://localhost:3334/cb", "http://127.0.0.1/cb"]
)
def test_register_accepts_allowlisted_and_loopback_redirects(client: TestClient, uri: str) -> None:
    response = client.post("/api/oauth/register", json={"redirect_uris": [uri]})
    assert response.status_code == 201


def test_registered_client_record_expires(client: TestClient) -> None:
    from src.api import mcp_oauth
    from src.auth import session as session_store

    registered = register(client)
    _, expires_at = session_store._memory[f"oauth_client:{registered['client_id']}"]
    assert expires_at is not None
    assert mcp_oauth.CLIENT_TTL_SECONDS == mcp_oauth.REFRESH_TTL_SECONDS


def test_access_token_expires_but_refresh_still_works(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as time_module

    from src.api import mcp_oauth

    registered, tokens = full_grant(client)
    assert tokens["expires_in"] == mcp_oauth.ACCESS_TTL_SECONDS
    real_time = time_module.time
    monkeypatch.setattr(
        "src.auth.bearer_token_store.time.time", lambda: real_time() + mcp_oauth.ACCESS_TTL_SECONDS + 1
    )
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert client.get("/api/mcp/ping", headers=auth).status_code == 401
    rotated = refresh_with(client, registered["client_id"], tokens["refresh_token"])
    assert rotated.status_code == 200
    monkeypatch.setattr("src.auth.bearer_token_store.time.time", real_time)
    new_auth = {"Authorization": f"Bearer {rotated.json()['access_token']}"}
    assert client.get("/api/mcp/ping", headers=new_auth).json() == {"chat_id": CHAT_ID}


def test_expired_access_token_is_still_listed_for_revocation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as time_module

    from src.api import mcp_oauth
    from src.auth import mcp_tokens

    _, tokens = full_grant(client)
    real_time = time_module.time
    monkeypatch.setattr(
        "src.auth.bearer_token_store.time.time", lambda: real_time() + mcp_oauth.ACCESS_TTL_SECONDS + 1
    )
    listed = asyncio.run(mcp_tokens.list_mcp_tokens(CHAT_ID))
    assert [t["id"] for t in listed] == [mcp_tokens.mcp_token_id(tokens["access_token"])]
    assert listed[0]["expires_at"] is not None


def test_code_reuse_revokes_issued_tokens(client: TestClient) -> None:
    registered = register(client)
    verifier, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    tokens = exchange(client, registered["client_id"], code, verifier).json()
    assert exchange(client, registered["client_id"], code, verifier).status_code == 400
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert client.get("/api/mcp/ping", headers=auth).status_code == 401
    refreshed = refresh_with(client, registered["client_id"], tokens["refresh_token"])
    assert refreshed.json()["error"] == "invalid_grant"


def test_refresh_by_wrong_client_does_not_burn_token(client: TestClient) -> None:
    registered, tokens = full_grant(client)
    other = register(client)
    wrong = refresh_with(client, other["client_id"], tokens["refresh_token"])
    assert wrong.json()["error"] == "invalid_grant"
    assert refresh_with(client, registered["client_id"], tokens["refresh_token"]).status_code == 200


def test_basic_auth_credentials_are_form_decoded(client: TestClient) -> None:
    from urllib.parse import quote_plus

    from src.api import mcp_oauth

    registered = register(client, token_endpoint_auth_method="client_secret_basic")
    verifier, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    # Pretend the server-issued secret contains characters that form-encoding
    # changes, and check the token endpoint decodes them back.
    secret = "a b+c"
    import json as json_module

    from src.auth import session as session_store

    key = f"oauth_client:{registered['client_id']}"
    record = json_module.loads(session_store._memory[key][0])
    record["client_secret_hash"] = mcp_oauth._hash(secret)
    session_store._memory[key] = (json_module.dumps(record), session_store._memory[key][1])
    basic = base64.b64encode(f"{quote_plus(registered['client_id'])}:{quote_plus(secret)}".encode()).decode()
    response = client.post(
        "/api/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier},
    )
    assert response.status_code == 200


def test_resource_metadata_matches_slashless_url(client: TestClient) -> None:
    unauth = client.get("/api/mcp")
    assert unauth.status_code == 401
    header = unauth.headers["www-authenticate"]
    assert header.endswith('oauth-protected-resource/api/mcp"')
    resource = client.get("/.well-known/oauth-protected-resource/api/mcp").json()
    assert resource["resource"] == f"{API}/api/mcp"
    slashed = client.get("/api/mcp/ping").headers["www-authenticate"]
    assert slashed.endswith('oauth-protected-resource/api/mcp/"')


def test_consent_page_escapes_client_name(client: TestClient) -> None:
    registered = register(client, client_name='<script>alert(1)</script>"x')
    _, challenge = pkce()
    login(client)
    page = client.get("/api/oauth/authorize", params=authorize_params(registered["client_id"], challenge))
    assert "<script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;&quot;x" in page.text


def test_code_reuse_after_refresh_revokes_current_access_token(client: TestClient) -> None:
    registered = register(client)
    verifier, challenge = pkce()
    code = get_code(client, registered["client_id"], challenge)
    tokens = exchange(client, registered["client_id"], code, verifier).json()
    rotated = refresh_with(client, registered["client_id"], tokens["refresh_token"]).json()
    assert exchange(client, registered["client_id"], code, verifier).status_code == 400
    auth = {"Authorization": f"Bearer {rotated['access_token']}"}
    assert client.get("/api/mcp/ping", headers=auth).status_code == 401
    assert refresh_with(client, registered["client_id"], rotated["refresh_token"]).status_code == 400


def test_refresh_replay_revokes_attackers_rotated_tokens(client: TestClient) -> None:
    registered, tokens = full_grant(client)
    # The thief redeems the leaked refresh token first...
    stolen = refresh_with(client, registered["client_id"], tokens["refresh_token"]).json()
    # ...then the real client presents the same (now consumed) token.
    replay = refresh_with(client, registered["client_id"], tokens["refresh_token"])
    assert replay.json()["error"] == "invalid_grant"
    auth = {"Authorization": f"Bearer {stolen['access_token']}"}
    assert client.get("/api/mcp/ping", headers=auth).status_code == 401
    assert refresh_with(client, registered["client_id"], stolen["refresh_token"]).status_code == 400


def test_replay_racing_a_rotation_cannot_be_overwritten(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force the interleaving Codex reported: the replay's revocation lands
    after the rotation's checks but before it binds the new token."""
    from src.api import mcp_oauth

    registered, tokens = full_grant(client)
    original_issue = mcp_oauth._issue_tokens
    state: dict[str, str] = {}

    async def issue_then_revoke(chat_id: int, client_id: str, grant_id: str):
        issued = await original_issue(chat_id, client_id, grant_id)
        if not state:
            state["grant_id"] = grant_id
            await mcp_oauth._revoke_grant(grant_id)
        return issued

    monkeypatch.setattr(mcp_oauth, "_issue_tokens", issue_then_revoke)
    # Code exchange already ran; only the refresh below goes through the hook.
    response = refresh_with(client, registered["client_id"], tokens["refresh_token"])
    assert response.json()["error"] == "invalid_grant"
    old_auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert client.get("/api/mcp/ping", headers=old_auth).status_code == 401
    assert asyncio.run(mcp_oauth._grant_revoked(state["grant_id"]))
    from src.auth import mcp_tokens

    # Neither the old nor the freshly issued access token survives.
    assert asyncio.run(mcp_tokens.list_mcp_tokens(CHAT_ID)) == []


def test_dashboard_revoke_racing_a_refresh_leaves_nothing_authorized(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex's interleaving: the dashboard revokes the connector token after a
    refresh has passed its checks but before it binds the replacement."""
    from src.api import mcp_oauth
    from src.auth import mcp_tokens

    registered, tokens = full_grant(client)
    old_id = mcp_tokens.mcp_token_id(tokens["access_token"])
    original_issue = mcp_oauth._issue_tokens
    fired: list[bool] = []

    async def issue_then_dashboard_revoke(chat_id: int, client_id: str, grant_id: str):
        issued = await original_issue(chat_id, client_id, grant_id)
        if not fired:
            fired.append(True)
            # What DELETE /api/mcp/tokens/{id} runs (route covered below).
            assert await mcp_oauth.revoke_token_and_grant(chat_id, old_id)
        return issued

    monkeypatch.setattr(mcp_oauth, "_issue_tokens", issue_then_dashboard_revoke)
    response = refresh_with(client, registered["client_id"], tokens["refresh_token"])
    assert response.json()["error"] == "invalid_grant"
    assert asyncio.run(mcp_tokens.list_mcp_tokens(CHAT_ID)) == []


def test_dashboard_revoke_of_connector_token_kills_refresh(client: TestClient) -> None:
    from src.auth import mcp_tokens

    registered, tokens = full_grant(client)
    login(client)
    token_id = mcp_tokens.mcp_token_id(tokens["access_token"])
    assert client.delete(f"/api/mcp/tokens/{token_id}").status_code == 204
    assert client.delete(f"/api/mcp/tokens/{token_id}").status_code == 404
    client.cookies.clear()
    assert refresh_with(client, registered["client_id"], tokens["refresh_token"]).status_code == 400


def test_replay_during_rotation_is_detected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex's interleaving: a replay arrives after the first request consumed
    the refresh token but before rotation finished. The consumed record is a
    tombstone from the instant of consumption, so the replay is detected and
    the in-flight rotation ends up revoked."""
    from src.api import mcp_oauth

    registered, tokens = full_grant(client)
    original_issue = mcp_oauth._issue_tokens
    replay_results: list[object] = []

    async def issue_with_concurrent_replay(chat_id: int, client_id: str, grant_id: str):
        if not replay_results:
            # What a concurrent replay request runs at this moment.
            replay_results.append(
                await mcp_oauth._consume(mcp_oauth._REFRESH_PREFIX, tokens["refresh_token"], grant_id)
            )
        return await original_issue(chat_id, client_id, grant_id)

    monkeypatch.setattr(mcp_oauth, "_issue_tokens", issue_with_concurrent_replay)
    response = refresh_with(client, registered["client_id"], tokens["refresh_token"])
    assert replay_results == [None]
    assert response.json()["error"] == "invalid_grant"
    from src.auth import mcp_tokens

    assert asyncio.run(mcp_tokens.list_mcp_tokens(CHAT_ID)) == []


def test_kv_swap_if_exists_keeps_ttl_and_skips_missing(client: TestClient) -> None:
    from src.auth import session as session_store

    asyncio.run(session_store.kv_set("k", "old", ex=60))
    assert asyncio.run(session_store.kv_swap_if_exists("k", "new")) == "old"
    value, expires_at = session_store._memory["k"]
    assert value == "new" and expires_at is not None
    assert asyncio.run(session_store.kv_swap_if_exists("missing", "x")) is None
    assert "missing" not in session_store._memory
