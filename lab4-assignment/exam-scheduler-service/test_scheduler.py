"""Small API checks for the Exam Scheduler; both services must be running."""
import uuid
import httpx
from datetime import date, timedelta

BASE = "http://127.0.0.1:8001"

def check(label, response, expected):
    print(f"{label}: HTTP {response.status_code} (expected {expected})")
    if response.status_code != expected:
        print(response.text)
        raise AssertionError(label)
    if response.status_code >= 400:
        body = response.json()
        assert "error" in body and "request_id" in body["error"]

with httpx.Client(timeout=10) as client:
    day = (date.today() + timedelta(days=20)).isoformat()
    body = {"exam_id": "EXAM-CHK001", "course_code": "CS-101", "day": day,
            "start_hour": 8, "end_hour": 10, "students": 25}
    rid = "lab4-check-success"
    r = client.post(f"{BASE}/exams", json=body, headers={"X-Request-ID": rid})
    check("Valid exam", r, 201)
    assert r.headers.get("X-Request-ID") == rid

    # Same exam is idempotent and returns the existing booking.
    r = client.post(f"{BASE}/exams", json=body, headers={"X-Request-ID": "lab4-check-repeat"})
    check("Same exam repeated", r, 200)

    bad = {"exam_id": "bad id", "course_code": "invalid", "day": "2000-01-01",
           "start_hour": 12, "end_hour": 10, "students": 0}
    r = client.post(f"{BASE}/exams", json=bad, headers={"X-Request-ID": "lab4-check-invalid"})
    check("Several invalid fields together", r, 422)
    assert len(r.json()["error"].get("details", [])) >= 4

    too_many = {**body, "exam_id": "EXAM-CHK002", "students": 500}
    r = client.post(f"{BASE}/exams", json=too_many,
                    headers={"X-Request-ID": "lab4-check-no-room"})
    check("No room large enough", r, 409)
