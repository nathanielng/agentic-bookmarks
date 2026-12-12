"""Cloud sign-in (PLAN06 phase 3). Tokens are signed with a throwaway key standing in for Cognito's."""

import base64
import hashlib
import io
import json
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from bmk.api import create_app
from bmk.auth import LOGIN_COOKIE, PUBLIC_PATHS, SESSION_COOKIE, Auth, AuthError
from bmk.config import Config
from bmk.sync.store import DirStore

ISSUER = "https://cognito-idp.ap-southeast-1.amazonaws.com/ap-southeast-1_Pool"
ORIGIN = "https://bookmarks.example.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(key=KEY, **changes) -> str:
    claims = {
        "iss": ISSUER, "aud": "client123", "sub": "user-1", "email": "owner@example.com", "email_verified": True,
        "token_use": "id", "iat": int(time.time()), "exp": int(time.time()) + 3600,
    } | changes  # fmt: skip
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256")


@pytest.fixture
def config(tmp_path):
    config = Config()
    config.db_path = tmp_path / "library.db"
    config.mode, config.cloud_token, config.auth, config.enrich = "cloud", "cloud-secret", "cognito", False
    config.allowed_hosts = ["bookmarks.example.com"]
    config.public_url, config.cognito_domain = ORIGIN, "bmk-test.auth.ap-southeast-1.amazoncognito.com"
    config.cognito_user_pool_id, config.cognito_client_id = "ap-southeast-1_Pool", "client123"
    config.auth_user = "Owner@example.com"
    return config


class Cognito:
    """The token endpoint: hands out `token` for a code, remembering what it was asked."""

    def __init__(self):
        self.token, self.calls = "", []

    def exchange(self, code, verifier):
        self.calls.append((code, verifier))
        if code != "good-code":
            raise AuthError("bad code")
        return self.token


@pytest.fixture
def cognito():
    return Cognito()


@pytest.fixture
def web(config, cognito, tmp_path):
    auth = Auth(config, signing_key=lambda _: KEY.public_key(), exchange=cognito.exchange)
    app = create_app(config, store=DirStore(tmp_path / "store"), auth=auth)
    yield TestClient(app, base_url=ORIGIN, follow_redirects=False)
    app.state.replica.close()


def with_session(web, value):
    web.cookies.set(SESSION_COOKIE, value)
    return web


def start(web) -> dict:
    """Follow /auth/login; returns what Cognito would be asked."""
    response = web.get("/auth/login")
    assert response.status_code == 302
    url = urlsplit(response.headers["location"])
    assert (url.netloc, url.path) == ("bmk-test.auth.ap-southeast-1.amazoncognito.com", "/oauth2/authorize")
    return {k: v[0] for k, v in parse_qs(url.query).items()}


def assert_locked_out(web):
    """Every route but the sign-in pages refuses, and none gives data."""
    paths = [("GET", "/"), ("GET", "/static/app.js"), ("GET", "/static/index.html"), ("GET", "/openapi.json"), ("GET", "/nope")]
    for route in (r for r in web.app.routes if isinstance(r, APIRoute) and r.path not in PUBLIC_PATHS):
        path = route.path.replace("{action}", "pause")
        for name in ("{bookmark_id}", "{run_id}", "{category_id}", "{changeset_id}", "{item_id}", "{merge_id}", "{job_id}"):
            path = path.replace(name, "1")
        paths += [(method, path) for method in route.methods]
    for method, path in paths:
        response = web.request(method, path, headers={"X-BMK-Token": "cloud-secret"})
        assert response.status_code in (302, 401), (method, path, response.status_code)
        if response.status_code == 302:
            assert response.headers["location"] == "/auth/login"
        assert "cloud-secret" not in response.text


def test_nothing_answers_without_a_session(web):
    assert_locked_out(web)
    assert web.get("/api/meta").status_code == 401
    assert web.get("/api/export?format=csv", headers={"Accept": "text/html,*/*"}).status_code == 302  # a link click


@pytest.mark.parametrize("bad", [
    {"exp": int(time.time()) - 60}, {"iss": "https://cognito-idp.ap-southeast-1.amazonaws.com/ap-southeast-1_Other"},
    {"aud": "someone-else"}, {"token_use": "access"}, {"exp": None}, {"sub": "user-2", "email": "other@example.com"},
    {"email_verified": False}, {"key": OTHER_KEY},
], ids=["expired", "issuer", "audience", "access-token", "no-expiry", "other-user", "unverified", "signature"])  # fmt: skip
def test_bad_tokens_are_refused(web, bad):
    assert_locked_out(with_session(web, token(**bad)))


@pytest.mark.parametrize("junk", ["nonsense", jwt.encode({"sub": "user-1"}, "k" * 32, algorithm="HS256"),
                                  jwt.encode({"sub": "user-1"}, None, algorithm="none")])  # fmt: skip
