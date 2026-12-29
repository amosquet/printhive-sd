"""Unit tests for slice_worker validation, fencing, build-volume checks, and CLI."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from fixture_slicer import fixture_slice_stl

from backend import slice_worker
from backend.batching.stl import Mesh, write_binary_stl
from backend.db import apply_drizzle_migrations, open_db
from backend.slice_worker import (
    UnsupportedJob,
    _printer,
    _validate_part,
    main,
    process_one,
)
from backend.submissions import create_app


def _base_settings(**overrides) -> dict:
    settings = {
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
    settings.update(overrides)
    return settings


def _stl_bytes(tmp_path: Path, x: float, y: float, z: float) -> bytes:
    path = tmp_path / f"box_{x}_{y}_{z}.stl"
    mesh = Mesh(
        triangles=(
            ((0.0, 0.0, 0.0), (x, 0.0, 0.0), (0.0, y, 0.0)),
            ((0.0, 0.0, 0.0), (0.0, y, 0.0), (0.0, 0.0, z)),
        )
    )
    write_binary_stl(mesh, path)
    return path.read_bytes()


def _fixture_slicer(src, out, **_settings):
    return fixture_slice_stl(src, out)


@pytest.fixture
def turso_local_db(tmp_path, monkeypatch):
    db_path = tmp_path / "worker_unit.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return url


def _insert_submission(
    db_url: str,
    parts: list[tuple[str, bytes, dict | None]],
    *,
    created_at: str | None = None,
) -> str:
    submission_id = str(uuid4())
    now = created_at or datetime.now(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, priority, created_at, updated_at)
               VALUES (?, 'Unit job', 'student@purdue.edu', '', ?, 'submitted', 0, ?, ?)""",
            (submission_id, sha256(submission_id.encode()).hexdigest(), now, now),
        )
        for pos, (filename, model_bytes, overrides) in enumerate(parts):
            cfg = _base_settings(**(overrides or {}))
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
                    pos,
                    filename,
                    len(model_bytes),
                    sha256(model_bytes).hexdigest(),
                    model_bytes,
                    cfg["profile"],
                    cfg["material"],
                    cfg["color"],
                    cfg["supports"],
                    cfg["supportAngle"],
                    cfg["units"],
                    cfg["scalePercent"],
                    cfg["copies"],
                    int(cfg["mirror"]),
                    json.dumps(cfg["rotation"]),
                    now,
                ),
            )
    return submission_id


def test_printer_normalization_and_validation():
    assert _printer("prusa-mk4") == "prusa-mk4"
    assert _printer("Prusa Core One+") == "prusa-core-one+"
    assert _printer("prusa-core-one-plus") == "prusa-core-one-plus"
    with pytest.raises(ValueError, match="Unsupported printer"):
        _printer("unknown-printer")


def test_validate_part_accepts_supported_and_rejects_unsupported():
    part = _validate_part("model.STL", _base_settings(color="Black", profile="draft"))
    assert part.profile == "draft"
    assert part.color == "Black"

    with pytest.raises(UnsupportedJob, match="only STL"):
        _validate_part("model.obj", _base_settings())
    assert _validate_part("model.stl", _base_settings(copies=2)).copies == 2
    assert _validate_part("model.stl", _base_settings(copies=10)).copies == 10
    with pytest.raises(UnsupportedJob, match="copies"):
        _validate_part("model.stl", _base_settings(copies=0))
    with pytest.raises(UnsupportedJob, match="only PLA"):
        _validate_part("model.stl", _base_settings(material="PETG"))
    for supports in ("none", "tree", "normal"):
        with pytest.raises(UnsupportedJob, match="support overrides"):
            _validate_part("model.stl", _base_settings(supports=supports))
    with pytest.raises(UnsupportedJob, match="support overrides"):
        _validate_part("model.stl", _base_settings(supportAngle=45))
    for overrides in ({"units": "in"}, {"units": "m"}, {"scalePercent": 50}):
        with pytest.raises(UnsupportedJob, match="unit and scale"):
            _validate_part("model.stl", _base_settings(**overrides))
    for overrides in (
        {"mirror": True},
        {"rotation": [0, -1, 0, 1, 0, 0, 0, 0, 1]},
    ):
        with pytest.raises(UnsupportedJob, match="mirror and rotation"):
            _validate_part("model.stl", _base_settings(**overrides))


def test_process_one_rejects_short_lease(turso_local_db):
    with pytest.raises(ValueError, match="lease_seconds"):
        process_one(turso_local_db, lease_seconds=1200)


