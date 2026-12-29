"""Purdue Hackers ID OIDC and HIVE email magic-link authentication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlencode, urlparse
from uuid import uuid4

import httpx
import jwt
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Cookie,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from .db import open_db
from .email_service import send_email
from .operator_api import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    _database_config,
    _dict_one,
    _digest_hex,
    _utc_iso,
    check_rate_limit,
    cookie_secure,
    parse_rate_limit,
    verify_csrf_double_submit,
    verify_origin,
)

LOG = logging.getLogger(__name__)

DEFAULT_ISSUER = "https://id.purduehackers.com/api/auth"
SCOPES = "openid profile email roles"
TRANSACTION_COOKIE = "printhive_id_transaction"
TRANSACTION_PATH = "/api/auth/id/callback"
TRANSACTION_MAX_AGE = 600
SESSION_HOURS = 12
LINK_MINUTES = 15

ALLOWED_ID_TOKEN_ALGS = {
    "EdDSA",
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "ES512",
    "PS256",
    "PS384",
    "PS512",
}
_AFTER_SIGN_IN_PATHS = {"/", "/submit", "/my-prints", "/operators"}
_HIVE_DESTINATIONS = {"/", "/submit", "/my-prints"}
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PURDUE_EMAIL_RE = re.compile(r"^[^@\s]+@purdue\.edu$")
_TOKEN_RE = re.compile(r"^[a-f0-9]{64}$")

_OIDC_CACHE_TTL_S = 3600.0
_EPHEMERAL_TX_KEY = secrets.token_bytes(32)

_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_JWKS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _transaction_signing_key() -> bytes:
    configured = (os.environ.get("SESSION_SECRET") or "").strip()
    if configured:
        return hashlib.sha256(b"printhive-tx:" + configured.encode("utf-8")).digest()
    client_secret = (os.environ.get("PURDUE_HACKERS_CLIENT_SECRET") or "").strip()
    if client_secret:
        return hashlib.sha256(b"printhive-tx:" + client_secret.encode("utf-8")).digest()
    return _EPHEMERAL_TX_KEY


def _sign_transaction(payload: dict[str, Any]) -> str:
    data = {**payload, "exp": int(time.time()) + TRANSACTION_MAX_AGE}
    encoded = (
        base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    sig = hmac.new(_transaction_signing_key(), encoded.encode("ascii"), hashlib.sha256).digest()
    encoded_sig = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{encoded}.{encoded_sig}"


def _verify_transaction(cookie_value: str | None) -> dict[str, Any] | None:
    if not cookie_value or "." not in cookie_value:
        return None
    encoded, _, encoded_sig = cookie_value.partition(".")
    if not encoded or not encoded_sig:
        return None
    expected_sig = base64.urlsafe_b64encode(
        hmac.new(_transaction_signing_key(), encoded.encode("ascii"), hashlib.sha256).digest()
    ).rstrip(b"=").decode("ascii")
    if not hmac.compare_digest(encoded_sig, expected_sig):
        return None
    padding = "=" * (-len(encoded) % 4)
    try:
        parsed = json.loads(base64.urlsafe_b64decode(encoded + padding).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    exp = parsed.get("exp")
    if not isinstance(exp, (int, float)) or time.time() > float(exp):
        return None
    return parsed


def clear_oidc_cache() -> None:
    """Clear cached OIDC discovery and JWKS documents (used in tests)."""

    _DISCOVERY_CACHE.clear()
    _JWKS_CACHE.clear()


def after_sign_in(value: str | None) -> str:
    return value if value in _AFTER_SIGN_IN_PATHS else "/"


def hive_sign_in_destination(value: str | None) -> str:
    return value if value in _HIVE_DESTINATIONS else "/my-prints"


def _normalize_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized or len(normalized) > 254 or not _EMAIL_RE.match(normalized):
        return None
    return normalized


def _purdue_email(value: Any) -> str | None:
    normalized = _normalize_email(value)
    if not normalized or not _PURDUE_EMAIL_RE.match(normalized):
        return None
    return normalized


def _frontend_origin(request: Request) -> str:
    configured = (os.environ.get("APP_ORIGIN") or "").strip().rstrip("/")
    if configured:
        return configured
    allowed: tuple[str, ...] = getattr(request.app.state, "frontend_origins", ())
    req_host = request.url.hostname
    for origin in allowed:
        if urlparse(origin).hostname == req_host:
            return origin.rstrip("/")
    if allowed:
        return allowed[0].rstrip("/")
    return "http://localhost:4321"


def _callback_url(request: Request) -> str:
    configured = (os.environ.get("PURDUE_HACKERS_REDIRECT_URI") or "").strip()
    if configured:
        return configured
    return f"{request.url.scheme}://{request.url.netloc}{TRANSACTION_PATH}"


def _oidc_settings() -> tuple[str, str, str | None]:
    issuer = (os.environ.get("PURDUE_HACKERS_ISSUER") or DEFAULT_ISSUER).strip().rstrip(
        "/"
    )
    client_id = (os.environ.get("PURDUE_HACKERS_CLIENT_ID") or "").strip()
    if not client_id:
        raise HTTPException(503, "Purdue Hackers ID sign-in is not configured.")
    client_secret = (os.environ.get("PURDUE_HACKERS_CLIENT_SECRET") or "").strip() or None
    return issuer, client_id, client_secret


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def _discover_oidc(issuer: str) -> dict[str, Any]:
    now = time.monotonic()
    cached = _DISCOVERY_CACHE.get(issuer)
    if cached is not None and (now - cached[0]) < _OIDC_CACHE_TTL_S:
        return cached[1]
    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        doc = resp.json()
    for field in (
        "issuer",
        "authorization_endpoint",
        "token_endpoint",
        "jwks_uri",
        "userinfo_endpoint",
    ):
        if not isinstance(doc.get(field), str) or not doc[field]:
            raise ValueError(f"OIDC discovery missing {field}")
    _DISCOVERY_CACHE[issuer] = (time.monotonic(), doc)
    return doc


async def _fetch_jwks(jwks_uri: str, *, force: bool = False) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _JWKS_CACHE.get(jwks_uri)
    if not force and cached is not None and (now - cached[0]) < _OIDC_CACHE_TTL_S:
        return cached[1]
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(jwks_uri)
        resp.raise_for_status()
        payload = resp.json()
    keys = payload.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ValueError("OIDC JWKS did not return any signing keys.")
    _JWKS_CACHE[jwks_uri] = (time.monotonic(), keys)
    return keys


def _select_jwk(keys: list[dict[str, Any]], kid: str | None) -> dict[str, Any] | None:
    if kid:
        for key in keys:
            if key.get("kid") == kid:
                return key
        return None
    if len(keys) == 1:
        return keys[0]
    return None


async def _verify_id_token(
    id_token: str,
    discovery: dict[str, Any],
    client_id: str,
    expected_nonce: str,
) -> dict[str, Any]:
    header = jwt.get_unverified_header(id_token)
    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in ALLOWED_ID_TOKEN_ALGS:
        raise ValueError(f"Unsupported ID token algorithm: {alg!r}")
    kid = header.get("kid")
    jwks_uri = discovery["jwks_uri"]
    keys = await _fetch_jwks(jwks_uri)
    jwk_dict = _select_jwk(keys, kid)
    refreshed = False
    if jwk_dict is None:
        keys = await _fetch_jwks(jwks_uri, force=True)
        refreshed = True
        jwk_dict = _select_jwk(keys, kid)
    if jwk_dict is None:
        raise ValueError("No matching JWK found for ID token.")

    try:
        signing_key = jwt.PyJWK.from_dict(jwk_dict).key
        claims = jwt.decode(
            id_token,
            key=signing_key,
            algorithms=[alg],
            audience=client_id,
            issuer=discovery["issuer"],
            options={"require": ["sub", "exp", "iat"]},
        )
    except jwt.InvalidSignatureError:
        if refreshed:
            raise
        keys = await _fetch_jwks(jwks_uri, force=True)
        jwk_dict = _select_jwk(keys, kid)
        if jwk_dict is None:
            raise ValueError("No matching JWK found for ID token.") from None
        signing_key = jwt.PyJWK.from_dict(jwk_dict).key
        claims = jwt.decode(
            id_token,
            key=signing_key,
            algorithms=[alg],
            audience=client_id,
            issuer=discovery["issuer"],
            options={"require": ["sub", "exp", "iat"]},
        )
    if not hmac.compare_digest(str(claims.get("nonce", "")), expected_nonce):
        raise ValueError("ID token nonce mismatch.")
    return claims


def _claim_email(db, member_id: str, email: str, now_iso: str) -> None:
    db.execute(
        """INSERT INTO member_emails (email, member_id)
           VALUES (?, ?)
           ON CONFLICT (email) DO NOTHING""",
        (email, member_id),
    )
    owner = _dict_one(
        db.execute("SELECT member_id FROM member_emails WHERE email = ?", (email,))
    )
    if not owner or owner["member_id"] != member_id:
        return
    db.execute(
        """UPDATE members
           SET contact_email = COALESCE(contact_email, ?), updated_at = ?
           WHERE id = ?""",
        (email, now_iso, member_id),
    )
    db.execute(
        """UPDATE print_submissions
           SET member_id = ?, updated_at = ?
           WHERE member_id IS NULL AND lower(trim(email)) = ?""",
        (member_id, now_iso, email),
    )


def _upsert_identity(
    db,
    provider: Literal["hive", "purduehackers"],
    subject: str,
    email: str | None,
    now_iso: str,
) -> tuple[str, bool]:
    existing = _dict_one(
        db.execute(
            """SELECT member_id FROM member_identities
               WHERE provider = ? AND subject = ?""",
            (provider, subject),
        )
    )
    member_id = existing["member_id"] if existing else None
    if not member_id and email:
        email_owner = _dict_one(
            db.execute(
                """SELECT member_id FROM member_emails
                   WHERE email = ?
                     AND (? = 'hive' OR NOT EXISTS (
                         SELECT 1 FROM member_identities
                         WHERE member_id = member_emails.member_id
                           AND provider = 'purduehackers'
                     ))""",
                (email, provider),
            )
        )
        member_id = email_owner["member_id"] if email_owner else None
    if not member_id:
        member_id = str(uuid4())
        db.execute(
            "INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)",
            (member_id, now_iso, now_iso),
        )
    if existing is None:
        db.execute(
            """INSERT INTO member_identities (provider, subject, member_id)
               VALUES (?, ?, ?)""",
            (provider, subject, member_id),
        )
    if email:
        _claim_email(db, member_id, email, now_iso)
    return member_id, existing is not None


def _create_member_session(
    db,
    provider: str,
    subject: str,
    organizer: bool,
    previous_token: str | None,
) -> tuple[str, str, str]:
    now = datetime.now(UTC)
    now_iso = _utc_iso(now)
    db.execute("DELETE FROM member_sessions WHERE expires_at <= ?", (now_iso,))
    if previous_token:
        db.execute(
            "DELETE FROM member_sessions WHERE token_hash = ?",
            (_digest_hex(previous_token),),
        )
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    expires = now + timedelta(hours=SESSION_HOURS)
    expires_iso = _utc_iso(expires)
    db.execute(
        """INSERT INTO member_sessions
               (token_hash, provider, subject, organizer, csrf_hash, expires_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            _digest_hex(token),
            provider,
            subject,
            int(organizer),
            _digest_hex(csrf),
            expires_iso,
            now_iso,
        ),
    )
    return token, csrf, expires_iso


