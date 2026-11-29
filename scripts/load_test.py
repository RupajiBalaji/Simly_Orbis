"""
P9 + F7: Concurrent load test for Simly Orbis API (`scripts/load_test.py`).

Spawns a local uvicorn server on an ephemeral port (unless `--url` is given),
seeds a class & assignment (`allow_incomplete=True`), and runs `--runs` (default 3)
iterations of `--concurrency` (default 200) concurrent student flows:
  1. POST /api/classroom/join
  2. POST /api/lab/sessions (token-bound)
  3. GET  /api/lab/sessions/{session_id}
  4. POST /api/lab/sessions/{session_id}/actions (wear_ppe)
  5. POST /api/lab/sessions/{session_id}/finish
  6. POST /api/classroom/student/assignments/{assignment_id}/submit
Computes per-run and median p50/p95/p99 latencies and writes `docs/LOAD_TEST.md`
with real machine specs and honest caveats (local, in-memory, not production).
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORT = ROOT / "docs" / "LOAD_TEST.md"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _machine_specs() -> dict[str, str]:
    ram_gb = "unknown"
    try:
        if os.name == "nt":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            ram_gb = f"{stat.ullTotalPhys / (1024 ** 3):.1f} GB"
        else:
            import psutil  # type: ignore
            ram_gb = f"{psutil.virtual_memory().total / (1024 ** 3):.1f} GB"
    except Exception:
        pass

    return {
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "processor": platform.processor() or "unknown",
        "cpu_count": str(os.cpu_count() or "unknown"),
        "ram": ram_gb,
        "python": platform.python_version(),
    }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _serve_with_seed(port: int, invite_file: str) -> None:
    """Internal helper mode: boot uvicorn and write a single-use teacher invite token."""
    backend_dir = str(ROOT / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from contextlib import asynccontextmanager
    import uvicorn
    from app import db as db_mod
    from app.classroom.teachers import create_teacher_invite
    from app.main import app

    orig_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def seeded_lifespan(a):
        async with orig_lifespan(a):
            inv = await create_teacher_invite(
                db_mod.database,
                email="loadtest@orbis.local",
                display_name="LoadTest Teacher",
            )
            Path(invite_file).write_text(inv["invite_token"], encoding="utf-8")
            yield

    app.router.lifespan_context = seeded_lifespan
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


async def _run_one_flow(
    client: httpx.AsyncClient,
    run_idx: int,
    idx: int,
    join_code: str,
    assignment_id: str,
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    errors: list[str] = []
    ip = f"10.{run_idx + 1}.{(idx // 250) + 1}.{(idx % 250) + 1}"
    base_hdrs = {"X-Forwarded-For": ip}

    # 1. Classroom Join
    t0 = time.perf_counter()
    r_join = await client.post(
        "/api/classroom/join",
        json={"join_code": join_code, "nickname": f"Load_r{run_idx}_{idx}"},
        headers=base_hdrs,
    )
    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    if r_join.status_code != 200:
        errors.append(f"POST /join -> {r_join.status_code}")
        return {"latencies_ms": latencies_ms, "errors": errors}

    stu_tok = r_join.json()["student_token"]
    stu_hdrs = {**base_hdrs, "Authorization": f"Bearer {stu_tok}"}

    # 2. Start token-bound lab session
    t1 = time.perf_counter()
    r1 = await client.post(
        "/api/lab/sessions",
        json={"experiment_id": "pk_ward", "nickname": f"Load_r{run_idx}_{idx}", "assignment_id": assignment_id},
        headers=stu_hdrs,
    )
    latencies_ms.append((time.perf_counter() - t1) * 1000.0)
    if r1.status_code != 201:
        errors.append(f"POST /sessions -> {r1.status_code}")
        return {"latencies_ms": latencies_ms, "errors": errors}
    sid = r1.json()["session_id"]

    # 3. GET session
    t2 = time.perf_counter()
    r2 = await client.get(f"/api/lab/sessions/{sid}", headers=stu_hdrs)
    latencies_ms.append((time.perf_counter() - t2) * 1000.0)
    if r2.status_code != 200:
        errors.append(f"GET /sessions/{{id}} -> {r2.status_code}")

    # 4. POST action
    t3 = time.perf_counter()
    r3 = await client.post(
        f"/api/lab/sessions/{sid}/actions",
        json={"action": "wear_ppe", "target": "all"},
        headers=stu_hdrs,
    )
    latencies_ms.append((time.perf_counter() - t3) * 1000.0)
    if r3.status_code != 200:
        errors.append(f"POST /actions -> {r3.status_code}")

    # 5. POST finish
    t4 = time.perf_counter()
    r4 = await client.post(f"/api/lab/sessions/{sid}/finish", headers=stu_hdrs)
    latencies_ms.append((time.perf_counter() - t4) * 1000.0)
    if r4.status_code != 200:
        errors.append(f"POST /finish -> {r4.status_code}")
        return {"latencies_ms": latencies_ms, "errors": errors}

    # 6. POST classroom assignment submit
    t5 = time.perf_counter()
    r5 = await client.post(
        f"/api/classroom/student/assignments/{assignment_id}/submit",
        json={"session_id": sid},
        headers=stu_hdrs,
    )
    latencies_ms.append((time.perf_counter() - t5) * 1000.0)
    if r5.status_code != 200:
        errors.append(f"POST /submit -> {r5.status_code}")

    return {"latencies_ms": latencies_ms, "errors": errors}


async def _run_load(base_url: str, concurrency: int, runs: int, invite_file: Path) -> list[dict[str, Any]]:
    limits = httpx.Limits(max_connections=concurrency + 40, max_keepalive_connections=concurrency)
    run_stats: list[dict[str, Any]] = []

    async with httpx.AsyncClient(base_url=base_url, timeout=30.0, limits=limits) as client:
        for _ in range(60):
            if invite_file.exists():
                try:
                    r = await client.get("/api/lab/experiments")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
            await asyncio.sleep(0.25)

        invite_token = invite_file.read_text(encoding="utf-8").strip()
        redeem = await client.post(
            "/api/classroom/teacher/redeem",
            json={"invite_token": invite_token},
            headers={"X-Forwarded-For": "10.0.0.254"},
        )
        redeem.raise_for_status()
        t_hdrs = {
            "Authorization": f"Bearer {redeem.json()['session_token']}",
            "X-Forwarded-For": "10.0.0.254",
        }

        for run_idx in range(runs):
            cls = await client.post(
                "/api/classroom/classes",
                json={"name": f"Load Class {run_idx + 1}"},
                headers=t_hdrs,
            )
            cls.raise_for_status()
            class_id = cls.json()["class_id"]
            join_code = cls.json()["join_code"]

            asg = await client.post(
                f"/api/classroom/classes/{class_id}/assignments",
                json={
                    "experiment_id": "pk_ward",
                    "title": f"Load Asg {run_idx + 1}",
                    "allow_incomplete": True,
                },
                headers=t_hdrs,
            )
            asg.raise_for_status()
            assignment_id = asg.json()["assignment_id"]

            wall_start = time.perf_counter()
            results = await asyncio.gather(
                *[_run_one_flow(client, run_idx, i, join_code, assignment_id) for i in range(concurrency)]
            )
            wall_s = time.perf_counter() - wall_start

            all_lat = sorted(lat for res in results for lat in res["latencies_ms"])
            all_err = [err for res in results for err in res["errors"]]
            run_stats.append({
                "run": run_idx + 1,
                "concurrency": concurrency,
                "total_requests": len(all_lat),
                "wall_seconds": round(wall_s, 3),
                "rps": round(len(all_lat) / wall_s, 1) if wall_s > 0 else 0.0,
                "p50_ms": round(_percentile(all_lat, 50), 2),
                "p95_ms": round(_percentile(all_lat, 95), 2),
                "p99_ms": round(_percentile(all_lat, 99), 2),
                "max_ms": round(max(all_lat) if all_lat else 0.0, 2),
                "error_count": len(all_err),
                "sample_errors": all_err[:5],
            })

    return run_stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run concurrent load test against Simly Orbis.")
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", default=str(DEFAULT_REPORT))
    parser.add_argument("--serve-port", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--invite-file", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.serve_port:
        _serve_with_seed(args.serve_port, args.invite_file)
        return 0

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as tmpdir:
        invite_file = Path(tmpdir) / "invite.txt"
        env = os.environ.copy()
        env["MONGODB_URI"] = ""
        env["AI_ENABLED"] = "false"
        env["ENVIRONMENT"] = "development"
        env["TRUST_PROXY"] = "true"
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--serve-port", str(port), "--invite-file", str(invite_file)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            run_stats = asyncio.run(_run_load(base_url, args.concurrency, args.runs, invite_file))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    med_p50 = round(statistics.median(r["p50_ms"] for r in run_stats), 2)
    med_p95 = round(statistics.median(r["p95_ms"] for r in run_stats), 2)
    med_p99 = round(statistics.median(r["p99_ms"] for r in run_stats), 2)
    med_rps = round(statistics.median(r["rps"] for r in run_stats), 1)
    total_errors = sum(r["error_count"] for r in run_stats)

    specs = _machine_specs()
    ts = datetime.now(timezone.utc).isoformat()
    run_rows = "\n".join(
        f"| Run {r['run']} | {r['total_requests']} | {r['wall_seconds']} s | {r['rps']} req/s | {r['p50_ms']} ms | {r['p95_ms']} ms | {r['p99_ms']} ms | {r['error_count']} |"
        for r in run_stats
    )

    md = f"""# Simly Orbis — Concurrent Load Test Report (`scripts/load_test.py`)