def test_process_one_rejects_multipart_submission(turso_local_db, tmp_path):
    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    sub_id = _insert_submission(
        turso_local_db,
        [("a.stl", cube, None), ("b.stl", cube, None)],
    )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_id
    )
    with open_db(turso_local_db) as db:
        rows = db.execute(
            """SELECT ps.status, ps.error
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               WHERE ps.printer_model_key = 'prusa-mk4'
               ORDER BY p.position"""
        ).fetchall()
    assert rows == [
        ("failed", "only submissions with one part are supported"),
        ("pending", None),
    ]


def test_process_one_checks_build_volume_and_allows_xy_rotation(
    turso_local_db, tmp_path
):
    # prusa-mk4 bed is 250 x 210 x 250.
    rotated_fit = _stl_bytes(tmp_path, 205.0, 240.0, 10.0)
    too_wide = _stl_bytes(tmp_path, 220.0, 220.0, 10.0)
    too_tall = _stl_bytes(tmp_path, 20.0, 20.0, 260.0)

    sub_fit = _insert_submission(
        turso_local_db,
        [("fit.stl", rotated_fit, None)],
        created_at="2026-12-01T10:00:00.000Z",
    )
    sub_wide = _insert_submission(
        turso_local_db,
        [("wide.stl", too_wide, None)],
        created_at="2026-12-01T10:01:00.000Z",
    )
    sub_tall = _insert_submission(
        turso_local_db,
        [("tall.stl", too_tall, None)],
        created_at="2026-12-01T10:02:00.000Z",
    )

    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_fit
    )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_wide
    )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_tall
    )

    with open_db(turso_local_db) as db:
        rows = db.execute(
            """SELECT p.filename, ps.status, ps.error
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               ORDER BY p.created_at"""
        ).fetchall()
    assert rows == [
        ("fit.stl", "completed", None),
        ("wide.stl", "failed", "STL exceeds the printer build volume"),
        ("tall.stl", "failed", "STL exceeds the printer build volume"),
    ]


def test_process_one_rejects_nonfinite_and_flat_stl(turso_local_db, tmp_path):
    flat = _stl_bytes(tmp_path, 20.0, 20.0, 0.0)
    nan_stl = (
        b"solid bad\n"
        b"facet normal 0 0 1\nouter loop\n"
        b"vertex 0 0 0\nvertex 10 0 0\nvertex nan 10 10\n"
        b"endloop\nendfacet\nendsolid bad\n"
    )
    sub_flat = _insert_submission(
        turso_local_db,
        [("flat.stl", flat, None)],
        created_at="2026-12-01T10:00:00.000Z",
    )
    sub_nan = _insert_submission(
        turso_local_db,
        [("nan.stl", nan_stl, None)],
        created_at="2026-12-01T10:01:00.000Z",
    )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_flat
    )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_nan
    )
    with open_db(turso_local_db) as db:
        rows = db.execute(
            """SELECT p.filename, ps.status, ps.error
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               ORDER BY p.created_at"""
        ).fetchall()
    assert rows == [
        ("flat.stl", "failed", "STL must have finite, positive dimensions"),
        ("nan.stl", "failed", "STL contains non-finite coordinates"),
    ]


def test_process_one_rejects_oversized_gcode(turso_local_db, tmp_path, monkeypatch):
    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    sub_id = _insert_submission(turso_local_db, [("cube.stl", cube, None)])
    monkeypatch.setattr(slice_worker, "MAX_GCODE_BYTES", 32)
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        sub_id
    )
    with open_db(turso_local_db) as db:
        row = db.execute("SELECT status, gcode, error FROM part_slices").fetchone()
    assert row == ("failed", None, "G-code exceeds the 50 MB worker limit")


@pytest.mark.parametrize("should_fail", [False, True])
def test_stale_claim_fencing_preserves_newer_worker(
    turso_local_db, tmp_path, should_fail
):
    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    _insert_submission(turso_local_db, [("cube.stl", cube, None)])

    def hijacking_slicer(src, out, **settings):
        with open_db(turso_local_db) as db:
            db.execute(
                """UPDATE part_slices
                   SET claim_token = 'newer-worker-token',
                       lease_until = '2099-01-01T00:00:00.000Z'"""
            )
        if should_fail:
            raise slice_worker.SliceError("boom")
        return _fixture_slicer(src, out, **settings)

    assert process_one(turso_local_db, "prusa-mk4", slicer=hijacking_slicer) is None
    with open_db(turso_local_db) as db:
        row = db.execute(
            "SELECT status, claim_token, gcode, error FROM part_slices"
        ).fetchone()
    assert row == ("processing", "newer-worker-token", None, None)


