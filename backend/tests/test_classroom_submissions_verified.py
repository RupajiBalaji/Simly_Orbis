"""
F4: Regression & Server-Verified Submissions Tests.

Required regression tests:
- zero_work_finish_rejected
- anonymous_session_rejected
- spoofed_student_id_rejected
- other_student_session_rejected
- complete_session_accepted
- forged_body_score_ignored
Plus allow_incomplete, unfinished, wrong experiment, double submit, and CSV injection checks.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app import db as db_mod
from app.classroom.teachers import create_teacher_invite, redeem_teacher_invite
from app.main import app
from app.security import rate_limiter


@pytest.fixture
def client():
    with TestClient(app) as c:
        rate_limiter._buckets.clear()
        yield c


def _make_world(client: TestClient, *, allow_incomplete: bool = False) -> dict:
    """Create a minimal world: one teacher, one class, one assignment, two students."""
    inv = asyncio.run(create_teacher_invite(db_mod.database, email="sv_teacher@test.edu", display_name="SV Teacher"))
    sess = asyncio.run(redeem_teacher_invite(db_mod.database, inv["invite_token"]))
    hdr_t = {"Authorization": f"Bearer {sess['session_token']}"}

    cls = client.post("/api/classroom/classes", json={"name": "SV Class"}, headers=hdr_t).json()
    class_id = cls["class_id"]
    join_code = cls["join_code"]

    asg = client.post(
        f"/api/classroom/classes/{class_id}/assignments",
        json={
            "experiment_id": "pk_ward",
            "title": "PK Ward Assignment",
            "graded": True,
            "allow_incomplete": allow_incomplete,
        },
        headers=hdr_t,
    ).json()
    assignment_id = asg["assignment_id"]

    stu_a = client.post("/api/classroom/join", json={"join_code": join_code, "nickname": "StuA"}).json()
    stu_b = client.post("/api/classroom/join", json={"join_code": join_code, "nickname": "StuB"}).json()

    return {
        "class_id": class_id,
        "assignment_id": assignment_id,
        "hdr_t": hdr_t,
        "stu_a": stu_a,
        "stu_b": stu_b,
    }


def _complete_pk_ward_protocol(client: TestClient, session_id: str) -> None:
    """Execute the full pk_ward protocol steps via /api/lab/sessions/{id}/actions."""
    actions = [
        {"action": "wear_ppe", "target": "all"},
        {"action": "tare_balance"},
        {"action": "weigh", "params": {"dose_mg": 500.0}},
        {"action": "dissolve", "params": {"volume_ml": 50.0}},
        {"action": "label", "target": "dosing_cup", "params": {"text": "Paracetamol 500mg"}},
        {"action": "administer_oral"},
        {"action": "advance_time", "params": {"hours": 1.2}},
        {"action": "label", "target": "tube_1", "params": {"text": "Pt Alex t=1.2h"}},
        {"action": "draw_blood", "target": "tube_1"},
        {"action": "run_assay", "target": "tube_1"},
        {"action": "dispose_waste", "target": "biohazard_bin", "params": {"item": "blood_tube_1"}},
        {"action": "remove_ppe", "target": "all"},
        {"action": "wash_hands"},
        {"action": "submit_report"},
    ]
    for payload in actions:
        r = client.post(f"/api/lab/sessions/{session_id}/actions", json=payload)
        assert r.status_code == 200, f"Action {payload} failed: {r.text}"
        assert r.json()["accepted"] is True, f"Action {payload} not accepted: {r.json()}"


def _start_and_finish_session(
    client: TestClient,
    stu: dict,
    assignment_id: str,
    *,
    complete_protocol: bool = True,
) -> dict:
    """Start a token-bound lab session, optionally run full protocol, finish it."""
    hdr = {"Authorization": f"Bearer {stu['student_token']}"}
    start_resp = client.post(
        "/api/lab/sessions",
        json={
            "experiment_id": "pk_ward",
            "nickname": stu.get("nickname", "Student"),
            "assignment_id": assignment_id,
        },
        headers=hdr,
    )
    assert start_resp.status_code == 201, f"start failed: {start_resp.text}"
    session_id = start_resp.json()["session_id"]

    if complete_protocol:
        _complete_pk_ward_protocol(client, session_id)

    finish_resp = client.post(f"/api/lab/sessions/{session_id}/finish")
    assert finish_resp.status_code == 200, f"finish failed: {finish_resp.text}"
    return {"session_id": session_id, "report": finish_resp.json()}


# ---------------------------------------------------------------------------
# F4 Required Regression Tests
# ---------------------------------------------------------------------------


def test_zero_work_finish_rejected(client: TestClient) -> None:
    """Starting and immediately calling /finish records completed=False & INCOMPLETE, and submit rejects it."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]
    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}

    info = _start_and_finish_session(client, stu_a, assignment_id, complete_protocol=False)
    report = info["report"]
    assert report["completed"] is False
    assert report["steps_completed"] == 0
    assert report["steps_total"] > 0
    assert "INCOMPLETE" in (report.get("report_markdown") or "")

    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"]},
        headers=hdr,
    )
    assert resp.status_code == 422, f"Expected 422 for zero-work incomplete session, got {resp.status_code}"


