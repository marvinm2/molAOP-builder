"""
Login through the real authlib client, with only the HTTP layer replaced.

The provider answers come from a fake transport, so redirects, state, the token
request and the ID token checks are all authlib's own. An authlib upgrade that
breaks or loosens a login shows up here.
"""
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from authlib.integrations.flask_client import OAuth
from joserfc import jwt
from joserfc.jwk import RSAKey

from app import app
from src.blueprints import auth

ISSUER = "https://idp.example.org"


def _response(request, payload, status=200):
    response = requests.Response()
    response.status_code = status
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode()
    response.url = request.url
    response.request = request
    return response


@pytest.fixture
def fake_http(monkeypatch):
    """Map of URL (without query) to JSON payload; any other URL fails the test."""
    routes = {}

    def send(self, request, **kwargs):
        url = request.url.split("?")[0]
        assert url in routes, f"unexpected request to {url}"
        payload = routes[url]
        return _response(request, payload() if callable(payload) else payload)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return routes


def _start_login(client, provider):
    """Follow /login/<provider> and return the query the provider would receive."""
    response = client.get(f"/login/{provider}")
    assert response.status_code == 302
    return {k: v[0] for k, v in parse_qs(urlparse(response.headers["Location"]).query).items()}


def _session_user(client):
    with client.session_transaction() as sess:
        return sess.get("user")


@pytest.fixture
def github(fake_http, monkeypatch):
    oauth = OAuth(app)
    monkeypatch.setitem(auth.provider_clients, "github", oauth.register(
        name="github",
        client_id="dummy",
        client_secret="dummy",
        access_token_url="https://github.com/login/oauth/access_token",
        authorize_url="https://github.com/login/oauth/authorize",
        api_base_url="https://api.github.com/",
        client_kwargs={"scope": "user:email"},
    ))
    fake_http["https://github.com/login/oauth/access_token"] = {
        "access_token": "token", "token_type": "bearer", "scope": "user:email",
    }
    fake_http["https://api.github.com/user"] = {"login": "octocat"}
    fake_http["https://api.github.com/user/emails"] = [{"email": "octocat@example.org"}]


def test_github_login(client, github):
    query = _start_login(client, "github")
    client.get(f"/callback/github?code=abc&state={query['state']}")
    assert _session_user(client) == {
        "username": "github:octocat", "email": "octocat@example.org", "provider": "github",
    }


def test_github_login_rejects_a_foreign_state(client, github):
    _start_login(client, "github")
    client.get("/callback/github?code=abc&state=not-ours")
    assert _session_user(client) is None


@pytest.fixture
def orcid(fake_http, monkeypatch):
    """An OIDC provider. The returned dict changes the next ID token."""
    key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
    token = {"key": key, "claims": {}}
    oauth = OAuth(app)
    monkeypatch.setitem(auth.provider_clients, "orcid", oauth.register(
        name="orcid",
        client_id="client-1",
        client_secret="dummy",
        server_metadata_url=f"{ISSUER}/.well-known/openid-configuration",
        client_kwargs={"scope": "openid"},
    ))

    def token_response():
        now = int(time.time())
        claims = {
            "iss": ISSUER, "aud": "client-1", "sub": "0000-0001-2345-6789",
            "iat": now, "exp": now + 300, **token["claims"],
        }
        return {
            "access_token": "token", "token_type": "bearer",
            "id_token": jwt.encode({"alg": "RS256", "kid": "k1"}, claims, token["key"]),
        }

    fake_http[f"{ISSUER}/.well-known/openid-configuration"] = {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "jwks_uri": f"{ISSUER}/jwks",
        "id_token_signing_alg_values_supported": ["RS256"],
    }
    fake_http[f"{ISSUER}/jwks"] = {"keys": [key.as_dict(private=False)]}
    fake_http[f"{ISSUER}/token"] = token_response
    return token


def test_oidc_login(client, orcid):
    query = _start_login(client, "orcid")
    orcid["claims"]["nonce"] = query["nonce"]
    client.get(f"/callback/orcid?code=abc&state={query['state']}")
    assert _session_user(client)["username"] == "orcid:0000-0001-2345-6789"


@pytest.mark.parametrize("claims", [
    {"nonce": "another-login"},
    {"aud": "another-client"},
    {"iss": "https://elsewhere.example.org"},
    {"exp": 1},
])
def test_oidc_login_rejects_wrong_claims(client, orcid, claims):
    query = _start_login(client, "orcid")
    orcid["claims"].update({"nonce": query["nonce"], **claims})
    client.get(f"/callback/orcid?code=abc&state={query['state']}")
    assert _session_user(client) is None


def test_oidc_login_rejects_a_foreign_signature(client, orcid):
    query = _start_login(client, "orcid")
    orcid["claims"]["nonce"] = query["nonce"]
    orcid["key"] = RSAKey.generate_key(2048, parameters={"kid": "k1"})
    client.get(f"/callback/orcid?code=abc&state={query['state']}")
    assert _session_user(client) is None