def test_main_cli_validation_and_commands(turso_local_db, tmp_path, monkeypatch, capsys, member_sign_in):
    # Invalid poll-seconds
    with pytest.raises(SystemExit) as exc:
        main(["--poll-seconds", "0"])
    assert exc.value.code == 2

    # Missing TURSO_DATABASE_URL
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.setattr(slice_worker, "load_dotenv", lambda *_a, **_kw: None)
    with pytest.raises(SystemExit) as exc:
        main(["--once"])
    assert exc.value.code == 2
    assert "TURSO_DATABASE_URL" in capsys.readouterr().err

    monkeypatch.setenv("TURSO_DATABASE_URL", turso_local_db)

    # Unsupported printer
    with pytest.raises(SystemExit) as exc:
        main(["--printer", "unknown-printer", "--once"])
    assert exc.value.code == 2

    # Missing --eligible required args
    with pytest.raises(SystemExit) as exc:
        main(["--eligible"])
    assert exc.value.code == 2

    # Naive timestamps must fail via parser.error before querying DB
    for bad_args in (
        [
            "--eligible",
            "--shift-start",
            "2026-12-01T10:00:00",
            "--shift-end",
            "2026-12-01T14:00:00+00:00",
            "--aging-per-hour",
            "0",
        ],
        [
            "--eligible",
            "--shift-start",
            "2026-12-01T10:00:00+00:00",
            "--shift-end",
            "2026-12-01T14:00:00",
            "--aging-per-hour",
            "0",
        ],
        [
            "--eligible",
            "--shift-start",
            "2026-12-01T10:00:00+00:00",
            "--shift-end",
            "2026-12-01T14:00:00+00:00",
            "--now",
            "2026-12-01T11:00:00",
            "--aging-per-hour",
            "0",
        ],
    ):
        with pytest.raises(SystemExit) as exc:
            main(bad_args)
        assert exc.value.code == 2
        assert "timezone offset" in capsys.readouterr().err

    # Missing Orca binary on --once
    monkeypatch.setattr(slice_worker, "find_orca_slicer", lambda: None)
    with pytest.raises(SystemExit) as exc:
        main(["--once"])
    assert exc.value.code == 2
    assert "Orca Slicer CLI not found" in capsys.readouterr().err

    # Valid --once invocation
    monkeypatch.setattr(slice_worker, "find_orca_slicer", lambda: "/bin/orca")
    called: list[tuple[str, str]] = []

    def fake_process_one(db_url, printer, *, auth_token=None):
        called.append((db_url, printer))

    monkeypatch.setattr(slice_worker, "process_one", fake_process_one)
    main(["--printer", "prusa-mk4", "--once"])
    assert called == [(turso_local_db, "prusa-mk4")]

    # Valid --eligible output after a sliced submission
    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    with TestClient(create_app()) as client:
        member_sign_in(turso_local_db, client)
        req_id = str(uuid4())
        res = client.post(
            "/api/prints",
            data={
                "submission": json.dumps(
                    {
                        "id": req_id,
                        "title": "CLI eligibility",
                        "email": "student@purdue.edu",
                        "notes": "",
                        "parts": [_base_settings()],
                    }
                )
            },
            files=[("models", ("cube.stl", cube))],
        )
        assert res.status_code == 201
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(
        req_id
    )
    with open_db(turso_local_db) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (req_id,),
        )
        db.commit()
    now = datetime.now(UTC) + timedelta(seconds=1)
    start = (now - timedelta(minutes=1)).isoformat()
    end = (now + timedelta(days=1)).isoformat()
    main(
        [
            "--eligible",
            "--printer",
            "prusa-mk4",
            "--shift-start",
            start,
            "--shift-end",
            end,
            "--now",
            now.isoformat(),
            "--aging-per-hour",
            "0",
        ]
    )
    out = capsys.readouterr().out.strip()
    assert out.startswith(f"{req_id} ")


