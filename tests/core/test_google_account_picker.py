"""fork-local (2026-12-24): signing in always shows Google's account picker.

One Google client serves a connector per account, and a server uses whichever
account signs in, so the person has to be asked which one every time.

Retiring this at a sync to upstream v2.6.0 or later: upstream has the same thing
as a setting, off by default. In the sync, drop the fork's line in core/server.py
and set WORKSPACE_MCP_OAUTH_PROXY_GOOGLE_PROMPT to "select_account consent" in this
test and in every deployed service's settings. Until the line goes, upstream's
own prompt test fails on the duplicate argument, which is the reminder.
"""

import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from fastmcp import FastMCP
from starlette.testclient import TestClient

import core.server as server_module

BASE_URL = "https://workspace-mcp.example.test"
CLIENT_CALLBACK = "https://client.example.test/callback"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "openid",
]


def test_sign_in_sends_google_the_account_picker_and_consent(monkeypatch):
    """Walk a client from registration to the redirect to Google."""
    monkeypatch.setenv("WORKSPACE_MCP_OAUTH_PROXY_STORAGE_BACKEND", "memory")
    monkeypatch.delenv("WORKSPACE_MCP_OAUTH_PROXY_VALKEY_HOST", raising=False)
    monkeypatch.delenv("WORKSPACE_MCP_ALLOWED_CLIENT_REDIRECT_URIS", raising=False)
    monkeypatch.setattr(server_module, "get_transport_mode", lambda: "streamable-http")
    monkeypatch.setattr(server_module, "get_current_scopes", lambda: SCOPES)
    monkeypatch.setattr(server_module, "set_auth_provider", lambda provider: None)
    # configure_server_for_http() assigns these; monkeypatch puts them back.
    for owner, name in (
        (server_module, "_auth_provider"),
        (server_module, "_oauth_client_storage"),
        (server_module.server, "auth"),
    ):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    monkeypatch.setattr(
        "auth.oauth_config.get_oauth_config",
        lambda: SimpleNamespace(
            is_oauth21_enabled=lambda: True,
            is_configured=lambda: True,
            is_public_client=lambda: False,
            is_external_oauth21_provider=lambda: False,
            client_id="google-client-id",
            client_secret="google-client-secret",
            get_oauth_base_url=lambda: BASE_URL,
            redirect_path="/oauth2callback",
        ),
    )
    server_module.configure_server_for_http()

    app = FastMCP("test", auth=server_module.server.auth).http_app()
    browser = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    client_id = browser.post(
        "/register",
        json={
            "redirect_uris": [CLIENT_CALLBACK],
            "token_endpoint_auth_method": "none",
        },
    ).json()["client_id"]
    consent_url = browser.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": CLIENT_CALLBACK,
            "response_type": "code",
            "state": "client-state",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
        },
    ).headers["location"]
    page = browser.get(consent_url)
    form = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]+)"', page.text))
    approved = browser.post(
        urlparse(consent_url).path, data=form | {"action": "approve"}
    )

    google = urlparse(approved.headers["location"])
    sent = {name: values[0] for name, values in parse_qs(google.query).items()}
    assert google.netloc == "accounts.google.com"
    assert sent.pop("state") and sent.pop("code_challenge")
    assert sent == {
        "prompt": "select_account consent",
        "access_type": "offline",
        "response_type": "code",
        "client_id": "google-client-id",
        "redirect_uri": f"{BASE_URL}/oauth2callback",
        "scope": " ".join(SCOPES),
        "code_challenge_method": "S256",
    }
