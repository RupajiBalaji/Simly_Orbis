"""
G1: Leaderboard integrity tests.

Tests:
- zero_work_finish_not_on_public_leaderboard
- complete_run_listed
- legacy_row_without_completed_excluded
- class_leaderboard_same_rule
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


def _complete_pk_ward(client: TestClient, sid: str) -> None:
    for payload in [
        {"action": "wear_ppe", "target": "all"},
        {"action": "tare_balance"},
        {"action": "weigh", "params": {"dose_mg": 500.0}},
        {"action": "dissolve", "params": {"volume_ml": 50.0}},
        {"action": "label", "target": "dosing_cup", "params": {"text": "Paracetamol 500mg"}},
        {"action": "administer_oral"},
        {"action": "advance_time", "params": {"hours": 1.2}},
        {"action": "label", "target": "tube_1", "params": {"text": "Pt t=1.2h"}},
        {"action": "draw_blood", "target": "tube_1"},
        {"action": "run_assay", "target": "tube_1"},
        {"action": "dispose_waste", "target": "biohazard_bin", "params": {"item": "blood_tube_1"}},
        {"action": "remove_ppe", "target": "all"},
        {"action": "wash_hands"},
        {"action": "submit_report"},
    ]:
        r = client.post(f"/api/lab/sessions/{sid}/actions", json=payload)
        assert r.status_code == 200 and r.json()["accepted"] is True


def test_zero_work_finish_not_on_public_leaderboard(client: TestClient) -> None:
    """Starting a session and immediately calling /finish must NOT appear on /api/lab/leaderboard."""
    s = client.post("/api/lab/sessions", json={"experiment_id": "pk_ward", "nickname": "ZeroWorkCheater"}).json()
    fin = client.post(f"/api/lab/sessions/{s['session_id']}/finish").json()
    assert fin["completed"] is False

    lb = client.get("/api/lab/leaderboard?experiment_id=pk_ward").json()
    assert all(entry["nickname"] != "ZeroWorkCheater" for entry in lb)


def test_complete_run_listed(client: TestClient) -> None:
    """A genuinely completed run appears on /api/lab/leaderboard."""
    s = client.post("/api/lab/sessions", json={"experiment_id": "pk_ward", "nickname": "RealFinisher"}).json()
    _complete_pk_ward(client, s["session_id"])
    fin = client.post(f"/api/lab/sessions/{s['session_id']}/finish").json()
    assert fin["completed"] is True

    lb = client.get("/api/lab/leaderboard?experiment_id=pk_ward").json()
    assert any(entry["nickname"] == "RealFinisher" for entry in lb)


def test_legacy_row_without_completed_excluded(client: TestClient) -> None:
    """Legacy lab_reports rows lacking the `completed` field are excluded from /api/lab/leaderboard."""
    asyncio.run(
        db_mod.database["lab_reports"].insert_one(
            {
                "report_id": "rep-legacy-1",
                "session_id": "sess-legacy-1",
                "experiment_id": "pk_ward",
                "nickname": "LegacyNoFlag",
                "score": 99,
                "grade": "A",
                "created_at": "2025-01-01T00:00:00Z",
            }
        )
    )
    lb = client.get("/api/lab/leaderboard?experiment_id=pk_ward").json()
    assert all(entry["nickname"] != "LegacyNoFlag" for entry in lb)


def test_class_leaderboard_same_rule(client: TestClient) -> None:
    """Class leaderboard includes completed==True submissions and excludes incomplete/legacy ones."""
    inv = asyncio.run(create_teacher_invite(db_mod.database, email="lb_t@test.edu", display_name="LB Teacher"))
    sess = asyncio.run(redeem_teacher_invite(db_mod.database, inv["invite_token"]))
    hdr_t = {"Authorization": f"Bearer {sess['session_token']}"}
    cls = client.post("/api/classroom/classes", json={"name": "LB Class"}, headers=hdr_t).json()
    asg = client.post(
        f"/api/classroom/classes/{cls['class_id']}/assignments",
        json={"experiment_id": "pk_ward", "title": "LB Asg", "allow_incomplete": True},
        headers=hdr_t,
    ).json()

    stu_comp = client.post(
        "/api/classroom/join",
        json={"join_code": cls["join_code"], "nickname": "CompStu", "leaderboard_opt_in": True},
    ).json()
    stu_inc = client.post(
        "/api/classroom/join",
        json={"join_code": cls["join_code"], "nickname": "IncStu", "leaderboard_opt_in": True},
    ).json()
    stu_leg = client.post(
        "/api/classroom/join",
        json={"join_code": cls["join_code"], "nickname": "LegStu", "leaderboard_opt_in": True},
    ).json()

    # Completed student
    hdr_c = {"Authorization": f"Bearer {stu_comp['student_token']}"}
    s_c = client.post(
        "/api/lab/sessions",
        json={"experiment_id": "pk_ward", "nickname": "CompStu", "assignment_id": asg["assignment_id"]},
        headers=hdr_c,
    ).json()
    _complete_pk_ward(client, s_c["session_id"])
    client.post(f"/api/lab/sessions/{s_c['session_id']}/finish")
    assert (
        client.post(
            f"/api/classroom/student/assignments/{asg['assignment_id']}/submit",
            json={"session_id": s_c["session_id"]},
            headers=hdr_c,
        ).status_code
        == 200
    )

    # Incomplete student (allowed by allow_incomplete=True, but completed=False)
    hdr_i = {"Authorization": f"Bearer {stu_inc['student_token']}"}
    s_i = client.post(
        "/api/lab/sessions",
        json={"experiment_id": "pk_ward", "nickname": "IncStu", "assignment_id": asg["assignment_id"]},
        headers=hdr_i,
    ).json()
    client.post(f"/api/lab/sessions/{s_i['session_id']}/finish")
    assert (
        client.post(
            f"/api/classroom/student/assignments/{asg['assignment_id']}/submit",
            json={"session_id": s_i["session_id"]},
            headers=hdr_i,
        ).status_code
        == 200
    )

    # Legacy submission without `completed` field
    asyncio.run(
        db_mod.database["submissions"].insert_one(
            {
                "submission_id": "sub-leg-1",
                "assignment_id": asg["assignment_id"],
                "class_id": cls["class_id"],
                "student_id": stu_leg["student_id"],
                "nickname": "LegStu",
                "session_id": "sess-leg-1",
                "score": 100.0,
                "grade": "A",
                "submitted_at": "2025-01-01T00:00:00Z",
            }
        )
    )

    lb = client.get("/api/classroom/student/leaderboard", headers=hdr_c).json()["leaderboard"]
    names = [e["nickname"] for e in lb]
    assert "CompStu" in names
    assert "IncStu" not in names
    assert "LegStu" not in names