def _set_session_cookies(
    response: Response, token: str, csrf: str, request: Request | None = None
) -> None:
    secure = cookie_secure(request)
    max_age = SESSION_HOURS * 3600
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        httponly=False,
        secure=secure,
        samesite="lax",
        max_age=max_age,
        path="/",
    )


def get_current_member(
    request: Request, token: str | None
) -> dict[str, Any] | None:
    if not token:
        return None
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        row = _dict_one(
            db.execute(
                """SELECT m.id AS id,
                          s.provider AS provider,
                          s.subject AS subject,
                          s.organizer AS organizer,
                          COALESCE(
                              CASE WHEN s.provider = 'purduehackers' THEN mi.verified_email END,
                              m.contact_email
                          ) AS email,
                          mi.display_name AS display_name,
                          mi.role AS role,
                          s.csrf_hash AS csrf_hash,
                          s.expires_at AS expires_at
                   FROM member_sessions s
                   JOIN member_identities mi
                     ON mi.provider = s.provider AND mi.subject = s.subject
                   JOIN members m
                     ON m.id = mi.member_id
                   WHERE s.token_hash = ?
                     AND s.expires_at > ?
                     AND mi.active = 1
                     AND (
                         s.provider = 'purduehackers'
                         OR s.organizer = 1
                         OR EXISTS (
                             SELECT 1 FROM hive_whitelist w WHERE w.email = s.subject
                         )
                     )""",
                (_digest_hex(token), now_iso),
            )
        )
    if not row:
        return None
    row["organizer"] = bool(row["organizer"])
    return row