- **Timestamp (UTC):** {ts}
- **Target:** `{base_url}` (local single-process `uvicorn`, in-memory database)
- **Workload:** {args.runs} runs × {args.concurrency} concurrent virtual students × 6 requests (`POST /api/classroom/join`, `POST /api/lab/sessions`, `GET /api/lab/sessions/{{id}}`, `POST /api/lab/sessions/{{id}}/actions`, `POST /api/lab/sessions/{{id}}/finish`, `POST /api/classroom/student/assignments/{{id}}/submit`)

> [!NOTE]
> **Caveats:** Measured against a **local, single-process, in-memory** server on localhost with `AI_ENABLED=false` and `TRUST_PROXY=true` (simulated per-student `X-Forwarded-For` IPs). This is **not** a production benchmark against MongoDB Atlas, external TLS, or live Gemini API calls.

## Machine Specs
- **OS:** {specs['os']}
- **CPU:** {specs['processor']} ({specs['cpu_count']} logical cores)
- **RAM:** {specs['ram']}
- **Python:** {specs['python']}

## Median Across {args.runs} Runs
| Metric | Median Value |
| --- | --- |
| Throughput | {med_rps} req/s |
| p50 latency | {med_p50} ms |
| p95 latency | {med_p95} ms |
| p99 latency | {med_p99} ms |
| Total errors across all runs | {total_errors} |

## Per-Run Breakdown
| Run | Requests | Wall Time | Throughput | p50 | p95 | p99 | Errors |
| --- | --- | --- | --- | --- | --- | --- | --- |
{run_rows}
"""
    out_path = Path(args.output)
    out_path.write_text(md, encoding="utf-8")
    print(
        f"Wrote {out_path} | median p50={med_p50}ms p95={med_p95}ms p99={med_p99}ms "
        f"rps={med_rps} total_errors={total_errors}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
