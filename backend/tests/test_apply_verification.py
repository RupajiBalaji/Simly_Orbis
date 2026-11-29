"""P8 + F5: Tests for hardened scripts/apply_verification.py and read-only /api/validation/review."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from scripts.apply_verification import apply_verification, validate_retrieved_on, validate_verified_by


def _write_sample_csv(path: Path, row_id: str = "row_1") -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "quantity", "value", "unit", "retrieved_on", "verified_by", "notes"])
        w.writerow([row_id, "cmax", "8.33", "mg/L", "", "unverified", "orig note"])


def test_partial_failure_leaves_files_byte_identical_and_writes_no_log(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    csv_a = data_dir / "a.csv"
    _write_sample_csv(csv_a, "row_1")
    before_bytes = csv_a.read_bytes()
    log_path = tmp_path / "verification_log.csv"

    # Worksheet has valid row_1 followed by unknown row_missing
    ws = tmp_path / "ws.json"
    ws.write_text(
        json.dumps([
            {
                "id": "row_1",
                "verified_by": "Prof. Rao:2026-11-28",
                "retrieved_on": "2026-11-28",
                "source": "Portoles et al. 2003",
            },
            {
                "id": "row_missing",
                "verified_by": "Prof. Rao:2026-11-28",
                "retrieved_on": "2026-11-28",
                "source": "Some DOI",
            },
        ]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown row IDs"):
        apply_verification(ws, confirm_human="Prof. Rao", data_dir=data_dir, log_path=log_path)

    assert csv_a.read_bytes() == before_bytes
    assert not log_path.exists()


def test_future_date_rejected(tmp_path: Path) -> None:
    tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    with pytest.raises(ValueError, match="Future date"):
        validate_verified_by(f"Dr. Sharma:{tomorrow}")
    with pytest.raises(ValueError, match="Future date"):
        validate_retrieved_on(tomorrow)


def test_blocked_names_rejected_whole_word_case_insensitive(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_sample_csv(data_dir / "sample.csv")

    for bad_reviewer in (
        "Antigravity",
        "Cursor Agent",
        "Copilot",
        "Codex",
        "OpenAI",
        "Anthropic",
        "Claude",
        "Gemini",
        "GPT",
        "LLM",
        "Bot",
        "AI",
        "Auto",
    ):
        ws = tmp_path / "ws.json"
        ws.write_text(
            json.dumps([
                {
                    "id": "row_1",
                    "verified_by": f"{bad_reviewer}:2026-11-28",
                    "retrieved_on": "2026-11-28",
                    "source": "DOI:10.1000/test",
                }
            ]),
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            apply_verification(ws, confirm_human=bad_reviewer, data_dir=data_dir, log_path=tmp_path / "log.csv")


def test_missing_source_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_sample_csv(data_dir / "sample.csv")

    ws = tmp_path / "ws.json"
    ws.write_text(
        json.dumps([{"id": "row_1", "verified_by": "Prof. Rao:2026-11-28", "retrieved_on": "2026-11-28", "source": ""}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="source"):
        apply_verification(ws, confirm_human="Prof. Rao", data_dir=data_dir, log_path=tmp_path / "log.csv")


def test_confirm_human_mismatch_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_sample_csv(data_dir / "sample.csv")
    ws = tmp_path / "ws.json"
    ws.write_text(
        json.dumps([
            {
                "id": "row_1",
                "verified_by": "Prof. Rao:2026-11-28",
                "retrieved_on": "2026-11-28",
                "source": "DOI:10.1000/x",
            }
        ]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="does not match"):
        apply_verification(ws, confirm_human="Dr. Someone Else", data_dir=data_dir, log_path=tmp_path / "log.csv")


def test_refuses_to_touch_tolerances(tmp_path: Path) -> None:
    tol_ws = tmp_path / "tolerances_patch.json"
    tol_ws.write_text(
        json.dumps([
            {
                "id": "row_1",
                "verified_by": "Dr. A:2026-11-28",
                "retrieved_on": "2026-11-28",
                "source": "DOI:10.1000/x",
            }
        ]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="tolerances"):
        apply_verification(tol_ws, confirm_human="Dr. A", data_dir=tmp_path, log_path=tmp_path / "log.csv")


def test_valid_flow_writes_only_provenance_and_one_log_line(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    csv_path = data_dir / "sample.csv"
    _write_sample_csv(csv_path)
    log_path = tmp_path / "verification_log.csv"

    ws = tmp_path / "ws.json"
    ws.write_text(
        json.dumps([
            {
                "id": "row_1",
                "verified_by": "Prof. Rao:2026-11-28",
                "retrieved_on": "2026-11-28",
                "source": "https://doi.org/10.1016/S0011-393X(03)00110-3",
            }
        ]),
        encoding="utf-8",
    )

    dry_res = apply_verification(ws, confirm_human="Prof. Rao", data_dir=data_dir, log_path=log_path, dry_run=True)
    assert dry_res["updated_count"] == 1
    assert not log_path.exists()
    assert "unverified" in csv_path.read_text(encoding="utf-8")

    res = apply_verification(ws, confirm_human="Prof. Rao", data_dir=data_dir, log_path=log_path, dry_run=False)
    assert res["updated_count"] == 1
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["verified_by"] == "Prof. Rao:2026-11-28"
    assert rows[0]["retrieved_on"] == "2026-11-28"
    assert rows[0]["value"] == "8.33"
    assert rows[0]["notes"] == "orig note"

    log_lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(log_lines) == 2  # header + 1 entry
    assert "Prof. Rao:2026-11-28" in log_lines[1]
    assert "https://doi.org/10.1016/S0011-393X(03)00110-3" in log_lines[1]


def test_expert_html_and_validation_review_endpoint() -> None:
    with TestClient(app) as client:
        r_html = client.get("/expert.html")
        assert r_html.status_code == 200
        assert "Expert Evidence Review" in r_html.text

        r_api = client.get("/api/validation/review")
        assert r_api.status_code == 200
        body = r_api.json()
        assert body["total"] > 0
        assert body["verified"] == 0
        assert isinstance(body["rows"], list)