def _send_member_link_email(
    to_email: str, subject: str, body: str, link_url: str
) -> None:
    escaped_link = html.escape(link_url, quote=True)
    html_body = (
        "<div>"
        + "".join(
            f"<p>{html.escape(line)}</p>"
            for line in body.splitlines()
            if line.strip() and line.strip() != link_url
        )
        + f'<p><a href="{escaped_link}">{html.escape(link_url)}</a></p>'
        + "</div>"
    )
    if not send_email(
        to_email=to_email,
        subject=subject,
        text_body=body,
        html_body=html_body,
    ):
        if os.environ.get("LOG_MAGIC_LINKS") == "1":
            LOG.warning(
                "Email sending not configured; sign-in link for %s: %s",
                to_email,
                link_url,
            )
        else:
            LOG.warning(
                "Email sending not configured; suppressed sign-in link for %s",
                to_email,
            )


class HiveLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    email: str = Field(min_length=1, max_length=254)
    next: str | None = Field(default=None, max_length=200)


class HiveRedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    token: str = Field(min_length=1, max_length=128)


@router.get("/me")
def me(
    request: Request,
    response: Response,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    member = get_current_member(request, token)
    if member is None:
        return {"authenticated": False, "member": None}
    return {
        "authenticated": True,
        "member": {
            "id": member["id"],
            "provider": member["provider"],
            "subject": member["subject"],
            "email": member["email"],
            "display_name": member["display_name"],
            "organizer": member["organizer"],
            "role": member["role"],
        },
        "expires_at": member["expires_at"],
    }


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> None:
    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "frontend_origins", ())
    if origin and allowed and origin not in allowed:
        raise HTTPException(403, "Untrusted request origin.")

    db_url, auth_token = _database_config(request)
    if token:
        now_iso = _utc_iso()
        with open_db(db_url, auth_token=auth_token) as db:
            session_row = _dict_one(
                db.execute(
                    """SELECT csrf_hash FROM member_sessions
                       WHERE token_hash = ? AND expires_at > ?""",
                    (_digest_hex(token), now_iso),
                )
            )
            if session_row is not None:
                if (
                    not csrf_header
                    or not csrf_cookie
                    or not hmac.compare_digest(csrf_header, csrf_cookie)
                ):
                    raise HTTPException(403, "CSRF validation failed.")
                csrf_hash = session_row.get("csrf_hash")
                if not csrf_hash or not hmac.compare_digest(
                    _digest_hex(csrf_header), csrf_hash
                ):
                    raise HTTPException(403, "CSRF validation failed.")
            db.execute(
                "DELETE FROM member_sessions WHERE token_hash = ?",
                (_digest_hex(token),),
            )
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


