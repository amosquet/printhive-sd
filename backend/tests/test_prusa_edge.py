"""Tests for Prusa Link/Connect clients and the edge relay daemon."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from backend import edge_relay
from backend.db import apply_drizzle_migrations, open_db
from backend.prusa import (
    PrusaAuthError,
    PrusaConnectClient,
    PrusaLinkClient,
    PrusaUnavailable,
    build_client,
)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def db_url(tmp_path, monkeypatch):
    url = f"file:{tmp_path / 'edge.db'}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    return url


def _seed_printer_and_connection(db_url: str, printer_id: str, mode: str, **extra) -> None:
    with open_db(db_url) as db:
        db.execute(
            "INSERT INTO printers (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm) VALUES (?,?,?,?,?,?,?)",
            (printer_id, "Prusa MK4", "prusa-mk4", "Prusa Research", 250, 210, 250),
        )
        columns = {"printer_id": printer_id, "mode": mode, "updated_at": _iso(datetime.now(UTC))}
        columns.update(extra)
        keys = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        db.execute(f"INSERT INTO printer_connections ({keys}) VALUES ({marks})", tuple(columns.values()))


# ---------- PrusaLink (local) ----------


def test_link_client_api_key_auth_and_telemetry():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.path] = request.headers.get("authorization", "")
        if request.url.path == "/api/v1/printer":
            return httpx.Response(200, json={
                "state": "operational",
                "temperature": {"nozzle": {"actual": 215.0}, "bed": {"actual": 60.0}},
            })
        if request.url.path == "/api/v1/job":
            return httpx.Response(200, json={"state": "printing", "progress": 96})
        return httpx.Response(404)

    client = PrusaLinkClient("http://prusa.local:8080/", auth_type="api_key", api_key="secret-key", transport=httpx.MockTransport(handler))
    telemetry = client.fetch_telemetry()
    assert telemetry.state == "printing"
    assert telemetry.progress_pct == 96
    assert telemetry.nozzle_c == 215.0
    assert telemetry.bed_c == 60.0
    assert seen["/api/v1/printer"] == "Bearer secret-key"
    client.close()


def test_link_client_password_uses_digest_auth():
    seen: list[str] = []
    challenged = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        # httpx DigestAuth only answers after a 401 challenge
        if not challenged["done"]:
            challenged["done"] = True
            return httpx.Response(401, headers={"WWW-Authenticate": 'Digest realm="prusa", nonce="abc", qop="auth"'})
        if request.url.path == "/api/v1/printer":
            return httpx.Response(200, json={"state": "operational", "temperature": {}})
        if request.url.path == "/api/v1/job":
            return httpx.Response(200, json={"state": "idle", "progress": 0})
        return httpx.Response(404)

    client = PrusaLinkClient("http://prusa.local", auth_type="password", username="user", password="pass", transport=httpx.MockTransport(handler))
    telemetry = client.fetch_telemetry()
    assert telemetry.state == "available"
    assert any(value.startswith("Digest ") for value in seen)
    client.close()


def test_link_client_rejects_bad_credentials():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    client = PrusaLinkClient("http://prusa.local", api_key="wrong", transport=httpx.MockTransport(handler))
    with pytest.raises(PrusaAuthError):
        client.fetch_telemetry()
    client.close()


def test_link_client_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    client = PrusaLinkClient("http://prusa.local", api_key="k", transport=httpx.MockTransport(handler))
    with pytest.raises(PrusaUnavailable):
        client.fetch_telemetry()
    client.close()


def test_link_client_commands():
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={})

    client = PrusaLinkClient("http://prusa.local", api_key="k", transport=httpx.MockTransport(handler))
    client.send_command("start_next", {"gcode_url": "http://files/plate.gcode"})
    client.send_command("cancel", {})
    assert calls == [("/api/v1/job", {"command": "start", "file": "http://files/plate.gcode"}),
                     ("/api/v1/job", {"command": "cancel"})]
    with pytest.raises(ValueError):
        client.send_command("start_next", {})
    client.close()


# ---------- Prusa Connect (cloud) ----------


def test_connect_client_oauth2_and_telemetry():
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            seen.append((request.url.path, request.headers.get("authorization", "")))
            return httpx.Response(200, json={"access_token": "tok123", "expires_in": 3600})
        seen.append((request.url.path, request.headers.get("authorization", "")))
        if request.url.path == "/api/v2/printers/printer-uuid-1":
            return httpx.Response(200, json={
                "state": "PRINTING",
                "job": {"progress": 42},
                "telemetry": {"temperatures": {"nozzle": 210, "bed": 55}},
            })
        return httpx.Response(404)

    client = PrusaConnectClient("printer-uuid-1", "cid", "csecret", transport=httpx.MockTransport(handler))
    telemetry = client.fetch_telemetry()
    assert telemetry.state == "printing"
    assert telemetry.progress_pct == 42
    assert telemetry.nozzle_c == 210
    assert telemetry.bed_c == 55
    import base64
    expected_basic = "Basic " + base64.b64encode(b"cid:csecret").decode()
    assert seen[0] == ("/oauth/token", expected_basic)
    assert seen[1] == ("/api/v2/printers/printer-uuid-1", "Bearer tok123")
    # token is cached: second call must not re-hit the token endpoint
    client.fetch_telemetry()
    assert [path for path, _ in seen].count("/oauth/token") == 1
    client.close()


def test_connect_client_token_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    client = PrusaConnectClient("p", "cid", "wrong", transport=httpx.MockTransport(handler))
    with pytest.raises(PrusaAuthError):
        client.fetch_telemetry()
    client.close()


def test_build_client_modes(db_url):
    _seed_printer_and_connection(db_url, "prusa-local", "link", base_url="http://prusa.local", auth_type="api_key", api_key="k")
    _seed_printer_and_connection(db_url, "prusa-cloud", "connect", connect_printer_id="uuid", connect_client_id="cid", connect_client_secret="sec")
    with open_db(db_url) as db:
        rows = db.execute("SELECT * FROM printer_connections").fetchall()
        cols = [d[0] for d in db.execute("SELECT * FROM printer_connections LIMIT 0").description]
    conns = {r[0]: dict(zip(cols, r)) for r in rows}
    link = build_client(conns["prusa-local"])
    connect = build_client(conns["prusa-cloud"])
    assert isinstance(link, PrusaLinkClient) and link.mode == "link"
    assert isinstance(connect, PrusaConnectClient) and connect.mode == "connect"
    with pytest.raises(ValueError):
        build_client({"mode": "sms"})


# ---------- edge node tunnel + backend gateway ----------


def test_edge_tunnel_requires_bearer_and_forwards(db_url, monkeypatch):
    from fastapi.testclient import TestClient


    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-secret")
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    _seed_printer_and_connection(db_url, "prusa-local", "link", base_url="http://prusa.local", auth_type="api_key", api_key="k")

    forwarded: list[tuple[str, str]] = []

    class FakeLinkClient:
        def __init__(self, **kwargs) -> None:
            pass

        def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
            forwarded.append((method, path))
            return httpx.Response(200, json={"state": "operational"})

        def close(self) -> None:
            pass

    monkeypatch.setattr(edge_relay, "PrusaLinkClient", FakeLinkClient)
    client = TestClient(edge_relay.app)

    assert client.get("/tunnel/prusa-local/api/v1/printer").status_code == 401
    assert client.get("/tunnel/prusa-local/api/v1/printer", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/tunnel/prusa-local/api/v1/printer", headers={"Authorization": "Bearer relay-secret"})
    assert ok.status_code == 200
    assert forwarded == [("GET", "/api/v1/printer")]
    assert client.get("/tunnel/unknown/api/v1/printer", headers={"Authorization": "Bearer relay-secret"}).status_code == 404


def test_gateway_refresh_connect_printer_directly(db_url, monkeypatch):
    import backend.printer_gateway as gateway
    from backend.prusa import Telemetry

    _seed_printer_and_connection(db_url, "prusa-cloud", "connect", connect_printer_id="uuid", connect_client_id="cid", connect_client_secret="sec")

    class StubClient:
        mode = "connect"

        def fetch_telemetry(self) -> Telemetry:
            return Telemetry(state="printing", progress_pct=64.0, nozzle_c=215.0, bed_c=60.0, current_plate_id=None, raw={})

        def close(self) -> None:
            pass

    monkeypatch.setattr(gateway, "build_client", lambda conn, transport=None: StubClient())
    assert gateway.refresh_printer("prusa-cloud", db_url) is True
    with open_db(db_url) as db:
        row = db.execute("SELECT status, progress_pct, relay_connected FROM printers WHERE id='prusa-cloud'").fetchone()
    assert row == ("printing", 64.0, 1)


def test_gateway_refresh_link_printer_via_tunnel(db_url, monkeypatch):
    import backend.printer_gateway as gateway
    from backend.prusa import Telemetry

    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-secret")
    monkeypatch.setenv("EDGE_NODE_URL", "http://edge.test:9700")
    _seed_printer_and_connection(db_url, "prusa-local", "link", base_url="http://prusa.local", auth_type="api_key", api_key="k")

    class StubTunnel:
        mode = "link"

        def __init__(self, printer_id: str, transport=None) -> None:
            assert printer_id == "prusa-local"

        def fetch_telemetry(self) -> Telemetry:
            return Telemetry(state="available", progress_pct=None, nozzle_c=38.0, bed_c=34.0, current_plate_id=None, raw={})

        def close(self) -> None:
            pass

    monkeypatch.setattr(gateway, "_TunnelClient", StubTunnel)
    assert gateway.refresh_printer("prusa-local", db_url) is True
    with open_db(db_url) as db:
        row = db.execute("SELECT status, nozzle_temp_c, relay_connected FROM printers WHERE id='prusa-local'").fetchone()
    assert row == ("available", 38.0, 1)


def test_gateway_refresh_without_connection_is_quiet(db_url):
    import backend.printer_gateway as gateway

    _seed_printer_and_connection(db_url, "prusa-local", "link", base_url="http://prusa.local", auth_type="api_key", api_key="k")
    with open_db(db_url) as db:
        db.execute("DELETE FROM printer_connections")
    assert gateway.refresh_printer("prusa-local", db_url) is False


def test_link_client_request_does_not_double_prefix_api_path():
    """PR review: tunneled paths already containing /api/v1 must not be re-prefixed."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={})

    client = PrusaLinkClient("http://prusa.local", api_key="k", transport=httpx.MockTransport(handler))
    client._request("GET", "/api/v1/printer")
    client._request("GET", "/printer")
    assert seen == ["/api/v1/printer", "/api/v1/printer"]
    client.close()
