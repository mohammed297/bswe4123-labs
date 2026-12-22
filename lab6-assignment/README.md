# Lab Assignment 6 — Exam Events for Everyone Who Needs Them

After a booking succeeds, the Exam Scheduler publishes a persistent `exam.scheduled` event. The office gets its answer without waiting for any consumer.

```text
client -> Exam Scheduler -> Room Booking
                 |
                 v  topic exchange exams.events (durable), key exam.scheduled
        +--------+-----------+
  notifications          timetable            <- one durable queue per consumer
  notifier x2            timetable x1
  -> outbox.log          -> timetable.json
  .retry.1 (1 s) .retry.2 (2 s) .dlq          <- per queue
```

## Files

| File | Purpose |
|---|---|
| `messaging.py` | Topology, confirmed persistent publish, reliable consume loop |
| `notifier.py` | "Emails" the students (one line per exam in the outbox) |
| `timetable.py` | Exams per day in a JSON file |
| `run_experiment.py` | Step 4 in one command |
| `exam-scheduler-service/`, `room-booking-service/`, `exams-client/` | From Lab 5 |

## Setup (PowerShell, from `lab6-assignment`)

RabbitMQ with Docker:

```powershell
docker run -d --name rabbit -p 5672:5672 -p 15672:15672 rabbitmq:3-management
```

Python:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r room-booking-service\requirements.txt -r exam-scheduler-service\requirements.txt -r exams-client\requirements.txt
```

## Run step 4 automatically

Ports 8000 and 8001 must be free. The script **deletes `data_runtime/`** and purges this lab's queues first.

```powershell
python run_experiment.py
```

## Run by hand

Activate the venv in each terminal.

```powershell
# 1: Room Booking
$env:FAILURE_RATE="0"
uvicorn main:app --app-dir room-booking-service --port 8000
# 2: Exam Scheduler
uvicorn main:app --app-dir exam-scheduler-service --port 8001
# 3 and 4: two notifiers (30% failures)
$env:NOTIFIER_FAILURE_RATE="0.3"; $env:NOTIFIER_WORK_SECONDS="0.3"
python notifier.py --name notifier-1     # in terminal 4 use notifier-2
# 5: timetable (one copy only)
python timetable.py
# 6: client; press Ctrl+C in a notifier terminal half way
python exams-client\exams.py schedule-batch data\exams.csv
```

Start from empty databases when running by hand: a replayed or already booked exam gives the same `message_id`, so consumers skip it. The dates in `exams.csv` start on 2027-01-11; after that day the services reject them as past dates.

## Design decisions

- **No waiting:** publishing runs as a background task after the response. The Scheduler never calls a consumer.
- **Broker down:** the exam is still scheduled and a `publish_failed` line with the whole event is logged.
- **Nothing lost:** durable exchange and queues, persistent messages, publisher confirms. The publisher also declares the queues. A consumer acks only after its work, or after the broker confirmed the retry/DLQ copy.
- **Retries:** 3 attempts in total. The message waits in a TTL queue (1 s, then 2 s) and returns only to its own consumer's queue, so the consumer is never blocked by `sleep`.
- **DLQ:** after 3 failed attempts, or at once for a malformed message.
- **Nothing twice:** both notifiers share one SQLite table of handled `message_id`s. If a worker dies after writing the outbox line but before the commit, the line is found and not written again. The timetable saves the row and the `message_id` in one atomic file replace.
- **`message_id`:** `uuid5` of the `exam_id`, unique per exam and identical if published again.

## Step 4 results

Measured with `run_experiment.py` on Linux, RabbitMQ 3.12. Which exams fail is random, so another run gives different numbers.

| Measurement | Result |
|---|---|
| Client | 30 new, 0 rejected, 0 unknown |
| Events published | 30 / 30 |
| notifier-2 killed | when the outbox had 15 lines |
| Emails | 29: notifier-1 = 20, notifier-2 = 9, none sent twice |
| Retries | 12, over 10 messages |
| `notifications.dlq` | 2: EXAM-027 (failed 3 times) and one malformed test message |
| `timetable.dlq` | 1: the malformed test message |
| Timetable | 30 rows, 30 unique exams, 0 duplicates, 0 missing |

29 emails + EXAM-027 in the DLQ = 30. The malformed message is sent on purpose by the script and reaches both queues.

Extra checks: with RabbitMQ stopped, an exam was still answered with HTTP 201 and `publish_failed` was logged. Republishing 29 already handled events (one with its `handled` row deleted, to imitate a crash before commit) added no email and no timetable row.

## Log lines of a retried event

Retried, then delivered:

```json
{"ts":"2026-12-22T11:23:45.678+00:00","service":"notifications","event":"retry_scheduled","error":"simulated mail server failure","delay_ms":1000,"worker":"notifier-1","message_id":"f1dbf398-b847-565a-b9d3-19d0b839a42e","attempt":1,"exam_id":"EXAM-008"}
{"ts":"2026-12-22T11:23:48.414+00:00","service":"notifications","event":"done","redelivered":false,"worker":"notifier-1","message_id":"f1dbf398-b847-565a-b9d3-19d0b839a42e","attempt":2,"exam_id":"EXAM-008"}
```

Failed 3 times and dead-lettered (EXAM-027):

```json
{"ts":"2026-12-22T11:23:49.927+00:00","service":"notifications","event":"retry_scheduled","error":"simulated mail server failure","delay_ms":1000,"worker":"notifier-1","message_id":"04610394-7a57-5073-a93f-2d2940fb9be6","attempt":1,"exam_id":"EXAM-027"}
{"ts":"2026-12-22T11:23:52.964+00:00","service":"notifications","event":"retry_scheduled","error":"simulated mail server failure","delay_ms":2000,"worker":"notifier-1","message_id":"04610394-7a57-5073-a93f-2d2940fb9be6","attempt":2,"exam_id":"EXAM-027"}
{"ts":"2026-12-22T11:23:55.267+00:00","service":"notifications","event":"dead_lettered","reason":"max_attempts","error":"simulated mail server failure","worker":"notifier-1","message_id":"04610394-7a57-5073-a93f-2d2940fb9be6","attempt":3,"exam_id":"EXAM-027"}
```

## Known limitations

- An event whose publish failed (or a Scheduler crash right after the booking) is not re-sent automatically. A transactional outbox table would fix this.
- Only one timetable copy may run.
- DLQ messages are inspected and re-sent by hand.
