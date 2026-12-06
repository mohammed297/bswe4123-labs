# Lab Assignment 4 — Making the Exam Scheduler Observable

## Project structure

```text
lab4-assignment/
├── room-booking-service/
│   ├── main.py
│   ├── requirements.txt
│   └── .env.example
├── exam-scheduler-service/
│   ├── main.py
│   ├── requirements.txt
│   ├── .env.example
│   ├── test_scheduler.py
│   └── run_50_requests.py
└── README.md
```

Both services use FastAPI and Pydantic 2. The Room Booking Service stores rooms and bookings in SQLite, so a service restart does not erase a committed booking. Log output is JSON Lines written to each service's terminal; log files are not part of this submission.

## 1. Install dependencies

Open two terminals in the `lab4-assignment` folder.

**Terminal 1 — Room Booking Service**

```bash
cd room-booking-service
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

**Terminal 2 — Exam Scheduler Service**

```bash
cd exam-scheduler-service
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

## 2. Run both services on different ports

Start the Room Booking Service first (Terminal 1):

```bash
# PowerShell
$env:ROOM_SERVICE_DELAY_SECONDS="0"
$env:FAILURE_RATE="0.3"
uvicorn main:app --host 127.0.0.1 --port 8000
```

Start the Exam Scheduler (Terminal 2):

```bash
# PowerShell
$env:ROOM_BOOKING_URL="http://127.0.0.1:8000"
$env:REQUEST_TIMEOUT="1.0"
$env:MAX_RETRIES="3"
$env:BACKOFF_BASE_SECONDS="0.5"
uvicorn main:app --host 127.0.0.1 --port 8001
```

For macOS/Linux, use `export NAME=value` instead of `$env:NAME="value"`.

Check the active settings:

```bash
curl http://127.0.0.1:8000/config
curl http://127.0.0.1:8001/config
```

The scheduler's retry delays with the defaults are 0.5, 1.0 and 2.0 seconds. `MAX_RETRIES=3` means up to four total attempts (the first attempt plus three retries).

## 3. Validation and consistent errors

The scheduler validates:

- `exam_id`: `EXAM-` followed by 3–10 uppercase letters/digits, e.g. `EXAM-ABC123`.
- `course_code`: 2–6 uppercase letters, a hyphen, then 3–4 digits, e.g. `CS-101`.
- `end_hour` must be greater than `start_hour`; both are within 08:00–20:00.
- `students` must be from 1 through 500.
- `day` must be today or a future date.

Pydantic collects independent field errors. The custom 422 handler returns all reported problems in one response. The Room Booking Service also validates its room/booking inputs and rejects past booking dates.