@router.get("/id/start")
async def id_start(
    request: Request,
    next: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    issuer, client_id, _ = _oidc_settings()
    try:
        discovery = await _discover_oidc(issuer)
    except (httpx.HTTPError, ValueError) as exc:
        LOG.error("OIDC discovery failed: %s", exc)
        raise HTTPException(502, "Purdue Hackers ID is temporarily unavailable.") from None

    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    destination = after_sign_in(next)
    callback_url = _callback_url(request)

    params = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": callback_url,
            "scope": SCOPES,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": state,
            "nonce": nonce,
        }
    )
    separator = "&" if "?" in discovery["authorization_endpoint"] else "?"
    auth_url = f"{discovery['authorization_endpoint']}{separator}{params}"

    redirect = RedirectResponse(auth_url, status_code=303)
    secure = cookie_secure(request)
    redirect.set_cookie(
        TRANSACTION_COOKIE,
        _sign_transaction(
            {
                "verifier": verifier,
                "state": state,
                "nonce": nonce,
                "next": destination,
                "redirect_uri": callback_url,
            }
        ),
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=TRANSACTION_MAX_AGE,
        path=TRANSACTION_PATH,
    )
    return redirect


@router.get("/id/callback")
async def id_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    iss: str | None = None,
    error: str | None = None,
    transaction_cookie: Annotated[str | None, Cookie(alias=TRANSACTION_COOKIE)] = None,
    previous_token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> RedirectResponse:
    frontend = _frontend_origin(request)
    next_path = "/"
    tx_data = _verify_transaction(transaction_cookie)
    if tx_data is not None:
        next_path = after_sign_in(tx_data.get("next"))

    try:
        if error:
            raise ValueError(f"Provider returned error: {error}")
        if not tx_data:
            raise ValueError("Missing or invalid OIDC transaction cookie.")
        verifier = tx_data.get("verifier")
        expected_state = tx_data.get("state")
        expected_nonce = tx_data.get("nonce")
        if not all(
            isinstance(v, str) and v for v in (verifier, expected_state, expected_nonce)
        ):
            raise ValueError("Incomplete OIDC transaction state.")
        if not code or not state or not hmac.compare_digest(state, expected_state):
            raise ValueError("OIDC state mismatch or missing authorization code.")

        issuer, client_id, client_secret = _oidc_settings()
        discovery = await _discover_oidc(issuer)
        if iss is not None and iss != discovery["issuer"]:
            raise ValueError("OIDC issuer parameter mismatch.")

        redirect_uri = tx_data.get("redirect_uri")
        if not isinstance(redirect_uri, str) or not redirect_uri:
            redirect_uri = _callback_url(request)

        token_payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        if client_secret:
            token_auth: httpx.Auth | None = httpx.BasicAuth(
                quote(client_id, safe=""), quote(client_secret, safe="")
            )
        else:
            token_payload["client_id"] = client_id
            token_auth = None

        async with httpx.AsyncClient(timeout=10.0) as client:
            token_resp = await client.post(
                discovery["token_endpoint"], data=token_payload, auth=token_auth
            )
            if token_resp.is_error:
                LOG.warning(
                    "OIDC token endpoint returned %s: %s",
                    token_resp.status_code,
                    token_resp.text[:500],
                )
            token_resp.raise_for_status()
            token_data = token_resp.json()

        id_token = token_data.get("id_token")
        access_token = token_data.get("access_token")
        if not isinstance(id_token, str) or not isinstance(access_token, str):
            raise TypeError("Token response missing id_token or access_token.")

        claims = await _verify_id_token(
            id_token, discovery, client_id, expected_nonce
        )
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise ValueError("Purdue Hackers ID did not return a subject.")

        async with httpx.AsyncClient(timeout=10.0) as client:
            info_resp = await client.get(
                discovery["userinfo_endpoint"],
                headers={"Authorization": f"Bearer {access_token}"},
            )
            info_resp.raise_for_status()
            info = info_resp.json()

        if info.get("sub") and info.get("sub") != subject:
            raise ValueError("UserInfo subject does not match ID token subject.")

        verified_email = (
            _normalize_email(info.get("email"))
            if info.get("email_verified") is True
            else None
        )
        roles = info.get("roles")
        organizer = isinstance(roles, list) and "organizer" in roles

        raw_name = (
            info.get("name")
            or " ".join(
                part
                for part in (info.get("given_name"), info.get("family_name"))
                if isinstance(part, str) and part.strip()
            )
            or info.get("preferred_username")
        )
        display_name = (
            raw_name.strip()[:100]
            if isinstance(raw_name, str) and raw_name.strip()
            else None
        )

        db_url, auth_token = _database_config(request)
        now_iso = _utc_iso()

        def _persist_phid_login() -> tuple[str, str, str]:
            with open_db(db_url, auth_token=auth_token) as db:
                existing_identity = _dict_one(
                    db.execute(
                        """SELECT active, role FROM member_identities
                           WHERE provider = 'purduehackers' AND subject = ?""",
                        (subject,),
                    )
                )
                if existing_identity is not None and not existing_identity["active"]:
                    raise ValueError("Purdue Hackers ID account is deactivated.")
                _upsert_identity(db, "purduehackers", subject, verified_email, now_iso)
                org_flag = int(organizer)
                db.execute(
                    """UPDATE member_identities
                       SET verified_email = ?,
                           display_name = COALESCE(?, display_name),
                           organizer = ?,
                           role = CASE
                               WHEN role = 'admin' AND ? = 1 THEN 'admin'
                               WHEN ? = 1 THEN 'operator'
                               ELSE NULL
                           END
                       WHERE provider = 'purduehackers' AND subject = ?""",
                    (
                        verified_email,
                        display_name,
                        org_flag,
                        org_flag,
                        org_flag,
                        subject,
                    ),
                )
                if not organizer:
                    db.execute(
                        """UPDATE member_sessions
                           SET organizer = 0
                           WHERE provider = 'purduehackers' AND subject = ?""",
                        (subject,),
                    )
                return _create_member_session(
                    db, "purduehackers", subject, organizer, previous_token
                )

        token, csrf, _ = await run_in_threadpool(_persist_phid_login)

        destination = "/" if next_path == "/operators" and not organizer else next_path
        redirect = RedirectResponse(f"{frontend}{destination}", status_code=303)
        redirect.delete_cookie(TRANSACTION_COOKIE, path=TRANSACTION_PATH)
        _set_session_cookies(redirect, token, csrf, request)
        return redirect
    except Exception as exc:  # noqa: BLE001
        LOG.warning("Purdue Hackers ID callback failed: %s", exc)
        redirect = RedirectResponse(
            f"{frontend}/sign-in?id_error=1&next={quote(next_path, safe='')}",
            status_code=303,
        )
        redirect.delete_cookie(TRANSACTION_COOKIE, path=TRANSACTION_PATH)
        return redirect


