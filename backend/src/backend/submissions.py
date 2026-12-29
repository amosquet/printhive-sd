"""HTTP intake for print requests and their original model files."""

import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

import libsql
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StringConstraints,
    ValidationError,
)
from starlette.datastructures import UploadFile

from .db import get_database_config, open_db
from .member_auth import get_current_member
from .member_auth import router as auth_router
from .my_prints_api import router as my_prints_router
from .operator_api import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    check_rate_limit,
    parse_rate_limit,
    seed_operator_defaults,
    verify_csrf_double_submit,
    verify_origin,
)
from .operator_api import router as operator_router
from .operator_approvals import router as operator_approvals_router
from .operator_settings import router as settings_router
from .operator_settings import seed_material_defaults

MAX_FILES = 10
MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_METADATA_BYTES = 32 * 1024
MAX_REQUEST_BYTES = MAX_FILES * MAX_FILE_BYTES + 256 * 1024
LOG = logging.getLogger(__name__)


class PartSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: Literal["draft", "standard", "high_strength"]
    material: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)
    ]
    color: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)
    ]
    supports: Literal["operator", "none", "tree", "normal"]
    supportAngle: int | None = Field(ge=0, le=90)
    units: Literal["mm", "m", "in"]
    scalePercent: FiniteFloat = Field(ge=0.01, le=10000)
    copies: int = Field(ge=1, le=5)
    mirror: bool
    rotation: list[FiniteFloat] = Field(min_length=9, max_length=9)


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: UUID
    title: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    notes: str = Field(max_length=5000)
    parts: list[PartSettings] = Field(min_length=1, max_length=MAX_FILES)


class Receipt(BaseModel):
    id: UUID
    status: Literal["submitted"] = "submitted"


