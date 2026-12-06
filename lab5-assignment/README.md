# Lab Assignment 5 – A Safe Client for the Exams Office

## 1. Contents

```text
lab5-assignment/
├── room-booking-service/       # Room Booking Service from Lab 4
├── exam-scheduler-service/     # Exam Scheduler with persistent idempotency keys
├── exams-client/
│   ├── exams.py                # CLI: rooms, schedule, show, schedule-batch
│   └── requirements.txt
├── data/
│   ├── exams.csv               # 30 valid exams
│   └── exams-first-half.csv    # First 15 rows, used to simulate interruption
├── verify_no_duplicates.py
└── README.md
```

Log files and SQLite database files are runtime artifacts and are excluded by `.gitignore`; do not commit them.

## 2. Install dependencies

Run these commands from the `lab5-assignment` directory in PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r room-booking-service\requirements.txt
pip install -r exam-scheduler-service\requirements.txt
pip install -r exams-client\requirements.txt
```

## 3. Run the two services

Open two VS Code terminals. Both services use separate ports.

### Terminal 1 – Room Booking Service (port 8000)

```powershell
$env:FAILURE_RATE="0"
$env:ROOM_SERVICE_DELAY_SECONDS="0"
$env:ROOM_DB_PATH="room-booking-service\room_booking.db"
uvicorn main:app --app-dir room-booking-service --host 127.0.0.1 --port 8000
```

### Terminal 2 – Exam Scheduler Service (port 8001)

```powershell
$env:ROOM_BOOKING_URL="http://127.0.0.1:8000"
$env:REQUEST_TIMEOUT="1.0"
$env:MAX_RETRIES="3"
$env:BACKOFF_BASE_SECONDS="0.5"
$env:IDEMPOTENCY_DB="exam-scheduler-service\idempotency.db"
$env:SIMULATE_FIRST_REPLY_LOSS="0"
uvicorn main:app --app-dir exam-scheduler-service --host 127.0.0.1 --port 8001
```

The scheduler's idempotency records are stored in SQLite and survive a service restart. The Room Booking Service also stores bookings in SQLite.

## 4. Command-line client

Run the commands from the `lab5-assignment` directory in a third terminal:

```powershell
# List available rooms
py exams-client\exams.py rooms

# Schedule one exam (the default key is exam-<exam_id>)
py exams-client\exams.py schedule --exam-id EXAM-ONE01 --course-code CS-501 --day 2027-02-01 --start-hour 8 --end-hour 10 --students 25

# Show the booking for an exam
py exams-client\exams.py show EXAM-ONE01

