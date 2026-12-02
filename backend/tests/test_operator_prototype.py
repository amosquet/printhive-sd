"""Focused tests for the deliberately small Figma operator prototype."""

import pytest

from backend.operator_prototype import (
    ActionRequest,
    _session_token,
    _session_username,
    apply_action,
    initial_state,
)


def action(name: str, **values) -> ActionRequest:
    return ActionRequest(action=name, **values)


def test_prototype_session_token_is_signed(monkeypatch):
    monkeypatch.setenv("OPERATOR_PROTOTYPE_SECRET", "test-secret")
    token = _session_token("demo.operator")
    assert _session_username(token) == "demo.operator"
    assert _session_username(token[:-2] + "xx") is None


def test_initial_state_matches_the_figma_demo():
    state = initial_state()
    assert state["operator"]["display_name"] == "Artus M."
    assert state["task"]["printer_name"] == "Bambu H2D Pro"
    assert [part["cubby_code"] for part in state["task"]["parts"]] == [
        "B-04",
        "B-05",
    ]
    assert len(state["printers"]) == 2


def test_clearance_records_parts_and_starts_the_next_demo_job():
    state = initial_state()
    state = apply_action(
        state,
        action(
            "record_part_outcome",
            expected_version=1,
            part_id="part-a",
            outcome="success",
        ),
    )
    state = apply_action(
        state,
        action(
            "record_part_outcome",
            expected_version=2,
            part_id="part-b",
            outcome="bed_adhesion",
        ),
    )
    state = apply_action(
        state,
        action(
            "complete_clearance",
            expected_version=3,
            checklist_complete=True,
            printer_action="start_next",
        ),
    )
    assert state["task"] is None
    assert state["printers"][0]["state"] == "printing"
    assert state["printers"][0]["progress"] == 2
    assert state["completed"][0]["status"] == "requeued"
    assert state["completed"][1]["status"] == "ready_for_pickup"
    assert len(state["notices"]) == 2


def test_clearance_requires_every_part_and_the_checklist():
    state = initial_state()
    with pytest.raises(ValueError, match="Record every part"):
        apply_action(
            state,
            action(
                "complete_clearance",
                expected_version=1,
                checklist_complete=True,
                printer_action="start_next",
            ),
        )


def test_model_failure_returns_the_part_to_the_student():
    state = initial_state()
    state = apply_action(
        state,
        action(
            "record_part_outcome",
            expected_version=1,
            part_id="part-a",
            outcome="model",
        ),
    )
    state = apply_action(
        state,
        action(
            "record_part_outcome",
            expected_version=2,
            part_id="part-b",
            outcome="success",
        ),
    )
    state = apply_action(
        state,
        action(
            "complete_clearance",
            expected_version=3,
            checklist_complete=True,
            printer_action="start_next",
        ),
    )
    statuses = {part["part_id"]: part["status"] for part in state["completed"]}
    assert statuses["part-a"] == "needs_student_action"


@pytest.mark.parametrize(
    ("printer_action", "expected_state"),
    [("hold", "held"), ("offline", "maintenance")],
)
def test_clearance_can_hold_or_offline_the_demo_printer(
    printer_action: str, expected_state: str
):
    state = initial_state()
    for version, part_id in enumerate(("part-a", "part-b"), start=1):
        state = apply_action(
            state,
            action(
                "record_part_outcome",
                expected_version=version,
                part_id=part_id,
                outcome="success",
            ),
        )
    state = apply_action(
        state,
        action(
            "complete_clearance",
            expected_version=3,
            checklist_complete=True,
            printer_action=printer_action,
        ),
    )
    assert state["printers"][0]["state"] == expected_state


def test_pickup_offline_and_reset_actions():
    state = initial_state()
    state["completed"][0]["status"] = "ready_for_pickup"
    picked_up = apply_action(
        state, action("mark_picked_up", part_id="history-1")
    )
    assert picked_up["completed"][0]["status"] == "picked_up"
    offline = apply_action(
        picked_up,
        action("take_offline", printer_id="prusa-core-one-plus"),
    )
    assert offline["printers"][1]["state"] == "maintenance"
    assert apply_action(offline, action("reset_demo")) == initial_state()
