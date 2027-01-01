"""Cognito sign-in for cloud mode (PLAN06 phase 3): authorization code flow with PKCE, one permitted user.

The session is Cognito's ID token in an HttpOnly cookie, checked on every request (signature, issuer,
audience, expiry, user). There is no server-side session and no secret to keep: the app client is public.
It ends when the token expires; signing in again is then needed.
"""

import base64
import hashlib
import html
import json
import logging
import secrets
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import Config

log = logging.getLogger(__name__)

# __Host- and __Secure- make the browser refuse these cookies unless they arrive over HTTPS.
SESSION_COOKIE = "__Host-bmk_session"
LOGIN_COOKIE = "__Secure-bmk_login"  # state, PKCE verifier and nonce, only for the sign-in in progress
_ICON = "data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 64 64%22%3E%3Cdefs%3E%3ClinearGradient id=%22g%22 x1=%220%22 y1=%220%22 x2=%221%22 y2=%221%22%3E%3Cstop offset=%220%22 stop-color=%22%236d5dfc%22/%3E%3Cstop offset=%221%22 stop-color=%22%232b7fff%22/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width=%2264%22 height=%2264%22 rx=%2214%22 fill=%22url(%23g)%22/%3E%3Cpath d=%22M20 12h24a3 3 0 0 1 3 3v37l-15-10-15 10V15a3 3 0 0 1 3-3z%22 fill=%22%23fff%22/%3E%3Cpath d=%22M32 19l2.6 5.3 5.8.8-4.2 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.2-4.1 5.8-.8z%22 fill=%22%234f6df5%22/%3E%3C/svg%3E"
PUBLIC_PATHS = ("/auth/login", "/auth/callback", "/auth/logout", "/auth/signed-out")
SETTINGS = {
    "public_url": "BMK_PUBLIC_URL",
    "cognito_domain": "BMK_COGNITO_DOMAIN",
    "cognito_user_pool_id": "BMK_COGNITO_USER_POOL_ID",
    "cognito_client_id": "BMK_COGNITO_CLIENT_ID",
    "auth_user": "BMK_AUTH_USER",
}


class AuthError(Exception):
    """Sign-in failed or the token isn't acceptable."""


def _https(url: str) -> str:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = f"https://{url}"
    if not url.startswith("https://"):
        raise ValueError(f"{url} must be an https address")
    return url


