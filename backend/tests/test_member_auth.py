"""Purdue Hackers ID OIDC and HIVE magic-link authentication tests."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
)
from fastapi.testclient import TestClient

from backend import member_auth
from backend.db import apply_drizzle_migrations, open_db
from backend.submissions import create_app


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    db_path = tmp_path / "member_auth_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)

    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://localhost:4321")
    monkeypatch.setenv("APP_ORIGIN", "http://localhost:4321")
    monkeypatch.setenv("PURDUE_HACKERS_ISSUER", "https://id.example.test/api/auth")
    monkeypatch.setenv("PURDUE_HACKERS_CLIENT_ID", "phid-test-client")
    monkeypatch.setenv("PURDUE_HACKERS_CLIENT_SECRET", "phid-test-secret")
    member_auth.clear_oidc_cache()

    private_key = Ed25519PrivateKey.generate()
    public_raw = private_key.public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw
    )
    jwk = {
        "kty": "OKP",
        "crv": "Ed25519",
        "kid": "test-key-1",
        "use": "sig",
        "alg": "EdDSA",
        "x": _b64url(public_raw),
    }

    provider_state: dict[str, object] = {
        "sub": "01a13fd6-d537-772c-928b-1dfc611768ae",
        "email": "student@purdue.edu",
        "email_verified": True,
        "name": "Artus Mosquet",
        "roles": ["organizer"],
        "nonce_override": None,
        "token_requests": [],
    }

    def sign_id_token(nonce: str, sub: str) -> str:
        now = datetime.now(UTC)
        payload = {
            "iss": "https://id.example.test/api/auth",
            "aud": "phid-test-client",
            "sub": sub,
            "nonce": nonce,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        }
        return jwt.encode(
            payload,
            private_key,
            algorithm="EdDSA",
            headers={"kid": "test-key-1"},
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            str(request.url)
            == "https://id.example.test/api/auth/.well-known/openid-configuration"
        ):
            return httpx.Response(
                200,
                json={
                    "issuer": "https://id.example.test/api/auth",
                    "authorization_endpoint": "https://id.example.test/api/auth/oauth2/authorize",
                    "token_endpoint": "https://id.example.test/api/auth/oauth2/token",
                    "jwks_uri": "https://id.example.test/api/auth/jwks",
                    "userinfo_endpoint": "https://id.example.test/api/auth/oauth2/userinfo",
                },
            )
        if str(request.url) == "https://id.example.test/api/auth/jwks":
            return httpx.Response(200, json={"keys": [jwk]})
        if str(request.url) == "https://id.example.test/api/auth/oauth2/token":
            expected_basic = "Basic " + base64.b64encode(
                b"phid-test-client:phid-test-secret"
            ).decode("ascii")
            assert request.headers.get("authorization") == expected_basic
            body = parse_qs(request.content.decode("utf-8"))
            assert "client_secret" not in body
            assert "client_id" not in body
            provider_state["token_requests"].append(body)
            nonce = provider_state["nonce_override"] or body.get("code", [""])[0]
            # Extract expected nonce stashed per auth code.
            code = body["code"][0]
            if code.startswith("code:"):
                nonce = provider_state["nonce_override"] or code.split(":", 1)[1]
            id_token = sign_id_token(nonce=nonce, sub=str(provider_state["sub"]))
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-for-{provider_state['sub']}",
                    "token_type": "Bearer",
                    "id_token": id_token,
                },
            )
        if str(request.url) == "https://id.example.test/api/auth/oauth2/userinfo":
            return httpx.Response(
                200,
                json={
                    "sub": provider_state["sub"],
                    "email": provider_state["email"],
                    "email_verified": provider_state["email_verified"],
                    "name": provider_state["name"],
                    "roles": provider_state["roles"],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mocked_async_client(*args, **kwargs):
        kwargs.setdefault("transport", transport)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(member_auth.httpx, "AsyncClient", mocked_async_client)
    yield url, provider_state
    member_auth.clear_oidc_cache()


def _complete_phid_flow(client: TestClient, *, next_path: str = "/operators"):
    start = client.get(f"/api/auth/id/start?next={next_path}")
    assert start.status_code == 303
    auth_url = urlparse(start.headers["location"])
    query = parse_qs(auth_url.query)
    state = query["state"][0]
    nonce = query["nonce"][0]
    return client.get(
        f"/api/auth/id/callback?code=code:{nonce}&state={state}&iss=https://id.example.test/api/auth"
    )


def test_unauthenticated_me(auth_env):
    with TestClient(create_app()) as client:
        resp = client.get("/api/auth/me")
        assert resp.status_code == 200
        assert resp.json() == {"authenticated": False, "member": None}


def test_purdue_hackers_id_organizer_sign_in_grants_operator_access(auth_env):
    with TestClient(create_app(), follow_redirects=False) as client:
        callback = _complete_phid_flow(client, next_path="/operators")
        assert callback.status_code == 303
        assert callback.headers["location"] == "http://localhost:4321/operators"

        me = client.get("/api/auth/me")
        assert me.status_code == 200
        body = me.json()
        assert body["authenticated"] is True
        assert body["member"]["provider"] == "purduehackers"
        assert body["member"]["organizer"] is True
        assert body["member"]["display_name"] == "Artus Mosquet"
        assert body["member"]["email"] == "student@purdue.edu"

        assert client.get("/api/auth/session").status_code == 200
        assert client.get("/api/operator/dashboard").status_code == 200


def test_purdue_hackers_id_non_organizer_cannot_access_operators(auth_env):
    _, provider_state = auth_env
    provider_state["roles"] = ["member"]
    provider_state["sub"] = "non-org-subject"
    provider_state["email"] = "member@purdue.edu"

    with TestClient(create_app(), follow_redirects=False) as client:
        callback = _complete_phid_flow(client, next_path="/operators")
        assert callback.status_code == 303
        assert callback.headers["location"] == "http://localhost:4321/"

        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["member"]["organizer"] is False
        assert client.get("/api/auth/session").status_code == 401


def test_revoking_organizer_role_downgrades_existing_sessions(auth_env):
    _, provider_state = auth_env
    with TestClient(create_app(), follow_redirects=False) as first_client:
        first_cb = _complete_phid_flow(first_client, next_path="/operators")
        assert first_cb.status_code == 303
        assert first_client.get("/api/auth/session").status_code == 200

        provider_state["roles"] = []
        with TestClient(create_app(), follow_redirects=False) as second_client:
            second_cb = _complete_phid_flow(second_client, next_path="/")
            assert second_cb.status_code == 303

        assert first_client.get("/api/auth/session").status_code == 401
        assert first_client.get("/api/auth/me").json()["member"]["organizer"] is False


def test_oidc_callback_rejects_bad_state_nonce_and_missing_cookie(auth_env):
    _, provider_state = auth_env
    with TestClient(create_app(), follow_redirects=False) as client:
        missing = client.get("/api/auth/id/callback?code=abc&state=xyz")
        assert missing.status_code == 303
        assert (
            missing.headers["location"]
            == "http://localhost:4321/sign-in?id_error=1&next=%2F"
        )

        start = client.get("/api/auth/id/start?next=/operators")
        assert start.status_code == 303
        bad_state = client.get("/api/auth/id/callback?code=abc&state=wrong-state")
        assert bad_state.status_code == 303
        assert (
            bad_state.headers["location"]
            == "http://localhost:4321/sign-in?id_error=1&next=%2Foperators"
        )

        provider_state["nonce_override"] = "wrong-nonce"
        bad_nonce = _complete_phid_flow(client, next_path="/submit")
        assert bad_nonce.status_code == 303
        assert (
            bad_nonce.headers["location"]
            == "http://localhost:4321/sign-in?id_error=1&next=%2Fsubmit"
        )


def test_hive_magic_link_and_whitelist_revocation(auth_env, monkeypatch):
    url, _ = auth_env
    sent_links: list[str] = []
    monkeypatch.setattr(
        member_auth,
        "_send_member_link_email",
        lambda to_email, subject, body, link_url: sent_links.append(link_url),
    )

    with TestClient(create_app()) as client:
        # Non-whitelisted email does not create or send a link.
        resp = client.post(
            "/api/auth/hive/link", json={"email": "outsider@purdue.edu"}
        )
        assert resp.status_code == 200
        assert sent_links == []

        with open_db(url) as db:
            db.execute(
                "INSERT INTO hive_whitelist (email) VALUES (?)",
                ("hive@purdue.edu",),
            )

        resp2 = client.post(
            "/api/auth/hive/link",
            json={"email": "hive@purdue.edu", "next": "/submit"},
        )
        assert resp2.status_code == 200
        assert len(sent_links) == 1
        token = parse_qs(urlparse(sent_links[0]).query)["token"][0]

        preview = client.get(f"/api/auth/hive/link?token={token}")
        assert preview.status_code == 200
        assert preview.json() == {"email": "hive@purdue.edu", "linking": False}

        redeem = client.post("/api/auth/hive/redeem", json={"token": token})
        assert redeem.status_code == 200
        assert redeem.json() == {"result": "signed-in", "email": "hive@purdue.edu"}

        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["member"]["provider"] == "hive"
        assert me.json()["member"]["organizer"] is False
        assert me.json()["member"]["email"] == "hive@purdue.edu"

        # Single-use link cannot be redeemed twice.
        assert client.post("/api/auth/hive/redeem", json={"token": token}).status_code == 410

        # Removing from hive_whitelist immediately invalidates the HIVE session.
        with open_db(url) as db:
            db.execute("DELETE FROM hive_whitelist WHERE email = ?", ("hive@purdue.edu",))
        assert client.get("/api/auth/me").json() == {"authenticated": False, "member": None}


def test_logout_enforces_csrf_and_revokes_session(auth_env):
    with TestClient(create_app(), follow_redirects=False) as client:
        callback = _complete_phid_flow(client, next_path="/operators")
        assert callback.status_code == 303
        csrf = client.cookies["printhive_csrf"]
        assert json.loads(client.get("/api/auth/me").text)["authenticated"] is True

        # Missing CSRF token is rejected.
        assert (
            client.post(
                "/api/auth/logout", headers={"Origin": "http://localhost:4321"}
            ).status_code
            == 403
        )

        # Valid CSRF token revokes the session.
        logout = client.post(
            "/api/auth/logout",
            headers={
                "Origin": "http://localhost:4321",
                "X-CSRF-Token": csrf,
            },
        )
        assert logout.status_code == 204
        assert client.get("/api/auth/me").json() == {
            "authenticated": False,
            "member": None,
        }


def test_authenticated_phid_submit_omits_email_and_allows_non_purdue_email(auth_env):
    url, provider_state = auth_env
    provider_state["email"] = "artus@amcloud.dev"
    part = {
        "profile": "standard",
        "material": "PLA",
        "color": "White",
        "supports": "operator",
        "supportAngle": None,
        "units": "mm",
        "scalePercent": 100,
        "copies": 1,
        "mirror": False,
        "rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
    }

    with TestClient(create_app(), follow_redirects=False) as anon:
        anon_missing = anon.post(
            "/api/prints",
            data={
                "submission": json.dumps(
                    {
                        "id": str(uuid4()),
                        "title": "Anon missing email",
                        "notes": "",
                        "parts": [part],
                    }
                )
            },
            files=[("models", ("cube.stl", b"STL fixture"))],
        )
        assert anon_missing.status_code == 401

        anon_non_purdue = anon.post(
            "/api/prints",
            data={
                "submission": json.dumps(
                    {
                        "id": str(uuid4()),
                        "title": "Anon Gmail",
                        "email": "user@example.com",
                        "notes": "",
                        "parts": [part],
                    }
                )
            },
            files=[("models", ("cube.stl", b"STL fixture"))],
        )
        assert anon_non_purdue.status_code == 401

    with TestClient(create_app(), follow_redirects=False) as client:
        callback = _complete_phid_flow(client, next_path="/submit")
        assert callback.status_code == 303
        member_id = client.get("/api/auth/me").json()["member"]["id"]

        request_id = str(uuid4())
        csrf = client.cookies["printhive_csrf"]
        resp = client.post(
            "/api/prints",
            headers={
                "Origin": "http://localhost:4321",
                "X-CSRF-Token": csrf,
            },
            data={
                "submission": json.dumps(
                    {
                        "id": request_id,
                        "title": "PHID member print",
                        "notes": "",
                        "parts": [part],
                    }
                )
            },
            files=[("models", ("cube.stl", b"STL fixture"))],
        )
        assert resp.status_code == 201
        assert resp.json() == {"id": request_id, "status": "submitted"}

    with open_db(url) as db:
        row = db.execute(
            "SELECT member_id, email FROM print_submissions WHERE id = ?",
            (request_id,),
        ).fetchone()
        assert row == (member_id, "artus@amcloud.dev")


def test_id_callback_rejects_inactive_and_preserves_admin_role(auth_env):
    url, provider_state = auth_env
    provider_state["roles"] = ["organizer"]
    provider_state["sub"] = "admin-sub-1"
    provider_state["email"] = "admin@purdue.edu"

    with TestClient(create_app(), follow_redirects=False) as client:
        cb1 = _complete_phid_flow(client, next_path="/operators")
        assert cb1.status_code == 303
        assert cb1.headers["location"] == "http://localhost:4321/operators"

        # Promote to admin; subsequent login must preserve role='admin'.
        with open_db(url) as db:
            db.execute(
                """UPDATE member_identities
                   SET role = 'admin'
                   WHERE provider = 'purduehackers' AND subject = 'admin-sub-1'"""
            )
        cb2 = _complete_phid_flow(client, next_path="/operators")
        assert cb2.status_code == 303
        with open_db(url) as db:
            role = db.execute(
                """SELECT role FROM member_identities
                   WHERE provider = 'purduehackers' AND subject = 'admin-sub-1'"""
            ).fetchone()[0]
            assert role == "admin"

        # Deactivate account; login must be rejected and active must remain 0.
        with open_db(url) as db:
            db.execute(
                """UPDATE member_identities
                   SET active = 0
                   WHERE provider = 'purduehackers' AND subject = 'admin-sub-1'"""
            )
        cb3 = _complete_phid_flow(client, next_path="/operators")
        assert cb3.status_code == 303
        assert "id_error=1" in cb3.headers["location"]
        with open_db(url) as db:
            active = db.execute(
                """SELECT active FROM member_identities
                   WHERE provider = 'purduehackers' AND subject = 'admin-sub-1'"""
            ).fetchone()[0]
            assert active == 0


def test_id_callback_rejects_tampered_transaction_cookie(auth_env):
    with TestClient(create_app(), follow_redirects=False) as client:
        client.cookies.set(
            member_auth.TRANSACTION_COOKIE,
            json.dumps(
                {
                    "verifier": "v",
                    "state": "s",
                    "nonce": "n",
                    "next": "/operators",
                }
            ),
            path=member_auth.TRANSACTION_PATH,
        )
        cb = client.get("/api/auth/id/callback?code=abc&state=s")
        assert cb.status_code == 303
        assert "id_error=1" in cb.headers["location"]
