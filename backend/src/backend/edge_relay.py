"""Edge node tunnel daemon — a dumb authenticated forwarder, nothing more.

All printer communication is controlled by the PrintHive backend (see
``printer_gateway.py``). This daemon only exists so the backend can reach
printers on a LAN it cannot see directly (PrusaLink mode): the backend POSTs
to ``/tunnel/{printer_id}/...`` here and the daemon forwards to the printer's
local PrusaLink API with the configured credentials.

The daemon can run on a local box in the lab or in the cloud — it only needs
outbound access to the printers and inbound access from the backend.

Run with: ``python -m backend.edge_relay --port 9700``
"""

from __future__ import annotations

import argparse
import hmac
import logging
import os
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .db import open_db
from .prusa import PrusaAuthError, PrusaLinkClient, PrusaUnavailable

LOG = logging.getLogger("printhive.edge_relay")

app = FastAPI(title="PrintHive edge node tunnel")


def _relay_token() -> str:
    token = os.environ.get("EDGE_RELAY_TOKEN", "")
    if not token:
        raise RuntimeError("Set EDGE_RELAY_TOKEN on the edge node.")
    return token


def _check_auth(authorization: str | None) -> None:
    expected = _relay_token()
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Edge relay authentication required.")
    if not hmac.compare_digest(authorization[7:], expected):
        raise HTTPException(401, "Invalid edge relay credentials.")


def _db_config() -> tuple[str, str | None]:
    url = os.environ.get("TURSO_DATABASE_URL") or os.environ.get("DATABASE_URL") or "file:./local.db"
    return url, os.environ.get("TURSO_AUTH_TOKEN")


@app.api_route("/tunnel/{printer_id}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def tunnel(printer_id: str, path: str, request: Request, authorization: Annotated[str | None, Header()] = None) -> Response:
    """Forward an API call to a LAN printer's local PrusaLink API."""
    _check_auth(authorization)
    db_url, auth_token = _db_config()
    with open_db(db_url, auth_token=auth_token) as db:
        row = db.execute(
            """SELECT base_url, auth_type, api_key, username, password
               FROM printer_connections WHERE printer_id = ? AND mode = 'link'""",
            (printer_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "No local (link) connection configured for this printer.")
    base_url, auth_type, api_key, username, password = row
    client = PrusaLinkClient(
        base_url=base_url,
        auth_type=auth_type or "api_key",
        api_key=api_key,
        username=username,
        password=password,
    )
    body = await request.body()
    try:
        response = client._request(
            request.method,
            f"/{path}",
            content=body or None,
            headers={"content-type": request.headers.get("content-type", "application/json")} if body else {},
        )
    except (PrusaAuthError, PrusaUnavailable, httpx.HTTPError, ValueError) as error:
        LOG.warning("tunnel forward failed for %s: %s", printer_id, error)
        return JSONResponse({"detail": str(error)}, status_code=502)
    finally:
        client.close()
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers={"content-type": response.headers.get("content-type", "application/json")},
    )


@app.get("/health")
def health(authorization: Annotated[str | None, Header()] = None) -> dict[str, str]:
    _check_auth(authorization)
    return {"status": "ok"}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="PrintHive edge node tunnel")
    parser.add_argument("--host", default=os.environ.get("EDGE_NODE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("EDGE_NODE_PORT", "9700")))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