All error responses use this common structure:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed",
    "request_id": "lab4-example-001",
    "details": [
      {"field": "students", "message": "Input should be greater than or equal to 1", "type": "greater_than_equal"}
    ]
  }
}
```

`details` is included when validation provides field-level information. The actual error message and list of details depend on the invalid values sent.

## 4. Request IDs, JSON logs and retry trail

The first service receiving a request accepts `X-Request-ID`, or generates a UUID if the header is absent. It returns the ID in the response header and includes it in its JSON request log. The scheduler forwards that exact ID to the Room Booking Service on every HTTP call and every retry. Retry log records include `request_id`, failed attempt, next attempt, reason and backoff duration.

Example log shape (illustrative):

```json
{"service":"exam-scheduler","event":"retry","request_id":"lab4-load-007","method":"GET","path":"/rooms","attempt":1,"next_attempt":2,"reason":"upstream_http_503","backoff_seconds":0.5}
{"service":"room-booking","event":"request","request_id":"lab4-load-007","method":"GET","path":"/rooms","status":200,"duration_ms":3.4}
{"service":"exam-scheduler","event":"request","request_id":"lab4-load-007","method":"POST","path":"/exams","status":201,"duration_ms":528.2,"retry_count":1}
```

Actual times and events are generated at runtime and will differ. To see one complete request trail, copy a `request_id` from the output of `run_50_requests.py`, then search for that exact ID in **both service terminals**. All log lines carrying that ID belong to the same end-to-end request.

## 5. Retry behavior and why duplicate exams are prevented

The scheduler retries only:

- timeout exceptions;
- connection/transport errors;
- HTTP 5xx responses from the Room Booking Service.

It does not retry 404 or 409 responses. Exponential backoff is `0.5 × 2^(attempt−1)` seconds. Once attempts are exhausted, a timeout maps to 504, a connection failure maps to 503, and an upstream 5xx maps to 502.

The booking ID is deterministic: `exam-<exam_id>`. For example, `EXAM-ABC123` always uses booking ID `exam-EXAM-ABC123`. The Room Booking Service implements `PUT` idempotently: the first identical request creates the booking; repeating it returns the existing booking instead of inserting another row. The SQLite transaction and primary-key constraint protect the booking ID. This also covers the important case where the booking was committed but the response was lost: the scheduler retries the same PUT with the same ID and payload, and the existing booking is returned.

## 6. Six tested situations and what the office should do

| Situation | Scheduler status | What the office should do next |
|---|---:|---|
| Exam is booked successfully | 201 | Confirm the room and send the booking details to students. |
| No room has enough capacity or is free for the requested slot | 409 | Choose another time/day or reduce/split the group. |
| Exam request has invalid fields | 422 | Correct every field listed in `error.details`, then submit again. |
| Room Booking Service returns 5xx on every attempt | 502 | Treat as an upstream service failure; report it to support and retry later. |
| Room Booking Service cannot be connected to | 503 | Check service/network availability, then retry later. |
| Room Booking Service exceeds the configured timeout on every attempt | 504 | Wait or increase the timeout after checking service health, then retry. |

The direct checks returned 201, idempotent repeat 200, 409 and multi-error 422. I also ran the three fault-injection checks below: the observed scheduler responses were 502 for an upstream 5xx after retries, 503 when the Room Booking process was stopped, and 504 when the Room Booking response exceeded the timeout. All three error bodies contained the same request ID sent by the test client.

### Fault-injection checks for 502, 503 and 504

- **502 (upstream 5xx):** set Room Booking `FAILURE_RATE=1`, keep it running, and send an exam. The scheduler retries the Room Booking 503 response until exhausted, then returns 502.
- **503 (connection failure):** stop the Room Booking process, then send an exam to port 8001. After connection retries, the scheduler returns 503.
- **504 (timeout):** restart Room Booking with `FAILURE_RATE=0` and `ROOM_SERVICE_DELAY_SECONDS=3`; set scheduler `REQUEST_TIMEOUT=0.2`. A request should exhaust timeout retries and return 504.

Restore `FAILURE_RATE=0.3`, delay `0`, and the normal timeout after these checks.

## 7. Step 4 — 50-request experiment

Keep both services running with Room Booking `FAILURE_RATE=0.3`. In a third terminal:

```bash
cd exam-scheduler-service
python run_50_requests.py
```

The script sends 50 unique future exams. Each request prints its request ID, HTTP status, elapsed time and retry count. It then prints a summary containing:

- number of requests successful with HTTP 200/201;
- number of successful requests with `retry_count > 0` (succeeded only after at least one retry);
- p50 and p95 end-to-end response time;
- counts by status code.

**Measured run (50 requests):**

Configuration used for this run: `FAILURE_RATE=0.3`, `ROOM_SERVICE_DELAY_SECONDS=0`, `REQUEST_TIMEOUT=1.0`, `MAX_RETRIES=3`, and `BACKOFF_BASE_SECONDS=0.1` (the backoff sequence for this experiment was 0.1, 0.2 and 0.4 seconds). The service default remains 0.5 seconds, which gives the example sequence 0.5, 1 and 2 seconds.

| Metric | Measured result |
|---|---:|
| Total requests | 50 |
| Successful responses (200/201) | 45 |
| Successful only after at least one retry | **34** |
| Requests ending with 502 | 5 |
| p50 response time (ms) | **147.19 ms** |
| p95 response time (ms) | **850.14 ms** |

The 50-request run therefore had 45 successful exam schedules. Of those, 34 had at least one retry before success. Five requests exhausted the retry budget while the upstream service continued returning simulated 503 responses, so the scheduler returned 502. The p50 is the median of all 50 end-to-end request times; p95 is the nearest-rank 95th percentile of the same set.

**Full cross-service trail for a later-attempt success:**

Selected request: `lab4-load-003`. It returned 201 with `retry_count=3` and an end-to-end time of 463.75 ms. The following are the actual JSON lines for that request from both service terminals.

Scheduler terminal:

```json
{"service":"exam-scheduler","event":"retry","request_id":"lab4-load-003","method":"GET","path":"/rooms","attempt":1,"next_attempt":2,"reason":"upstream_http_503","backoff_seconds":0.1}
{"service":"exam-scheduler","event":"retry","request_id":"lab4-load-003","method":"GET","path":"/bookings","attempt":1,"next_attempt":2,"reason":"upstream_http_503","backoff_seconds":0.1}
{"service":"exam-scheduler","event":"retry","request_id":"lab4-load-003","method":"GET","path":"/bookings","attempt":2,"next_attempt":3,"reason":"upstream_http_503","backoff_seconds":0.2}
{"service":"exam-scheduler","event":"request","request_id":"lab4-load-003","method":"POST","path":"/exams","status":201,"duration_ms":463.75,"retry_count":3}
```

Room Booking terminal:

```json
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"GET","path":"/bookings/exam-EXAM-T003","status":404,"duration_ms":0.57}
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"GET","path":"/rooms","status":503,"duration_ms":0.02}
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"GET","path":"/rooms","status":200,"duration_ms":1.04}
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"GET","path":"/bookings","status":503,"duration_ms":0.03}
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"GET","path":"/bookings","status":503,"duration_ms":0.03}
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"GET","path":"/bookings","status":200,"duration_ms":0.99}
{"service":"room-booking","event":"request","request_id":"lab4-load-003","method":"PUT","path":"/bookings/exam-EXAM-T003","status":201,"duration_ms":3.64}
```

The first booking lookup returned 404 because this exam had not been booked yet; 404 was not retried. The first room-list call failed with simulated 503, then succeeded. The bookings-list call failed twice and succeeded on its third attempt. Finally, the idempotent PUT created the booking with 201. The identical request ID ties all these calls to one exam submission.

Do not commit terminal logs or generated `.db` files. Only record the measured values and selected log trail in this README.

## 8. How the request ID helped

The request ID acts as a correlation key. Instead of guessing which Room Booking calls belong to a particular exam, the operator searches for one ID and sees the scheduler's initial request, every retry reason/attempt, all matching Room Booking requests, and the final scheduler status/duration. Reusing the same ID across retries makes a single logical exam request traceable even though it produces several HTTP calls.

## 9. Quick test

For deterministic direct checks, temporarily start the Room Booking Service with `FAILURE_RATE=0` (restart it after changing the environment variable), while leaving the Scheduler running:

```bash
cd exam-scheduler-service
python test_scheduler.py
```

Expected direct checks: valid exam `201`, same exam repeated `200`, invalid exam with multiple problems `422`, and no sufficiently large room `409`. Then restart Room Booking with `FAILURE_RATE=0.3` before running `run_50_requests.py`.
