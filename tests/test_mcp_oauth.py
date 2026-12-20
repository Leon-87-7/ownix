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