def test_unsigned_and_junk_tokens_are_refused(web, junk):
    assert with_session(web, junk).get("/api/meta").status_code == 401


def test_a_good_session(web):
    with_session(web, token())
    page = web.get("/")
    assert page.status_code == 200 and "cloud-secret" in page.text and 'name="bmk-auth" content="on"' in page.text
    assert page.headers["cache-control"] == "no-store" and "frame-ancestors" in page.headers["content-security-policy"]
    assert web.get("/static/app.js").status_code == 200
    assert web.get("/api/meta").status_code == 200
    assert web.post("/api/bookmarks", json={"url": "https://example.com"}).status_code == 403  # still needs the token


def test_the_user_can_be_named_by_sub(config):
    config.auth_user = "user-1"
    auth = Auth(config, signing_key=lambda _: KEY.public_key())
    assert auth.permitted(auth.verify(token(email=None)))
    assert not auth.permitted(auth.verify(token(sub="user-2")))


def test_signing_in_and_out(web, cognito):
    asked = start(web)
    assert asked["redirect_uri"] == f"{ORIGIN}/auth/callback" and asked["response_type"] == "code"
    cognito.token = token(nonce=asked["nonce"])

    done = web.get(f"/auth/callback?code=good-code&state={asked['state']}")
    assert done.status_code == 302 and done.headers["location"] == "/"
    cookie = next(c for c in done.headers.get_list("set-cookie") if c.startswith(SESSION_COOKIE))
    for flag in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=3600"):
        assert flag in cookie
    code, verifier = cognito.calls[0]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == asked["code_challenge"]
    assert web.get("/api/meta").status_code == 200

    out = web.get("/auth/logout")
    assert urlsplit(out.headers["location"]).path == "/logout" and "signed-out" in out.headers["location"]
    assert web.get("/api/meta").status_code == 401
    assert web.get("/auth/signed-out").status_code == 200


def test_sign_ins_that_fail(web, cognito):
    def finish(code="good-code", state=None, **claims):
        asked = start(web)
        cognito.token = token(**({"nonce": asked["nonce"]} | claims))
        response = web.get(f"/auth/callback?code={code}&state={state or asked['state']}")
        assert response.status_code == 403 and SESSION_COOKIE not in response.headers.get("set-cookie", "")
        return response.text

    assert "didn&#x27;t complete" in finish(state="forged")
    assert "failed" in finish(code="bad-code")
    assert "failed" in finish(nonce="replayed")
    assert "Not permitted" in finish(sub="user-2", email="other@example.com")
    web.cookies.delete(LOGIN_COOKIE)
    assert web.get("/auth/callback?code=good-code&state=x").status_code == 403  # no sign-in was started
    assert web.get("/api/meta").status_code == 401


def test_cloud_mode_needs_sign_in_settings(config, tmp_path):
    store = DirStore(tmp_path / "store")
    config.auth_user = None
    with pytest.raises(ValueError, match="BMK_AUTH_USER"):
        create_app(config, store=store)
    config.auth_user, config.public_url = "user-1", "http://insecure.example.com"
    with pytest.raises(ValueError, match="https"):
        create_app(config, store=store)
    config.auth = "nope"
    with pytest.raises(ValueError, match="BMK_AUTH"):
        create_app(config, store=store)


def test_the_real_calls_to_cognito(config, monkeypatch):
    """The default key lookup and code exchange, with the network replaced underneath them."""
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())) | {"kid": "k1", "use": "sig", "alg": "RS256"}
    fetched = []
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: fetched.append(self.uri) or {"keys": [jwk]})
    auth = Auth(config)
    signed = jwt.encode(jwt.decode(token(), options={"verify_signature": False}), KEY, algorithm="RS256", headers={"kid": "k1"})
    assert auth.verify(signed)["sub"] == "user-1"
    assert fetched == [f"{ISSUER}/.well-known/jwks.json"]
    with pytest.raises(AuthError):
        auth.verify(token())  # names no key

    asked = []

    def urlopen(request, timeout):
        asked.append((request.full_url, parse_qs(request.data.decode())))
        return io.BytesIO(b'{"id_token": "abc", "access_token": "def"}')

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert auth.exchange("the-code", "the-verifier") == "abc"
    url, form = asked[0]
    assert url == "https://bmk-test.auth.ap-southeast-1.amazoncognito.com/oauth2/token"
    assert form == {
        "grant_type": ["authorization_code"], "client_id": ["client123"], "code": ["the-code"],
        "redirect_uri": [f"{ORIGIN}/auth/callback"], "code_verifier": ["the-verifier"],
    }  # fmt: skip
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(b'{"error": "invalid_grant"}'))
    with pytest.raises(AuthError):
        auth.exchange("the-code", "the-verifier")
