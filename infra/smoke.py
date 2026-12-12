"""Start the packaged Lambda and send it API Gateway events: it must turn away everyone without a session.

usage: python -I -S infra/smoke.py <package folder>   (-S: nothing is imported from outside the package)
"""

import os
import sys
import tempfile

HOST = "abc123.execute-api.ap-southeast-1.amazonaws.com"


def event(path: str, method: str = "GET") -> dict:
    return {
        "version": "2.0", "routeKey": "$default", "rawPath": path, "rawQueryString": "",
        "headers": {"host": HOST, "accept": "*/*"}, "isBase64Encoded": False,
        "requestContext": {"http": {"method": method, "path": path, "sourceIp": "192.0.2.1"}, "domainName": HOST},
    }  # fmt: skip


def main(package: str) -> None:
    sys.path.insert(0, os.path.abspath(package))
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(
            HOME=tmp, BMK_MODE="cloud", BMK_AUTH="cognito", BMK_TOKEN="smoke-token", BMK_SYNC_BUCKET=f"file://{tmp}/store",
            BMK_PUBLIC_URL=f"https://{HOST}", BMK_ALLOWED_HOSTS=HOST, BMK_COGNITO_DOMAIN="bmk-smoke.auth.ap-southeast-1.amazoncognito.com",
            BMK_COGNITO_USER_POOL_ID="ap-southeast-1_Smoke", BMK_COGNITO_CLIENT_ID="smoke", BMK_AUTH_USER="nobody@example.com",
        )  # fmt: skip
        from bmk.lambda_handler import handler

        for path, expected in (("/", 302), ("/static/app.js", 302), ("/api/meta", 401), ("/api/bookmarks", 401),
                               ("/auth/login", 302), ("/auth/signed-out", 200)):  # fmt: skip
            response = handler(event(path), None)
            assert response["statusCode"] == expected, (path, response["statusCode"], response.get("body"))
            assert "smoke-token" not in (response.get("body") or "")
        login = handler(event("/auth/login"), None)
        assert login["headers"]["location"].startswith("https://bmk-smoke.auth.ap-southeast-1.amazoncognito.com/oauth2/authorize?")
        assert any(c.startswith("__Secure-bmk_login=") for c in login["cookies"])

        # The files a signed-in request needs are in the package.
        from bmk import db

        assert db.latest_version() >= 11
        assert os.path.isfile(os.path.join(package, "bmk", "web", "index.html"))
        assert os.path.isfile(os.path.join(package, "bmk", "rules", "canonicalize.yaml"))
        from bmk import urls
        from zoneinfo import ZoneInfo

        assert urls.canonicalize("https://Example.com/a?utm_source=x")
        ZoneInfo("Asia/Singapore")
    print("package OK: signed-out requests are refused")


if __name__ == "__main__":
    main(sys.argv[1])