def test_anonymous_session_rejected(client: TestClient) -> None:
    """An anonymous free-play session (even if completed) cannot be submitted to an assignment."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]

    start_resp = client.post("/api/lab/sessions", json={"experiment_id": "pk_ward", "nickname": "FreePlayer"})
    assert start_resp.status_code == 201
    sid = start_resp.json()["session_id"]
    _complete_pk_ward_protocol(client, sid)
    fin = client.post(f"/api/lab/sessions/{sid}/finish")
    assert fin.status_code == 200 and fin.json()["completed"] is True

    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}
    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": sid},
        headers=hdr,
    )
    assert resp.status_code == 422, f"Expected 422 for anonymous session, got {resp.status_code}: {resp.text}"


def test_spoofed_student_id_rejected(client: TestClient) -> None:
    """Linking a session without a valid student token returns 401; with a token, body student_id/class_id are ignored."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    stu_b = world["stu_b"]
    assignment_id = world["assignment_id"]

    r_no_tok = client.post(
        "/api/lab/sessions",
        json={
            "experiment_id": "pk_ward",
            "student_id": stu_b["student_id"],
            "class_id": world["class_id"],
            "assignment_id": assignment_id,
        },
    )
    assert r_no_tok.status_code == 401

    hdr_a = {"Authorization": f"Bearer {stu_a['student_token']}"}
    r_spoof = client.post(
        "/api/lab/sessions",
        json={
            "experiment_id": "pk_ward",
            "student_id": stu_b["student_id"],
            "assignment_id": assignment_id,
        },
        headers=hdr_a,
    )
    assert r_spoof.status_code == 201
    assert r_spoof.json()["student_id"] == stu_a["student_id"]
    assert r_spoof.json()["student_id"] != stu_b["student_id"]


def test_other_student_session_rejected(client: TestClient) -> None:
    """Student B cannot submit Student A's completed session."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    stu_b = world["stu_b"]
    assignment_id = world["assignment_id"]

    info = _start_and_finish_session(client, stu_a, assignment_id, complete_protocol=True)
    hdr_b = {"Authorization": f"Bearer {stu_b['student_token']}"}
    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"]},
        headers=hdr_b,
    )
    assert resp.status_code == 403, f"Expected 403, got {resp.status_code}: {resp.text}"


def test_complete_session_accepted(client: TestClient) -> None:
    """Happy path: token-bound completed session submits cleanly with completed=True."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]

    info = _start_and_finish_session(client, stu_a, assignment_id, complete_protocol=True)
    assert info["report"]["completed"] is True
    assert info["report"]["steps_completed"] == info["report"]["steps_total"]

    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}
    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"]},
        headers=hdr,
    )
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    sub = resp.json()
    assert sub["score"] == info["report"]["score"]
    assert sub["completed"] is True
    assert sub["student_id"] == stu_a["student_id"]