def _deliver_hive_link_email_bg(
    db_url: str,
    auth_token: str | None,
    token_hash: str,
    email: str,
    subject: str,
    body: str,
    link_url: str,
) -> None:
    try:
        _send_member_link_email(email, subject, body, link_url)
    except Exception as exc:  # noqa: BLE001
        LOG.error("Failed to send HIVE sign-in email (%s)", type(exc).__name__)
        try:
            with open_db(db_url, auth_token=auth_token) as db:
                db.execute(
                    "DELETE FROM member_links WHERE token_hash = ?", (token_hash,)
                )
        except Exception:  # noqa: BLE001
            LOG.error("Failed to clean up unsent HIVE link token.")


@router.post("/hive/link")
def request_hive_link(
    payload: HiveLinkRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    token_cookie: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> dict[str, bool]:
    verify_origin(request)
    rate_limit = parse_rate_limit("RATE_LIMIT_HIVE_LINK_PER_MIN", 10)
    check_rate_limit(request, "hive_link", rate_limit)

    email = _purdue_email(payload.email)
    if not email:
        raise HTTPException(400, "Enter a valid @purdue.edu email address.")

    member = get_current_member(request, token_cookie)
    if member is not None:
        verify_csrf_double_submit(csrf_header, csrf_cookie, member.get("csrf_hash"))

    db_url, auth_token = _database_config(request)
    token = secrets.token_hex(32)
    token_hash = _digest_hex(token)
    now = datetime.now(UTC)
    now_iso = _utc_iso(now)
    expires_iso = _utc_iso(now + timedelta(minutes=LINK_MINUTES))

    with open_db(db_url, auth_token=auth_token) as db:
        db.execute("DELETE FROM member_links WHERE expires_at <= ?", (now_iso,))
        if member is None:
            whitelisted = _dict_one(
                db.execute("SELECT email FROM hive_whitelist WHERE email = ?", (email,))
            )
            if whitelisted is None:
                return {"ok": True}
        db.execute(
            """INSERT INTO member_links
                   (token_hash, email, member_id, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                token_hash,
                email,
                member["id"] if member else None,
                expires_iso,
                now_iso,
            ),
        )

    frontend = _frontend_origin(request)
    link_url = f"{frontend}/sign-in/email?token={token}"
    if member is None and payload.next:
        dest = hive_sign_in_destination(payload.next)
        link_url = f"{link_url}&next={quote(dest, safe='')}"

    subject = "Link your email to PrintHive" if member else "Sign in to PrintHive"
    action_text = "link your email" if member else "sign in"
    body = (
        f"Open this link to {action_text} within 15 minutes:\n"
        f"{link_url}\n\n"
        "If you did not request this, ignore this email."
    )
    background_tasks.add_task(
        _deliver_hive_link_email_bg,
        db_url,
        auth_token,
        token_hash,
        email,
        subject,
        body,
        link_url,
    )
    return {"ok": True}


@router.get("/hive/link")
def preview_hive_link(
    request: Request,
    token: Annotated[str, Query(min_length=1, max_length=128)],
) -> dict[str, Any]:
    if not _TOKEN_RE.match(token):
        raise HTTPException(410, "This link is invalid, expired, or was already used.")
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        row = _dict_one(
            db.execute(
                """SELECT email, member_id FROM member_links
                   WHERE token_hash = ? AND expires_at > ?""",
                (_digest_hex(token), now_iso),
            )
        )
    if row is None:
        raise HTTPException(410, "This link is invalid, expired, or was already used.")
    return {"email": row["email"], "linking": bool(row["member_id"])}


@router.post("/hive/redeem")
def redeem_hive_link(
    payload: HiveRedeemRequest,
    request: Request,
    response: Response,
    token_cookie: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> dict[str, Any]:
    verify_origin(request)
    if not _TOKEN_RE.match(payload.token):
        raise HTTPException(400, "This link is invalid.")

    member = get_current_member(request, token_cookie)
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    session_bundle: tuple[str, str, str] | None = None

    with open_db(db_url, auth_token=auth_token) as db:
        peek = _dict_one(
            db.execute(
                """SELECT email, member_id FROM member_links
                   WHERE token_hash = ? AND expires_at > ?""",
                (_digest_hex(payload.token), now_iso),
            )
        )
        if peek is not None and peek["member_id"] and member is not None:
            verify_csrf_double_submit(csrf_header, csrf_cookie, member.get("csrf_hash"))

        link = _dict_one(
            db.execute(
                """DELETE FROM member_links
                   WHERE token_hash = ? AND expires_at > ?
                   RETURNING email, member_id""",
                (_digest_hex(payload.token), now_iso),
            )
        )
        if link is None:
            raise HTTPException(410, "This link has expired or was already used.")

        email = link["email"]
        link_member_id = link["member_id"]
        if not link_member_id:
            whitelisted = _dict_one(
                db.execute("SELECT email FROM hive_whitelist WHERE email = ?", (email,))
            )
            if whitelisted is None:
                raise HTTPException(403, "This email no longer has HIVE sign-in access.")
            _upsert_identity(db, "hive", email, email, now_iso)
            session_bundle = _create_member_session(
                db, "hive", email, False, token_cookie
            )
        else:
            if not member or member["id"] != link_member_id:
                raise HTTPException(
                    403,
                    "Open this link while signed in to the account that requested it.",
                )
            owner = _dict_one(
                db.execute(
                    "SELECT member_id FROM member_emails WHERE email = ?", (email,)
                )
            )
            if owner and owner["member_id"] != member["id"]:
                owner_id = owner["member_id"]
                has_ph_id = _dict_one(
                    db.execute(
                        """SELECT 1 AS found FROM member_identities
                           WHERE member_id = ? AND provider = 'purduehackers'""",
                        (owner_id,),
                    )
                )
                if member["provider"] != "purduehackers" or has_ph_id is not None:
                    raise HTTPException(
                        409,
                        "That email belongs to another Purdue Hackers ID account. Ask an organizer to link a specific print.",
                    )
                db.execute(
                    "UPDATE member_identities SET member_id = ? WHERE member_id = ?",
                    (member["id"], owner_id),
                )
                db.execute(
                    "UPDATE member_emails SET member_id = ? WHERE member_id = ?",
                    (member["id"], owner_id),
                )
                db.execute(
                    "UPDATE print_submissions SET member_id = ?, updated_at = ? WHERE member_id = ?",
                    (member["id"], now_iso, owner_id),
                )
                db.execute("DELETE FROM member_links WHERE member_id = ?", (owner_id,))
                db.execute("DELETE FROM members WHERE id = ?", (owner_id,))
            _claim_email(db, member["id"], email, now_iso)

    if session_bundle is not None:
        token, csrf, _ = session_bundle
        _set_session_cookies(response, token, csrf, request)
        return {"result": "signed-in", "email": email}
    return {"result": "linked", "email": email}