def _utc_now_iso() -> str:
    return (
        datetime.now(UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def store_submission(
    database_url: str,
    details: Submission,
    files: list[UploadFile],
    auth_token: str | None = None,
    member_id: str | None = None,
) -> Receipt:
    resolved_email = (details.email or "").strip()
    if not resolved_email:
        raise ValueError("Resolved submission email must not be empty.")
    fingerprint = sha256(details.model_dump_json().encode())
    part_digests: list[tuple[str, int]] = []
    for upload in files:
        fingerprint.update((upload.filename or "").encode() + b"\0")
        file_digest = sha256()
        file_size = 0
        while chunk := upload.file.read(1024 * 1024):
            file_digest.update(chunk)
            file_size += len(chunk)
        fingerprint.update(file_digest.digest())
        part_digests.append((file_digest.hexdigest(), file_size))
        upload.file.seek(0)
    request_hash = fingerprint.hexdigest()
    now = _utc_now_iso()
    submission_id = str(details.id)

    with open_db(database_url, auth_token=auth_token) as db:
        saved = db.execute(
            """INSERT INTO print_submissions
                   (id, member_id, title, email, notes, request_hash, status, priority, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'submitted', 0, ?, ?)
               ON CONFLICT (id) DO NOTHING RETURNING id""",
            (
                submission_id,
                member_id,
                details.title,
                resolved_email,
                details.notes,
                request_hash,
                now,
                now,
            ),
        ).fetchone()
        if saved is None:
            existing = db.execute(
                "SELECT request_hash FROM print_submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            if existing is None or existing[0] != request_hash:
                raise HTTPException(
                    409, "This submission ID already belongs to a different request."
                )
            return Receipt(id=details.id)

        for position, (settings, upload, (file_sha256, file_size)) in enumerate(
            zip(details.parts, files, part_digests, strict=True)
        ):
            db.execute(
                """INSERT INTO print_submission_parts
                       (id, submission_id, position, filename, file_size_bytes,
                        file_sha256, model, profile, material, color, supports,
                        support_angle, units, scale_percent, copies, mirror,
                        rotation, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid4()),
                    submission_id,
                    position,
                    upload.filename or "",
                    file_size,
                    file_sha256,
                    upload.file.read(),
                    settings.profile,
                    settings.material,
                    settings.color,
                    settings.supports,
                    settings.supportAngle,
                    settings.units,
                    settings.scalePercent,
                    settings.copies,
                    int(settings.mirror),
                    json.dumps(settings.rotation),
                    now,
                ),
            )
    return Receipt(id=details.id)


def create_app() -> FastAPI:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    database_url, auth_token = get_database_config()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        def check_database() -> None:
            with open_db(database_url, auth_token=auth_token) as db:
                db.execute("SELECT id FROM print_submissions LIMIT 0")
                db.execute("SELECT id FROM print_submission_parts LIMIT 0")
                db.execute("SELECT id FROM printers LIMIT 0")
                db.execute("SELECT id FROM dispatch_batches LIMIT 0")
                db.execute("SELECT code FROM cubbies LIMIT 0")
                db.execute("SELECT id FROM materials LIMIT 0")
                db.execute("SELECT id FROM material_colors LIMIT 0")
                seed_operator_defaults(db)
                seed_material_defaults(db)

        try:
            await run_in_threadpool(check_database)
        except (libsql.Error, OSError, ValueError):
            raise RuntimeError(
                "Unable to reach the print tables. Check TURSO_DATABASE_URL / TURSO_AUTH_TOKEN and apply the Drizzle schema."
            ) from None
        yield

    app = FastAPI(title="PrintHive Submission API", lifespan=lifespan)
    origins = os.environ.get(
        "FRONTEND_ORIGINS", "http://localhost:4321,http://127.0.0.1:4321"
    )
    allowed_origins = [
        origin.strip() for origin in origins.split(",") if origin.strip()
    ]
    app.state.database_url = database_url
    app.state.auth_token = auth_token
    app.state.frontend_origins = tuple(allowed_origins)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-CSRF-Token"],
    )
    app.include_router(operator_router)
    app.include_router(operator_approvals_router)
    app.include_router(auth_router)
    app.include_router(settings_router)
    app.include_router(my_prints_router)

    @app.exception_handler(libsql.Error)
    async def handle_libsql_error(_request: Request, exc: libsql.Error) -> JSONResponse:
        LOG.error("Unhandled database error (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=503,
            content={"detail": "The database is temporarily unavailable."},
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/prints", response_model=Receipt, status_code=201)
    async def submit_print(request: Request) -> Receipt:
        rate_limit = parse_rate_limit("RATE_LIMIT_PRINTS_PER_MIN", 60)
        check_rate_limit(request, "prints", rate_limit)

        member = await run_in_threadpool(
            get_current_member, request, request.cookies.get(SESSION_COOKIE)
        )
        if member is None:
            raise HTTPException(401, "Sign in to submit a print.")
        verify_origin(request)
        verify_csrf_double_submit(
            request.headers.get("x-csrf-token"),
            request.cookies.get(CSRF_COOKIE),
            member.get("csrf_hash"),
        )

        length = request.headers.get("content-length", "")
        if not length.isascii() or not length.isdecimal() or len(length) > 12:
            raise HTTPException(
                411, "Send a Content-Length header with the model upload."
            )
        if int(length) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "The print submission is too large.")
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip()
            != "multipart/form-data"
        ):
            raise HTTPException(
                415, "Send the metadata and models as multipart form data."
            )

        async with request.form(
            max_files=MAX_FILES, max_fields=1, max_part_size=MAX_METADATA_BYTES
        ) as form:
            metadata = form.get("submission")
            files = form.getlist("models")
            if not isinstance(metadata, str) or not all(
                isinstance(file, UploadFile) for file in files
            ):
                raise HTTPException(422, "Include submission metadata and model files.")
            try:
                details = Submission.model_validate_json(metadata)
            except ValidationError:
                raise HTTPException(
                    422, "Check your Purdue email, print title, and part settings."
                ) from None
            resolved_email = (
                (member.get("email") or "").strip().lower()
                or (details.email or "").strip().lower()
                or str(member["subject"])
            )
            details = details.model_copy(update={"email": resolved_email})
            member_id: str | None = member["id"]
            if len(details.parts) != len(files):
                raise HTTPException(
                    422, "Include one settings entry for each uploaded file."
                )
            for upload in files:
                name = upload.filename or ""
                if len(name) > 255 or any(char in name for char in ("/", "\\", "\0")):
                    raise HTTPException(422, "Use a valid model filename.")
                if Path(name).suffix.lower() not in {".stl", ".obj"}:
                    raise HTTPException(422, "Upload STL or OBJ files.")
                if not upload.size:
                    raise HTTPException(422, "Upload non-empty model files.")
                if upload.size > MAX_FILE_BYTES:
                    raise HTTPException(413, "Each model must be 500 MB or smaller.")
            try:
                return await run_in_threadpool(
                    store_submission, database_url, details, files, auth_token, member_id
                )
            except (libsql.Error, OSError, ValueError) as error:
                LOG.error("Unable to save print submission (%s)", type(error).__name__)
                raise HTTPException(
                    503, "The print database is unavailable. Try submitting again."
                ) from None

    return app