def test_forged_body_score_ignored(client: TestClient) -> None:
    """Client-supplied score/grade in submit body are ignored; server report score applies."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]

    info = _start_and_finish_session(client, stu_a, assignment_id, complete_protocol=True)
    server_score = info["report"]["score"]
    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}

    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"], "score": 999, "grade": "SSS", "violations": [], "time_seconds": 0},
        headers=hdr,
    )
    assert resp.status_code == 200, resp.text
    sub = resp.json()
    assert sub["score"] != 999
    assert sub["score"] == server_score


# ---------------------------------------------------------------------------
# Additional Edge Cases (allow_incomplete, unfinished, wrong exp, double submit, CSV)
# ---------------------------------------------------------------------------


def test_allow_incomplete_assignment_records_incomplete_submission(client: TestClient) -> None:
    """When teacher sets allow_incomplete=True, incomplete report is accepted and marked completed=False."""
    world = _make_world(client, allow_incomplete=True)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]
    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}

    info = _start_and_finish_session(client, stu_a, assignment_id, complete_protocol=False)
    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"]},
        headers=hdr,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["completed"] is False

    t_subs = client.get(
        f"/api/classroom/classes/{world['class_id']}/submissions",
        headers=world["hdr_t"],
    ).json()["submissions"]
    assert len(t_subs) == 1
    assert t_subs[0]["completed"] is False


def test_unfinished_session_rejected(client: TestClient) -> None:
    """Session without a finished report (no lab_reports entry) must be rejected."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]
    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}

    start_resp = client.post(
        "/api/lab/sessions",
        json={"experiment_id": "pk_ward", "nickname": "StuA", "assignment_id": assignment_id},
        headers=hdr,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]

    resp = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": session_id},
        headers=hdr,
    )
    assert resp.status_code == 422


def test_wrong_experiment_rejected_at_creation(client: TestClient) -> None:
    """Starting a session linked to an assignment with a mismatched experiment_id returns 422."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}

    start_resp = client.post(
        "/api/lab/sessions",
        json={"experiment_id": "titration_bench", "nickname": "StuA", "assignment_id": world["assignment_id"]},
        headers=hdr,
    )
    assert start_resp.status_code == 422


def test_double_submit_rejected(client: TestClient) -> None:
    """Submitting the same session_id twice returns 409 Conflict."""
    world = _make_world(client)
    stu_a = world["stu_a"]
    assignment_id = world["assignment_id"]
    info = _start_and_finish_session(client, stu_a, assignment_id, complete_protocol=True)
    hdr = {"Authorization": f"Bearer {stu_a['student_token']}"}

    resp1 = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"]},
        headers=hdr,
    )
    assert resp1.status_code == 200

    resp2 = client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": info["session_id"]},
        headers=hdr,
    )
    assert resp2.status_code == 409


def test_csv_export_sanitizes_formula_injection(client: TestClient) -> None:
    """CSV export prefixes dangerous formula characters (=, +, -, @) with a single quote."""
    inv = asyncio.run(create_teacher_invite(db_mod.database, email="csv_t@test.edu", display_name="CSV Teacher"))
    sess = asyncio.run(redeem_teacher_invite(db_mod.database, inv["invite_token"]))
    hdr_t = {"Authorization": f"Bearer {sess['session_token']}"}
    cls = client.post("/api/classroom/classes", json={"name": "CSV Class"}, headers=hdr_t).json()
    class_id = cls["class_id"]

    asyncio.run(
        db_mod.database["submissions"].insert_one(
            {
                "submission_id": "sub-csv-1",
                "assignment_id": "asg-csv-1",
                "class_id": class_id,
                "student_id": "stu-csv-1",
                "nickname": "=CMD|'/C calc'!A0",
                "session_id": "sess-csv-1",
                "score": 80,
                "grade": "B",
                "violations": ["+R1", "-R2", "@R3"],
                "time_seconds": 10.0,
                "submitted_at": "2026-01-01T00:00:00Z",
            }
        )
    )
    csv_resp = client.get(f"/api/classroom/classes/{class_id}/export.csv", headers=hdr_t)
    assert csv_resp.status_code == 200
    body = csv_resp.text
    assert "'=CMD" in body
    assert "'+R1" in body
