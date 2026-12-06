"""Send 50 distinct exam requests and report retry and latency statistics.
Run while both services are running. JSON logs are printed by both service terminals;
this script intentionally does not create or commit log files.
"""
import json
import statistics
import time
from datetime import date, timedelta

import httpx

BASE_URL = "http://127.0.0.1:8001"
TOTAL = 50
results = []
first_day = date.today() + timedelta(days=2)

with httpx.Client(timeout=15.0) as client:
    for i in range(TOTAL):
        day_offset = i // 6
        slot = i % 6
        start_hour = 8 + slot * 2
        exam = {
            "exam_id": f"EXAM-T{i+1:03d}",
            "course_code": "CS-101" if i % 2 == 0 else "MATH-202",
            "day": (first_day + timedelta(days=day_offset)).isoformat(),
            "start_hour": start_hour,
            "end_hour": start_hour + 2,
            "students": 20 + (i % 9) * 15,
        }
        request_id = f"lab4-load-{i+1:03d}"
        started = time.perf_counter()
        try:
            response = client.post(f"{BASE_URL}/exams", json=exam,
                                   headers={"X-Request-ID": request_id})
            elapsed_ms = (time.perf_counter() - started) * 1000
            retry_count = int(response.headers.get("X-Retry-Count", "0"))
            record = {"request_id": request_id, "status": response.status_code,
                      "duration_ms": round(elapsed_ms, 2), "retry_count": retry_count}
        except httpx.RequestError as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000
            record = {"request_id": request_id, "status": "CLIENT_ERROR",
                      "duration_ms": round(elapsed_ms, 2), "retry_count": 0,
                      "error": str(exc)}
        results.append(record)
        print(json.dumps(record))

valid_times = [r["duration_ms"] for r in results]
succeeded = [r for r in results if r["status"] in (200, 201)]
succeeded_after_retry = [r for r in succeeded if r["retry_count"] > 0]
valid_times_sorted = sorted(valid_times)

def percentile(values, p):
    if not values:
        return 0.0
    # Nearest-rank percentile, easy to reproduce from the printed request rows.
    rank = max(1, int((p * len(values)) + 0.999999))
    return values[min(rank - 1, len(values) - 1)]

summary = {
    "total_requests": len(results),
    "successes_200_or_201": len(succeeded),
    "succeeded_only_after_retry": len(succeeded_after_retry),
    "p50_ms": round(percentile(valid_times_sorted, 0.50), 2),
    "p95_ms": round(percentile(valid_times_sorted, 0.95), 2),
    "status_counts": {str(code): sum(1 for r in results if str(r["status"]) == str(code))
                      for code in sorted({str(r["status"]) for r in results})},
}
print("SUMMARY " + json.dumps(summary))
