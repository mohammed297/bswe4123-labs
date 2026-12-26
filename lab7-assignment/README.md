# Lab Assignment 7 — The Exam System in One Command

## Start

```bash
docker compose up --build -d
```

Only Docker is needed. Settings are in `.env` (lab values only, no real secrets).

| Published on the host | Address |
|---|---|
| Exam Scheduler | http://localhost:8001/docs |
| RabbitMQ web page (this machine only) | http://localhost:15672 (user and password from `.env`) |

Services reach each other by name (`rabbitmq`, `room-booking`, `exam-scheduler`). `localhost` appears only in health checks, where a container checks itself.

```bash
docker compose run --rm client schedule-batch data/exams.csv
docker compose logs -f notifier timetable
docker compose down        # add -v to delete the data too
```

## `docker compose ps`

```text
NAME                           IMAGE                   SERVICE          STATUS                    PORTS
exam-system-exam-scheduler-1   exam-system:latest      exam-scheduler   Up 12 seconds (healthy)   0.0.0.0:8001->8001/tcp
exam-system-notifier-1         exam-system:latest      notifier         Up 12 seconds
exam-system-notifier-2         exam-system:latest      notifier         Up 12 seconds
exam-system-notifier-3         exam-system:latest      notifier         Up 12 seconds
exam-system-rabbitmq-1         rabbitmq:3-management   rabbitmq         Up 18 seconds (healthy)   127.0.0.1:15672->15672/tcp
exam-system-room-booking-1     exam-system:latest      room-booking     Up 18 seconds (healthy)
exam-system-timetable-1        exam-system:latest      timetable        Up 12 seconds
```

(`COMMAND` and `CREATED` columns removed for width.)

## Step 1 — Image

- One `Dockerfile` for all Python services. `requirements.txt` is copied and installed **before** the code, so a code change reuses the libraries layer.
- `.dockerignore` excludes everything except the files the image needs.
- Containers run as `uid=10001(app)`.

| Measurement | Result |
|---|---|
| Image size | 526 MB (114 MB compressed content) |
| First build (empty build cache, base image already present) | 6.4 s |
| Rebuild after changing `room-booking-service/main.py` | 0.5 s |

These were measured on Linux with a locally built stand-in for `python:3.12-slim` (from Ubuntu packages), so the size is **not** that of the official image. Measure again:

```powershell
docker images exam-system
Add-Content room-booking-service\main.py "# test"
Measure-Command { docker compose build | Out-Default }
git checkout room-booking-service/main.py   # after the folder is committed
```

Log lines of the rebuild:

```text
#7 [timetable  3/10] COPY requirements.txt .
#7 CACHED
#9 [timetable  4/10] RUN pip install --no-cache-dir -r requirements.txt
#9 CACHED
#12 [room-booking  7/10] COPY room-booking-service/main.py room-booking-service/
#12 DONE 0.0s
```

## Step 3 — Health and startup order

| Endpoint | Meaning |
|---|---|
| `/health/live` | The process answers. No dependencies. |
| `/health/ready` (Room Booking) | Its database answers. |
| `/health/ready` (Scheduler) | The Room Booking Service is ready. |

RabbitMQ is not part of the Scheduler's readiness, because exams are still scheduled without it. Order: `rabbitmq` and `room-booking` healthy → `exam-scheduler`; `rabbitmq` healthy → consumers. Consumers also reconnect with backoff (1, 2, 4 … 30 s). They have no HTTP server, so they have no health check.

### Stopping the Room Booking Service

```bash
docker compose stop room-booking
docker compose ps -a
docker compose start room-booking
```

| While stopped | Result |
|---|---|
| Scheduler status in Docker | `unhealthy` after a few failed checks, still running, 0 restarts |
| `/health/live` | 200 |
| `/health/ready` | 503 `UPSTREAM_UNREACHABLE` |
| New exam | 503 after 4 attempts (about 3.6 s) |
| Replay of an already scheduled exam | 200 from the saved idempotency record |

After `start`, the Scheduler was `healthy` again in about 3 s, and the exam that had failed was then scheduled (201) with the same key. Nothing was restarted by hand: the readiness check simply succeeds again. Docker Compose does **not** restart a container just because it is unhealthy; `restart: unless-stopped` acts only when the process exits.