def test_slice_worker_uses_material_filament_profile_overrides(
    turso_local_db, tmp_path, member_sign_in
):
    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    with TestClient(create_app()) as client:
        with open_db(turso_local_db) as db:
            db.execute(
                "UPDATE materials SET filament_profile = ? WHERE LOWER(name) = 'pla'",
                (
                    json.dumps(
                        {
                            "preset": "pla",
                            "bed_type": "Textured PEI Plate",
                            "nozzle_temp_c": 212,
                            "nozzle_temp_initial_c": 222,
                            "bed_temp_c": 65,
                            "bed_temp_initial_c": 68,
                            "fan_min_speed": 60,
                            "fan_max_speed": 95,
                            "max_volumetric_speed": 12.5,
                            "flow_ratio": 0.97,
                        }
                    ),
                ),
            )
            db.commit()
        member_sign_in(turso_local_db, client)
        req_id = str(uuid4())
        res = client.post(
            "/api/prints",
            data={
                "submission": json.dumps(
                    {
                        "id": req_id,
                        "title": "Custom PLA profile",
                        "email": "student@purdue.edu",
                        "notes": "",
                        "parts": [_base_settings()],
                    }
                )
            },
            files=[("models", ("cube.stl", cube))],
        )
        assert res.status_code == 201

    captured: dict[str, object] = {}

    def inspecting_slicer(src, out, **kwargs):
        captured["filaments_json"] = json.loads(
            Path(kwargs["filaments"]).read_text(encoding="utf-8")
        )
        proc_path = Path(str(kwargs["settings"]).split(";")[-1])
        captured["process_json"] = json.loads(proc_path.read_text(encoding="utf-8"))
        return fixture_slice_stl(src, out)

    assert process_one(
        turso_local_db,
        "prusa-core-one+",
        slicer=inspecting_slicer,
        apply_transforms=True,
    ) == UUID(req_id)

    fil = captured["filaments_json"]
    proc = captured["process_json"]
    assert isinstance(fil, dict)
    assert isinstance(proc, dict)
    assert fil["bed_type"] == ["Textured PEI Plate"]
    assert fil["textured_plate_temp"] == ["65"]
    assert fil["textured_plate_temp_initial_layer"] == ["68"]
    assert fil["nozzle_temperature"] == ["212"]
    assert fil["nozzle_temperature_initial_layer"] == ["222"]
    assert fil["filament_max_volumetric_speed"] == ["12.5"]
    assert fil["filament_flow_ratio"] == ["0.97"]
    assert proc["curr_bed_type"] == "Textured PEI Plate"


def test_prepare_slice_configs_applies_infill_percent_override(tmp_path):
    from backend.batching.slicer import resolve_filament_profile
    from backend.slice_worker import _prepare_slice_configs

    _datadir, settings_arg, _fil = _prepare_slice_configs(
        tmp_path,
        printer="prusa-core-one+",
        profile="standard",
        material="PLA",
        filament_profile=resolve_filament_profile("PLA", None),
        infill_percent=35,
    )
    custom_proc_path = Path(settings_arg.split(";")[-1])
    proc = json.loads(custom_proc_path.read_text(encoding="utf-8"))
    assert proc["sparse_infill_density"] == "35%"


def test_connect_db_enables_wal_and_busy_timeout_and_idempotent_migrations(tmp_path):
    from backend.db import connect_db

    db_path = tmp_path / "wal_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    # Second call must be a clean no-op
    apply_drizzle_migrations(url)

    conn = connect_db(url)
    try:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        mig_count = conn.execute('SELECT COUNT(*) FROM "__drizzle_migrations"').fetchone()[0]
    finally:
        conn.close()
    assert str(journal).lower() == "wal"
    assert int(timeout) == 10000
    assert int(mig_count) >= 1

    # In-memory DB must also connect cleanly without WAL errors
    mem_conn = connect_db(":memory:")
    try:
        assert mem_conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        mem_conn.close()

    # Migration with PRAGMA foreign_keys = OFF must take effect outside transaction
    # and preserve existing parent/child rows with foreign keys intact.
    mig_dir = tmp_path / "custom_migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_init.sql").write_text(
        "CREATE TABLE parent (id TEXT PRIMARY KEY);--> statement-breakpoint\n"
        "CREATE TABLE child (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES parent(id));--> statement-breakpoint\n"
        "INSERT INTO parent (id) VALUES ('p1');--> statement-breakpoint\n"
        "INSERT INTO child (id, parent_id) VALUES ('c1', 'p1');\n",
        encoding="utf-8",
    )
    (mig_dir / "0002_rebuild.sql").write_text(
        "PRAGMA foreign_keys = OFF;--> statement-breakpoint\n"
        "CREATE TABLE child_new (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES parent(id) ON DELETE SET NULL);--> statement-breakpoint\n"
        "INSERT INTO child_new (id, parent_id) SELECT id, parent_id FROM child;--> statement-breakpoint\n"
        "DROP TABLE child;--> statement-breakpoint\n"
        "ALTER TABLE child_new RENAME TO child;--> statement-breakpoint\n"
        "PRAGMA foreign_keys = ON;\n",
        encoding="utf-8",
    )
    custom_url = f"file:{tmp_path / 'custom_pragma.db'}"
    apply_drizzle_migrations(custom_url, migrations_dir=mig_dir)
    apply_drizzle_migrations(custom_url, migrations_dir=mig_dir)
    with open_db(custom_url) as db:
        assert db.execute('SELECT COUNT(*) FROM "__drizzle_migrations"').fetchone()[0] == 2
        assert db.execute("SELECT id FROM parent").fetchall() == [("p1",)]
        assert db.execute("SELECT id, parent_id FROM child").fetchall() == [("c1", "p1")]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.execute("DELETE FROM parent WHERE id = 'p1'")
        assert db.execute("SELECT id, parent_id FROM child").fetchall() == [("c1", None)]


