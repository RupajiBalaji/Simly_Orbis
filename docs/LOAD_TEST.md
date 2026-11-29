# Simly Orbis — Concurrent Load Test Report (`scripts/load_test.py`)

- **Timestamp (UTC):** 2026-11-29T03:45:12.387022+00:00
- **Target:** `http://127.0.0.1:64706` (local single-process `uvicorn`, in-memory database)
- **Workload:** 3 runs × 200 concurrent virtual students × 6 requests (`POST /api/classroom/join`, `POST /api/lab/sessions`, `GET /api/lab/sessions/{id}`, `POST /api/lab/sessions/{id}/actions`, `POST /api/lab/sessions/{id}/finish`, `POST /api/classroom/student/assignments/{id}/submit`)

> [!NOTE]
> **Caveats:** Measured against a **local, single-process, in-memory** server on localhost with `AI_ENABLED=false` and `TRUST_PROXY=true` (simulated per-student `X-Forwarded-For` IPs). This is **not** a production benchmark against MongoDB Atlas, external TLS, or live Gemini API calls.

## Machine Specs
- **OS:** Windows 11 (AMD64)
- **CPU:** AMD64 Family 23 Model 104 Stepping 1, AuthenticAMD (16 logical cores)
- **RAM:** 15.3 GB
- **Python:** 3.14.5

## Median Across 3 Runs
| Metric | Median Value |
| --- | --- |
| Throughput | 180.5 req/s |
| p50 latency | 517.76 ms |
| p95 latency | 2620.29 ms |
| p99 latency | 3854.07 ms |
| Total errors across all runs | 0 |

## Per-Run Breakdown
| Run | Requests | Wall Time | Throughput | p50 | p95 | p99 | Errors |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Run 1 | 1200 | 6.647 s | 180.5 req/s | 572.16 ms | 2620.29 ms | 3854.07 ms | 0 |
| Run 2 | 1200 | 8.581 s | 139.8 req/s | 517.76 ms | 5165.07 ms | 6578.94 ms | 0 |
| Run 3 | 1200 | 5.148 s | 233.1 req/s | 437.92 ms | 2009.83 ms | 3090.99 ms | 0 |