```json
{"service":"exam-scheduler","event":"retry","request_id":"dfb7981e-a41a-45d3-98d8-1a16a46c724c","method":"GET","path":"/bookings/exam-EXAM-ST002","attempt":1,"next_attempt":2,"reason":"connection_error:ConnectError","backoff_seconds":0.5}
{"service":"exam-scheduler","event":"request","request_id":"dfb7981e-a41a-45d3-98d8-1a16a46c724c","method":"POST","path":"/exams","status":503,"duration_ms":3555.36,"retry_count":3,"idempotency_replayed":false,"idempotency_key":"k-st002"}
```

RabbitMQ restart (`docker compose restart rabbitmq`):

```json
{"ts":"2026-12-26T09:52:56.745+00:00","service":"timetable","event":"broker_unavailable","worker":"timetable-1","error":"ConnectionClosedByBroker","retry_in_s":1}
{"ts":"2026-12-26T09:52:59.749+00:00","service":"timetable","event":"broker_unavailable","worker":"timetable-1","error":"AMQPConnectionError","retry_in_s":4}
{"ts":"2026-12-26T09:53:03.758+00:00","service":"timetable","event":"consumer_started","worker":"timetable-1"}
```

## Step 4 — Scaling

### Three notifiers, 30 exams

`NOTIFIER_REPLICAS=3` in `.env` (or `--scale notifier=3`). Client: 30 new, 0 rejected, 0 unknown.

| Worker | Emails |
|---|---|
| notifier-1 | 10 |
| notifier-2 | 10 |
| notifier-3 | 10 |

30 outbox lines, 30 timetable rows, 30 unique exams. All three read the same queue, and `prefetch_count=1` gives each one message at a time.

```json
{"ts":"2026-12-26T09:53:55.655+00:00","service":"notifications","event":"done","redelivered":false,"worker":"7a65b4f10a38","message_id":"4bf001df-3866-5eb2-b466-c910d7e26920","attempt":1,"exam_id":"EXAM-001"}
{"ts":"2026-12-26T09:53:55.724+00:00","service":"notifications","event":"done","redelivered":false,"worker":"bcf3a5f3c4d2","message_id":"511b64d0-0c7c-5a4e-bdbf-c0e0611e0a09","attempt":1,"exam_id":"EXAM-002"}
{"ts":"2026-12-26T09:53:55.805+00:00","service":"notifications","event":"done","redelivered":false,"worker":"2d76bfb8e139","message_id":"8c78f02e-84b0-5d53-ae84-341a865cee34","attempt":1,"exam_id":"EXAM-003"}
```

### Can the Room Booking Service run as 3 copies?

**Only on one machine with one shared database file. Not as independent servers.**

`stress_rooms.py` sends 20 bookings for the same room and hour at once:

```bash
docker compose up -d --scale room-booking=3
docker compose run --rm --no-deps --entrypoint python client stress_rooms.py 2027-09-02
# each copy with its own database
docker compose -f compose.yaml -f compose.split.yaml up -d --scale room-booking=3
docker compose run --rm --no-deps --entrypoint python client stress_rooms.py 2027-09-05
```

| Setup | Accepted (201) | Different bookings for that hour |
|---|---|---|
| 1 copy | 1 | 1 |
| 3 copies, shared volume | 1 | 1 |
| 3 copies, own database each | **3** | **3** (triple booking) |

```text
== shared
PUT results: {409: 19, 201: 1}
different bookings seen over 30 reads: 1 ['exam-EXAM-27894809']
== split
PUT results: {409: 17, 201: 3}
different bookings seen over 30 reads: 3 ['exam-EXAM-27897207', 'exam-EXAM-27897209', 'exam-EXAM-27897218']
```

The shared setup works because every copy opens the same SQLite file and `BEGIN IMMEDIATE` lets one writer check and insert at a time. It is still one file on one host: writes are serialized, the copies cannot be spread over machines (SQLite on a network file system is unsafe), and that file is a single point of failure.

To scale properly:

1. Move the data to a database server such as PostgreSQL.
2. Enforce "no overlap" inside the database (an exclusion constraint on room and time range), not only in Python.
3. Create the schema and seed rows once (a migration step), not in every copy.
4. Keep the copies stateless and put a load balancer in front of them.

The same limit applies to the three notifiers: their shared SQLite file and outbox work only on one host.

## Changes to the Lab 6 code

- `/health/live` and `/health/ready` in both services; injected failures skip all health paths.
- Consumers wait for RabbitMQ and reconnect with backoff.
- The notifier's default name is the container's host name.
- Room seeding uses `INSERT OR IGNORE`, so copies can start together.
- Exam dates moved to June 2027 so they are not rejected as past dates.