class Auth:
    def __init__(self, config: Config, *, signing_key: Callable[[str], Any] | None = None,
                 exchange: Callable[[str, str], str] | None = None):  # fmt: skip
        """`signing_key(token)` and `exchange(code, verifier) -> ID token` default to asking Cognito."""
        if missing := [env for name, env in SETTINGS.items() if not getattr(config, name)]:
            raise ValueError(f"cloud mode needs {', '.join(missing)} (or BMK_AUTH=off to try it on this Mac)")
        pool = config.cognito_user_pool_id
        region, sep, _ = pool.partition("_")
        if not sep:
            raise ValueError("BMK_COGNITO_USER_POOL_ID looks like region_id, e.g. ap-southeast-1_AbC123")
        self.public_url = _https(config.public_url)
        self.domain = _https(config.cognito_domain)
        self.client_id = config.cognito_client_id
        self.user = config.auth_user.strip()
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool}"
        self.redirect_uri = f"{self.public_url}/auth/callback"
        if signing_key is None:
            keys = jwt.PyJWKClient(f"{self.issuer}/.well-known/jwks.json", cache_keys=True, timeout=10)
            signing_key = lambda token: keys.get_signing_key_from_jwt(token).key  # noqa: E731
        self.signing_key = signing_key
        self.exchange = exchange or self._exchange

    # ------------------------------------------------------------------ tokens

    def verify(self, token: str) -> dict[str, Any]:
        """The claims of an ID token that Cognito issued to this app and that hasn't expired."""
        try:
            claims = jwt.decode(
                token, self.signing_key(token), algorithms=["RS256"], audience=self.client_id, issuer=self.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]}, leeway=30,
            )  # fmt: skip
        except jwt.PyJWTError as exc:
            raise AuthError(str(exc)) from exc
        if claims.get("token_use") != "id":
            raise AuthError("not an ID token")
        return claims

    def permitted(self, claims: dict[str, Any]) -> bool:
        """BMK_AUTH_USER is the user's `sub` or their verified email address."""
        if claims["sub"] == self.user:
            return True
        verified = claims.get("email_verified") in (True, "true")
        return verified and str(claims.get("email", "")).casefold() == self.user.casefold()

    def signed_in(self, request: Request) -> bool:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return False
        try:
            return self.permitted(self.verify(token))
        except AuthError:
            return False

    def challenge(self, request: Request) -> Response:
        """For a request without a session: send a browser to sign in, tell a script 401."""
        if request.url.path.startswith("/api/") and "text/html" not in request.headers.get("accept", ""):
            return JSONResponse({"detail": "sign in again"}, status_code=401)
        return RedirectResponse("/auth/login", status_code=302)

    def _exchange(self, code: str, verifier: str) -> str:
        data = urlencode({"grant_type": "authorization_code", "client_id": self.client_id, "code": code,
                          "redirect_uri": self.redirect_uri, "code_verifier": verifier}).encode()  # fmt: skip
        request = urllib.request.Request(f"{self.domain}/oauth2/token", data,
                                         {"Content-Type": "application/x-www-form-urlencoded"})  # fmt: skip
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)["id_token"]
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
            raise AuthError(f"Cognito did not accept the sign-in: {exc}") from exc

    # ------------------------------------------------------------------ routes

    def router(self) -> APIRouter:
        router = APIRouter(include_in_schema=False)

        @router.get("/auth/login")
        def login() -> Response:
            state, verifier, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(48), secrets.token_urlsafe(24)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            query = urlencode({
                "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
                "scope": "openid email", "state": state, "nonce": nonce,
                "code_challenge": challenge, "code_challenge_method": "S256",
            })  # fmt: skip
            response = RedirectResponse(f"{self.domain}/oauth2/authorize?{query}", status_code=302)
            response.set_cookie(LOGIN_COOKIE, f"{state}.{verifier}.{nonce}", max_age=600, path="/auth",
                                secure=True, httponly=True, samesite="lax")  # fmt: skip
            return response

        @router.get("/auth/callback")
        def callback(request: Request, code: str = "", state: str = "") -> Response:
            saved = request.cookies.get(LOGIN_COOKIE, "").split(".")
            if len(saved) != 3 or not code or not secrets.compare_digest(state.encode(), saved[0].encode()):
                return _page("Sign-in didn't complete", "It may have taken too long.", "/auth/login", "Try again")
            _, verifier, nonce = saved
            try:
                token = self.exchange(code, verifier)
                claims = self.verify(token)
                if not secrets.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
                    raise AuthError("the sign-in answered a different request")
            except AuthError as exc:
                log.warning("sign-in failed: %s", exc)
                return _page("Sign-in failed", "Nothing was signed in.", "/auth/login", "Try again")
            if not self.permitted(claims):  # no redirect to sign-in: that would loop
                log.warning("refused a sign-in by another user")
                return _page("Not permitted", "This account can't open these bookmarks.", "/auth/logout", "Sign out")
            response = RedirectResponse("/", status_code=302)
            response.set_cookie(SESSION_COOKIE, token, max_age=max(0, int(claims["exp"] - claims["iat"])), path="/",
                                secure=True, httponly=True, samesite="lax")  # fmt: skip
            response.delete_cookie(LOGIN_COOKIE, path="/auth", secure=True, httponly=True, samesite="lax")
            return response

        @router.get("/auth/logout")
        def logout() -> Response:
            query = urlencode({"client_id": self.client_id, "logout_uri": f"{self.public_url}/auth/signed-out"})
            response = RedirectResponse(f"{self.domain}/logout?{query}", status_code=302)
            response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
            return response

        @router.get("/auth/signed-out")
        def signed_out() -> Response:
            return _page("Signed out", "", "/auth/login", "Sign in", status=200)

        return router


def _page(title: str, text: str, href: str, link: str, status: int = 403) -> HTMLResponse:
    e = html.escape
    return HTMLResponse(
        f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f'<title>{e(title)}</title><link rel="icon" href="{_ICON}"><body style="font:16px system-ui;margin:3em auto;max-width:24em;padding:0 1em">'
        f'<h1>{e(title)}</h1><p>{e(text)}</p><p><a href="{e(href)}">{e(link)}</a></p>',
        status_code=status,
    )
