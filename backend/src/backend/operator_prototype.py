"""Small, explicitly simulated backend for the Figma operator prototype."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import os
import time
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

COOKIE = "printhive_operator_prototype"
STATE_ID = "figma-demo"
router = APIRouter(prefix="/api/operator-prototype", tags=["operator prototype"])


def initial_state() -> dict:
    """Return a fresh copy of the deterministic Figma demo state."""

    return {
        "operator": {"username": "demo.operator", "display_name": "Artus M."},
        "shift": {"label": "2:00–6:00 PM", "overnight": "6:00 PM–9:00 AM"},
        "task": {
            "id": "demo-plate-1",
            "version": 1,
            "printer_id": "bambu-h2d-pro",
            "printer_name": "Bambu H2D Pro",
            "title": "Phone stand + Cable clip ×2",
            "finished_label": "4:43 PM",
            "parts": [
                {
                    "id": "part-a",
                    "label": "A",
                    "title": "Phone stand",
                    "filename": "phone_stand.stl",
                    "email": "pete@purdue.edu",
                    "cubby_code": "B-04",
                    "outcome": None,
                    "x": 12,
                    "y": 20,
                },
                {
                    "id": "part-b",
                    "label": "B",
                    "title": "Cable clip ×2",
                    "filename": "cable_clip.stl",
                    "email": "lee@purdue.edu",
                    "cubby_code": "B-05",
                    "outcome": None,
                    "x": 52,
                    "y": 48,
                },
            ],
        },
        "next_job": {
            "title": "Drone arm ×3",
            "material": "PLA black",
            "duration": "1 h 05 m",
            "ready_label": "~5:50 PM",
        },
        "printers": [
            {
                "id": "bambu-h2d-pro",
                "name": "Bambu H2D Pro",
                "manufacturer": "Bambu Lab",
                "state": "finished_needs_clearing",
                "progress": None,
                "nozzle_c": 38,
                "bed_c": 34,
                "build_volume": "350 × 320 × 325",
            },
            {
                "id": "prusa-core-one-plus",
                "name": "Prusa Core ONE+",
                "manufacturer": "Prusa Research",
                "state": "printing",
                "progress": 96,
                "nozzle_c": 215,
                "bed_c": 60,
                "build_volume": "250 × 220 × 270",
            },
        ],
        "completed": [
            {
                "part_id": "history-1",
                "title": "Bracket v1",
                "email": "aschen@purdue.edu",
                "printer": "Prusa Core ONE+",
                "finished": "1:12 PM",
                "cleared_by": "Artus M.",
                "cubby": "A-02",
                "status": "picked_up",
            }
        ],
        "notices": [],
    }


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class ActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "record_part_outcome",
        "complete_clearance",
        "take_offline",
        "mark_picked_up",
        "reset_demo",
    ]
    expected_version: int | None = Field(default=None, ge=1)
    part_id: str | None = None
    printer_id: str | None = None
    outcome: Literal["success", "bed_adhesion", "filament", "model"] | None = None
    printer_action: Literal["start_next", "hold", "offline"] | None = None
    checklist_complete: bool | None = None


def apply_action(state: dict, action: ActionRequest) -> dict:
    """Apply one simulated operator action to a copied state document."""

    updated = copy.deepcopy(state)
    if action.action == "reset_demo":
        return initial_state()
    if action.action == "record_part_outcome":
        task = updated.get("task")
        if not task or action.expected_version != task["version"]:
            raise ValueError("This task changed. Refresh and try again.")
        part = next((item for item in task["parts"] if item["id"] == action.part_id), None)
        if not part or action.outcome is None:
            raise ValueError("Choose a part and outcome.")
        part["outcome"] = action.outcome
        task["version"] += 1
        return updated
    if action.action == "complete_clearance":
        task = updated.get("task")
        if not task or action.expected_version != task["version"]:
            raise ValueError("This task changed. Refresh and try again.")
        if not action.checklist_complete or not all(part["outcome"] for part in task["parts"]):
            raise ValueError("Record every part and complete the safety checklist.")
        if action.printer_action is None:
            raise ValueError("Choose what the printer should do next.")
        for part in task["parts"]:
            status = (
                "ready_for_pickup"
                if part["outcome"] == "success"
                else "needs_student_action"
                if part["outcome"] == "model"
                else "requeued"
            )
            updated["completed"].insert(
                0,
                {
                    "part_id": part["id"],
                    "title": part["title"],
                    "email": part["email"],
                    "printer": task["printer_name"],
                    "finished": task["finished_label"],
                    "cleared_by": updated["operator"]["display_name"],
                    "cubby": part["cubby_code"] if status == "ready_for_pickup" else "—",
                    "status": status,
                },
            )
            updated["notices"].append({"part_id": part["id"], "status": status})
        printer = next(item for item in updated["printers"] if item["id"] == task["printer_id"])
        printer["state"] = {
            "start_next": "printing",
            "hold": "held",
            "offline": "maintenance",
        }[action.printer_action]
        printer["progress"] = 2 if action.printer_action == "start_next" else None
        updated["task"] = None
        return updated
    if action.action == "take_offline":
        printer = next(
            (item for item in updated["printers"] if item["id"] == action.printer_id),
            None,
        )
        if not printer:
            raise ValueError("Printer not found.")
        printer["state"] = "maintenance"
        printer["progress"] = None
        return updated
    if action.action == "mark_picked_up":
        part = next(
            (item for item in updated["completed"] if item["part_id"] == action.part_id),
            None,
        )
        if not part or part["status"] != "ready_for_pickup":
            raise ValueError("This part is not ready for pickup.")
        part["status"] = "picked_up"
        return updated
    raise ValueError("Unsupported prototype action.")


def _secret() -> bytes:
    return os.environ.get("OPERATOR_PROTOTYPE_SECRET", "local-figma-prototype").encode()


def _session_token(username: str) -> str:
    payload = f"{username}|{int(time.time()) + 8 * 3600}"
    signature = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{signature}".encode()).decode()


def _session_username(token: str) -> str | None:
    try:
        username, expires, signature = base64.urlsafe_b64decode(token).decode().split("|", 2)
        payload = f"{username}|{expires}"
        expected = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
        if int(expires) <= int(time.time()) or not hmac.compare_digest(signature, expected):
            return None
        return username
    except (ValueError, UnicodeDecodeError):
        return None


def _database_url(request: Request) -> str:
    return request.app.state.database_url


def current_operator(
    token: Annotated[str | None, Cookie(alias=COOKIE)] = None,
) -> str:
    username = _session_username(token or "")
    if not username:
        raise HTTPException(401, "Prototype operator sign-in required.")
    return username


def _read_state(database_url: str) -> tuple[dict, int]:
    with psycopg.connect(database_url, row_factory=dict_row) as db:
        row = db.execute(
            "SELECT payload, version FROM operator_prototype_state WHERE id = %s",
            (STATE_ID,),
        ).fetchone()
        if row:
            return row["payload"], row["version"]
        state = initial_state()
        db.execute(
            "INSERT INTO operator_prototype_state(id, payload) VALUES (%s, %s)",
            (STATE_ID, Jsonb(state)),
        )
        return state, 1


@router.post("/login")
def login(payload: LoginRequest, response: Response) -> dict:
    username = os.environ.get("OPERATOR_PROTOTYPE_USERNAME", "demo.operator")
    password = os.environ.get("OPERATOR_PROTOTYPE_PASSWORD", "printhive-demo")
    if not hmac.compare_digest(payload.username, username) or not hmac.compare_digest(
        payload.password, password
    ):
        raise HTTPException(401, "Invalid prototype credentials.")
    response.set_cookie(COOKIE, _session_token(username), httponly=True, samesite="strict")
    return {"operator": initial_state()["operator"]}


@router.get("/session")
def session(_: Annotated[str, Depends(current_operator)]) -> dict:
    return {"operator": initial_state()["operator"]}


@router.delete("/session", status_code=204)
def logout(response: Response, _: Annotated[str, Depends(current_operator)]) -> None:
    response.delete_cookie(COOKIE)


@router.get("/state")
def state(request: Request, _: Annotated[str, Depends(current_operator)]) -> dict:
    payload, version = _read_state(_database_url(request))
    return {"state": payload, "version": version, "simulated": True}


@router.post("/actions")
def actions(
    payload: ActionRequest,
    request: Request,
    _: Annotated[str, Depends(current_operator)],
) -> dict:
    database_url = _database_url(request)
    with psycopg.connect(database_url, row_factory=dict_row) as db, db.transaction():
        row = db.execute(
            "SELECT payload, version FROM operator_prototype_state WHERE id = %s FOR UPDATE",
            (STATE_ID,),
        ).fetchone()
        current = row["payload"] if row else initial_state()
        try:
            updated = apply_action(current, payload)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        if row:
            version = db.execute(
                """UPDATE operator_prototype_state
                   SET payload = %s, version = version + 1, updated_at = now()
                   WHERE id = %s RETURNING version""",
                (Jsonb(updated), STATE_ID),
            ).fetchone()["version"]
        else:
            version = 1
            db.execute(
                "INSERT INTO operator_prototype_state(id, payload, version) VALUES (%s, %s, %s)",
                (STATE_ID, Jsonb(updated), version),
            )
    return {"state": updated, "version": version, "simulated": True}
