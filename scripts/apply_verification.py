"""
P8 + F5: Apply human-verified provenance updates from an external worksheet (--file).

Governance rules:
- Two-phase: validate the entire worksheet and all referenced CSV rows first;
  then write all CSVs via temp files + atomic rename (`os.replace`) and append
  the audit log entry. On ANY failure, nothing is written and nothing is logged.
- Never invents reviewer names, dates, sources, or values.
- Rejects future dates for `verified_by` and `retrieved_on`.
- Requires a non-empty `source` column (citation text or URL) in each worksheet entry
  and records it in `validation/verification_log.csv`.
- Blocks automated/AI reviewer names using whole-word, case-insensitive matching.
- Requires `--confirm-human <ReviewerName>` matching the reviewer name in the worksheet.
- Never touches any `*tolerances*` file.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = ROOT / "validation" / "data"
DEFAULT_LOG_PATH = ROOT / "validation" / "verification_log.csv"

_VERIFIED_BY_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 ._'-]{1,60}):(\d{4}-\d{2}-\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DISALLOWED_WORDS = {
    "antigravity", "cursor", "copilot", "codex", "openai", "anthropic",
    "claude", "gemini", "gpt", "llm", "bot", "agent", "ai", "auto",
    "unverified", "tbd", "n/a", "none", "unknown",
}


def _check_not_disallowed_name(name: str) -> None:
    words = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", name)}
    blocked = words & _DISALLOWED_WORDS
    if blocked:
        raise ValueError(
            f"Disallowed placeholder or automated reviewer name token(s) {sorted(blocked)} in '{name}'. "
            "A real human reviewer is required."
        )


def validate_verified_by(value: str) -> tuple[str, str]:
    """Validate `name:YYYY-MM-DD` format, reject blocked words & future dates."""
    raw = (value or "").strip()
    m = _VERIFIED_BY_RE.match(raw)
    if not m:
        raise ValueError(
            f"Invalid verified_by '{value}'. Expected 'ReviewerName:YYYY-MM-DD' (e.g. 'Dr. Sharma:2026-11-28')."
        )
    name, date_str = m.group(1).strip(), m.group(2)
    _check_not_disallowed_name(name)
    try:
        parsed_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date in verified_by: '{date_str}'.") from exc
    today_utc = datetime.now(timezone.utc).date()
    if parsed_date > today_utc:
        raise ValueError(f"Future date '{date_str}' is not allowed in verified_by (today UTC: {today_utc}).")
    return name, date_str


def validate_retrieved_on(value: str) -> str:
    """Validate `YYYY-MM-DD` retrieval date and reject future dates."""
    raw = (value or "").strip()
    if not _DATE_RE.match(raw):
        raise ValueError(f"Invalid retrieved_on '{value}'. Expected 'YYYY-MM-DD'.")
    try:
        parsed_date = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date in retrieved_on: '{raw}'.") from exc
    today_utc = datetime.now(timezone.utc).date()
    if parsed_date > today_utc:
        raise ValueError(f"Future date '{raw}' is not allowed in retrieved_on (today UTC: {today_utc}).")
    return raw


def _load_worksheet(file_path: Path) -> list[dict[str, Any]]:
    if not file_path.exists():
        raise FileNotFoundError(f"Worksheet file not found: {file_path}")
    if "tolerances" in file_path.name.lower():
        raise ValueError(f"Refusing to read/modify tolerances file: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix == ".json":
        data = json.loads(file_path.read_text(encoding="utf-8"))
        rows = data if isinstance(data, list) else data.get("rows", [])
        if not isinstance(rows, list):
            raise ValueError("JSON worksheet must be a list of objects or contain a 'rows' list.")
        return rows
    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    raise ValueError(f"Unsupported worksheet format '{suffix}'. Use .csv or .json.")


def _atomic_write_csv(target_path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    """Write CSV to a temp file in the same directory and atomically replace target_path."""
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_verif_", suffix=".csv", dir=str(target_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def apply_verification(
    worksheet_path: Path,
    *,
    confirm_human: str,
    data_dir: Path = DEFAULT_DATA_DIR,
    log_path: Path = DEFAULT_LOG_PATH,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Two-phase validated verification application."""
    if "tolerances" in str(data_dir).lower() or "tolerances" in str(log_path).lower():
        raise ValueError("Refusing to touch tolerances paths.")

    confirm_clean = (confirm_human or "").strip()
    if not confirm_clean:
        raise ValueError("--confirm-human <ReviewerName> is required and cannot be empty.")
    _check_not_disallowed_name(confirm_clean)

    entries = _load_worksheet(worksheet_path)
    if not entries:
        raise ValueError("Worksheet contains no verification entries.")

    # Phase 1a: Validate every worksheet entry in memory before touching any file
    updates_by_id: dict[str, tuple[str, str, str]] = {}
    for entry in entries:
        decision = str(entry.get("decision", "confirm")).strip().lower()
        if decision in ("disagree", "skip", "reject"):
            continue
        row_id = str(entry.get("id", "")).strip()
        if not row_id:
            raise ValueError("Worksheet entry missing 'id'.")
        verified_by = str(entry.get("verified_by", "")).strip()
        retrieved_on = str(entry.get("retrieved_on", "")).strip()
        source = str(entry.get("source", "")).strip()
        if not source:
            raise ValueError(f"Worksheet entry '{row_id}' is missing a non-empty 'source' (citation or URL).")

        reviewer_name, _ = validate_verified_by(verified_by)
        validate_retrieved_on(retrieved_on)
        if reviewer_name != confirm_clean:
            raise ValueError(
                f"--confirm-human '{confirm_clean}' does not match worksheet reviewer '{reviewer_name}' on row '{row_id}'."
            )
        updates_by_id[row_id] = (verified_by, retrieved_on, source)

    if not updates_by_id:
        return {"updated_count": 0, "dry_run": dry_run, "matched_ids": []}

    # Phase 1b: Read all CSVs and stage updated contents in memory
    staged_writes: list[tuple[Path, list[str], list[dict[str, Any]]]] = []
    matched_ids: list[str] = []
    log_rows: list[list[str]] = []
    now_utc = datetime.now(timezone.utc).isoformat()

    for csv_path in sorted(data_dir.glob("*.csv")):
        if "tolerances" in csv_path.name.lower():
            raise ValueError(f"Refusing to touch tolerances file: {csv_path}")
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = list(reader.fieldnames or [])
            if not fieldnames:
                continue
            rows = list(reader)

        changed = False
        for row in rows:
            rid = row.get("id", "")
            if rid in updates_by_id:
                vb, ro, src = updates_by_id[rid]
                row["verified_by"] = vb
                row["retrieved_on"] = ro
                changed = True
                matched_ids.append(rid)
                log_rows.append([now_utc, rid, csv_path.name, vb, ro, src, "verified"])

        if changed:
            staged_writes.append((csv_path, fieldnames, rows))

    missing = sorted(set(updates_by_id.keys()) - set(matched_ids))
    if missing:
        raise ValueError(f"Worksheet contains unknown row IDs not found in {data_dir}: {missing}")

    # Phase 2: All validations succeeded — perform atomic writes and append log
    if not dry_run:
        for csv_path, fieldnames, rows in staged_writes:
            _atomic_write_csv(csv_path, fieldnames, rows)

        if log_rows:
            log_exists = log_path.exists()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                if not log_exists:
                    writer.writerow(
                        ["timestamp_utc", "row_id", "file", "verified_by", "retrieved_on", "source", "action"]
                    )
                writer.writerows(log_rows)

    return {
        "updated_count": len(matched_ids),
        "dry_run": dry_run,
        "matched_ids": matched_ids,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply human verification worksheet to validation CSVs.")
    parser.add_argument("--file", required=True, help="Path to CSV or JSON verification worksheet.")
    parser.add_argument(
        "--confirm-human",
        required=True,
        help="Typed human reviewer name; must match verified_by reviewer in worksheet.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Validate without writing files.")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="Validation CSV directory.")
    parser.add_argument("--log-file", default=str(DEFAULT_LOG_PATH), help="Audit log CSV path.")
    args = parser.parse_args(argv)

    try:
        result = apply_verification(
            Path(args.file),
            confirm_human=args.confirm_human,
            data_dir=Path(args.data_dir),
            log_path=Path(args.log_file),
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