# Schedule all exams in the CSV
py exams-client\exams.py schedule-batch data\exams.csv
```

The client can also receive an explicit key for a single operation:

```powershell
py exams-client\exams.py schedule --exam-id EXAM-ONE02 --course-code CS-502 --day 2027-02-01 --start-hour 10 --end-hour 12 --students 35 --key office-operation-002
```

Client options can be configured with `EXAM_SCHEDULER_URL`, `CLIENT_TIMEOUT`, `CLIENT_RETRIES`, `CLIENT_BACKOFF_SECONDS`, and `CLIENT_LOG`. Each operation gets an `X-Request-ID`; the same ID and the same `Idempotency-Key` are reused on every retry. If no response arrives after the configured attempts, the client prints `unknown` rather than claiming that the exam failed or succeeded.

## 5. Idempotency-Key design

`POST /exams` requires an `Idempotency-Key` header. The scheduler stores the key, a SHA-256 fingerprint of the canonical request body, and the successful response in SQLite.

- Same key + same body: returns the stored response with HTTP `200`; no room is booked again.
- Same key + different body: returns HTTP `422` with a clear validation error.
- New key: performs scheduling and stores the answer.

For batch requests, the key is deterministic: `exam-<exam_id>`. Therefore, rerunning the same CSV uses the same key for every exam. The Room Booking Service also receives a deterministic booking ID (`exam-<exam_id>`) through its idempotent `PUT` endpoint. This second safeguard protects the narrow failure window where the room booking is committed but the scheduler process stops before saving its idempotency response.

The client retries `POST` only when an idempotency key is present. It never invents a new key for a retry.

## 6. Step 3 – Interrupted batch and lost first replies

The supplied `data/exams.csv` contains 30 valid exams. The first 15 rows are also supplied as `data/exams-first-half.csv` to make the interruption test repeatable.

### A. Stop after half the batch, then resume

With both services running and using fresh databases:

```powershell
py exams-client\exams.py schedule-batch data\exams-first-half.csv
# Stop the client here (the first 15 requests have completed).
py exams-client\exams.py schedule-batch data\exams.csv
py verify_no_duplicates.py
```

Observed results from the test run:

| Run | New | Replayed | Rejected | Unknown |
|---|---:|---:|---:|---:|
| First 15 exams | 15 | 0 | 0 | 0 |
| Full 30-row file on resume | 15 | 15 | 0 | 0 |
| Total unique exams booked | **30** | **15 replay responses** | **0** | **0** |

The room database contained 30 booking rows and 30 unique booking IDs. No duplicate booking ID was found. The first 15 exams were replayed from the saved idempotency records; the remaining 15 were newly scheduled.

### B. Simulate the Exam Scheduler losing the first reply

For this test, use a fresh pair of database files (do not delete the database used in test A if you want to preserve its results). Stop the scheduler and restart it with:

```powershell
$env:IDEMPOTENCY_DB="exam-scheduler-service\idempotency-lost-reply.db"
$env:SIMULATE_FIRST_REPLY_LOSS="1"
$env:LOST_REPLY_DELAY_SECONDS="0.8"
```

Keep the Room Booking Service running with its own fresh database for this experiment. Set the client timeout shorter than the simulated lost-reply delay:

```powershell
$env:CLIENT_TIMEOUT="0.25"
$env:CLIENT_RETRIES="2"
$env:CLIENT_BACKOFF_SECONDS="0.05"
py exams-client\exams.py schedule-batch data\exams.csv --timeout 0.25 --retries 2
py verify_no_duplicates.py
```

The scheduler commits the exam booking and idempotency response, then delays the first response by 0.8 seconds. The client times out, retries with the same key, and receives the saved response. The first server attempt created the booking; the retry received the replay response.

Observed client result for this experiment:

| New (client-observed) | Replayed | Rejected | Unknown | Unique room bookings |
|---:|---:|---:|---:|---:|
| 0 | **30** | 0 | 0 | **30** |

All 30 first attempts committed once, and all 30 client retries received the saved answer. The room database had 30 booking IDs and no duplicates.

## 7. Step 4 – Client, Scheduler and Room Booking timing

For the 30-request lost-first-reply experiment, the measured timings were:

| Measurement point | p50 | p95 | What is measured |
|---|---:|---:|---|
| Client | **317.91 ms** | **340.31 ms** | Complete client operation, including first timeout, backoff and successful retry |
| Exam Scheduler | **842.66 ms** | **901.81 ms** | Sum of the scheduler's POST `/exams` request durations for both attempts sharing a request ID |
| Room Booking Service | **4.89 ms** | **7.64 ms** | Sum of Room Booking request durations for that exam's request ID |

Percentiles use nearest-rank calculation. Scheduler and Room Booking measurements are grouped by `X-Request-ID`; the room-service value sums its internal calls for one exam (booking lookup, room list, bookings list and booking write).

### Why the timings differ

- The client includes network waiting, the timeout, retry backoff and the successful second response. It reports the time the office actually experiences.
- The Exam Scheduler includes its first server-side attempt, which commits the booking and then deliberately delays the response by 0.8 seconds, plus the fast replay request. This is why its grouped time is higher than the client's wall-clock time in this local test: the original server handler continues after the client has timed out, while the retry can complete independently.
- The Room Booking Service measures only its own internal request handling. It does not include the scheduler's artificial response delay or the client's waiting and retry backoff, so its total is much smaller.

These figures are from a local test run and will vary with machine load and network conditions. The test configuration and percentile method are stated above so the experiment can be repeated.

## 8. Full request trail – EXAM-001 whose first reply was lost

The same request ID was used from the client through the Exam Scheduler and Room Booking Service:

- Exam: `EXAM-001`
- Idempotency-Key: `exam-EXAM-001`
- Request ID: `0db12d8e-3343-4238-99df-1a359f250b7b`

| Component | Event | Result |
|---|---|---|
| Client | POST attempt 1 | `ReadTimeout` after about 305 ms; the client does not assume failure |
| Exam Scheduler | POST attempt 1 | Booking committed; HTTP `201`; response delayed for 0.8 seconds |
| Room Booking | GET booking by deterministic ID | `404` – no previous booking existed |
| Room Booking | GET `/rooms` | `200` |
| Room Booking | GET `/bookings` | `200` |
| Room Booking | PUT `/bookings/exam-EXAM-001` | `201` – the one and only booking was created |
| Client | Retry attempt 2 | Same request ID and same key; HTTP `200` replay received |
| Exam Scheduler | POST attempt 2 | Stored answer returned; no new room-service booking call |

The client log records the timeout and retry. The scheduler log records both POST attempts and the simulated delayed first reply. The Room Booking log records the single successful PUT. Searching all three JSON logs for the request ID reconstructs the complete trail.

## 9. Verify the no-duplicate condition

```powershell
py verify_no_duplicates.py
```

The script reads all bookings from the Room Booking Service, compares total booking rows with unique booking IDs, and exits with an error if duplicates exist.

## 10. Logs and submission

The client writes JSON Lines to `logs/client.jsonl` by default. Both services write one JSON log event per request to their console output. Keep logs for the experiment and README evidence, but do **not** commit log files or generated SQLite databases.

Before pushing, check:

```powershell
git status
```

Then from the root of `bswe4123-labs`:

```powershell
git add lab5-assignment/
git commit -m "Add Lab 5 safe exams client"
git push origin main
```

Submit the folder URL:

`https://github.com/<your-username>/bswe4123-labs/tree/main/lab5-assignment`