def test_process_one_require_approval_skips_preexisting_unapproved_and_rejected(
    turso_local_db, tmp_path
):
    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    pending_sub = _insert_submission(
        turso_local_db,
        [("pending.stl", cube, None)],
        created_at="2026-12-01T10:00:00.000Z",
    )
    rejected_sub = _insert_submission(
        turso_local_db,
        [("rejected.stl", cube, None)],
        created_at="2026-12-01T10:01:00.000Z",
    )
    now = "2026-12-01T10:02:00.000Z"
    with open_db(turso_local_db) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'rejected' WHERE id = ?",
            (rejected_sub,),
        )
        # Pre-seed pending part_slices rows for both submissions
        for sid in (pending_sub, rejected_sub):
            pid = db.execute(
                "SELECT id FROM print_submission_parts WHERE submission_id = ?", (sid,)
            ).fetchone()[0]
            db.execute(
                """INSERT INTO part_slices
                       (id, part_id, printer_model_key, status, attempts, created_at, updated_at)
                   VALUES (?, ?, 'prusa-mk4', 'pending', 0, ?, ?)""",
                (str(uuid4()), pid, now, now),
            )

    # require_approval=True must ignore BOTH pre-existing pending rows
    assert (
        process_one(
            turso_local_db, "prusa-mk4", slicer=_fixture_slicer, require_approval=True
        )
        is None
    )
    # require_approval=False must process pending_sub, then still ignore rejected_sub
    assert process_one(
        turso_local_db, "prusa-mk4", slicer=_fixture_slicer, require_approval=False
    ) == UUID(pending_sub)
    assert (
        process_one(
            turso_local_db, "prusa-mk4", slicer=_fixture_slicer, require_approval=False
        )
        is None
    )


def test_transform_stl_bytes_rejects_nonfinite_vertices():
    nan_stl = (
        b"solid bad\n"
        b"facet normal 0 0 1\nouter loop\n"
        b"vertex 0 0 0\nvertex 10 0 0\nvertex nan 10 10\n"
        b"endloop\nendfacet\nendsolid bad\n"
    )
    with pytest.raises(ValueError, match="non-finite"):
        slice_worker.transform_stl_bytes(nan_stl)


def test_eligibility_uses_submission_priority(turso_local_db, tmp_path):
    from backend.priority_scheduling import PriorityPolicy, StaffShift

    cube = _stl_bytes(tmp_path, 20.0, 20.0, 20.0)
    older_low = _insert_submission(
        turso_local_db,
        [("low.stl", cube, None)],
        created_at="2026-12-01T10:00:00.000Z",
    )
    newer_high = _insert_submission(
        turso_local_db,
        [("high.stl", cube, None)],
        created_at="2026-12-01T10:05:00.000Z",
    )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(older_low)
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == UUID(newer_high)
    with open_db(turso_local_db) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', priority = 1.0 WHERE id = ?",
            (older_low,),
        )
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', priority = 10.0 WHERE id = ?",
            (newer_high,),
        )

    now = datetime(2026, 12, 1, 10, 10, tzinfo=UTC)
    shift = StaffShift(now - timedelta(minutes=5), now + timedelta(hours=4))
    ranked = slice_worker.eligibility(
        turso_local_db,
        "prusa-mk4",
        [shift],
        now=now,
        policy=PriorityPolicy(aging_per_hour=0.0),
    )
    assert [j.job_id for j in ranked] == [newer_high, older_low]
    assert ranked[0].initial_priority == 10.0
    assert ranked[1].initial_priority == 1.0
