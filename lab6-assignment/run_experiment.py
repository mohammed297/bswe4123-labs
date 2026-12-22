"""Step 4 in one command. RabbitMQ must already be running.

Starts both services, two notifiers (30% failures) and the timetable, schedules
data/exams.csv with the Lab 5 client, kills notifier-2 half way, then reports.
It DELETES data_runtime/ and purges this lab's queues first."""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import httpx

import messaging

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data_runtime"
LOGS = DATA / "logs"
OUTBOX = DATA / "outbox.log"
processes: list[subprocess.Popen] = []


def start(name: str, args: list[str], **env) -> subprocess.Popen:
    log_file = (LOGS / f"{name}.log").open("w", encoding="utf-8")
    process = subprocess.Popen([sys.executable, *args], cwd=ROOT, stdout=log_file,
                               stderr=subprocess.STDOUT,
                               env={**os.environ, "PYTHONUNBUFFERED": "1", **env})
    processes.append(process)
    return process


def wait_http(url: str) -> None:
    for _ in range(100):
        try:
            if httpx.get(url, trust_env=False, timeout=1).is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"service did not start: {url} (see data_runtime/logs)")


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def events(name: str) -> list[dict]:
    found = []
    for line in lines(LOGS / f"{name}.log"):
        try:
            found.append(json.loads(line))
        except ValueError:
            pass  # uvicorn's own start-up lines are not JSON
    return found


def all_queues() -> list[str]:
    return [name for q in messaging.QUEUES for name in
            (q, f"{q}.dlq", *(f"{q}.retry.{i}" for i in range(1, len(messaging.RETRY_DELAYS_MS) + 1)))]


def depth(channel, queue: str) -> int:
    return channel.queue_declare(queue, passive=True).method.message_count


def read_dlq(channel, queue: str) -> list[bytes]:
    """Read without acking: the messages stay in the queue."""
    bodies = []
    while True:
        method, _, body = channel.basic_get(queue, auto_ack=False)
        if method is None:
            return bodies
        bodies.append(body)


def main() -> None:
    shutil.rmtree(DATA, ignore_errors=True)
    LOGS.mkdir(parents=True)
    connection = messaging.connect()
    channel = connection.channel()
    messaging.declare_topology(channel)
    for queue in all_queues():
        channel.queue_purge(queue)
    connection.close()

    total = len(list(csv.DictReader((ROOT / "data" / "exams.csv").open(encoding="utf-8"))))
    uvicorn = ["-m", "uvicorn", "main:app", "--host", "127.0.0.1"]
    start("room", [*uvicorn, "--app-dir", "room-booking-service", "--port", "8000"],
          FAILURE_RATE="0", ROOM_DB_PATH=str(DATA / "rooms.db"))
    start("scheduler", [*uvicorn, "--app-dir", "exam-scheduler-service", "--port", "8001"],
          IDEMPOTENCY_DB=str(DATA / "idempotency.db"), SIMULATE_FIRST_REPLY_LOSS="0")
    wait_http("http://127.0.0.1:8000/health")
    wait_http("http://127.0.0.1:8001/health")
    failing = {"NOTIFIER_FAILURE_RATE": "0.3", "NOTIFIER_WORK_SECONDS": "0.3"}
    start("notifier-1", ["notifier.py", "--name", "notifier-1"], **failing)
    second = start("notifier-2", ["notifier.py", "--name", "notifier-2"], **failing)
    start("timetable", ["timetable.py"])
    time.sleep(1)

    client = start("client", ["exams-client/exams.py", "schedule-batch", "data/exams.csv"],
                   CLIENT_LOG=str(LOGS / "client.jsonl"), NO_PROXY="127.0.0.1,localhost")
    deadline = time.time() + 120
    while len(lines(OUTBOX)) < total // 2:
        if time.time() > deadline:
            raise SystemExit("outbox did not reach half way (see data_runtime/logs)")
        time.sleep(0.05)
    second.kill()
    at_kill = len(lines(OUTBOX))
    client.wait(timeout=120)

    # One broken message, so the DLQ path is shown even if no exam fails 3 times.
    connection = messaging.connect()
    channel = connection.channel()
    channel.confirm_delivery()
    messaging.publish(channel, messaging.EXCHANGE, messaging.ROUTING_KEY,
                      b'{"this is": "not an exam"', "malformed-test")

    quiet_since = None
    while True:
        dead = sum(e["event"] == "dead_lettered" and e.get("reason") == "max_attempts"
                   for n in ("notifier-1", "notifier-2") for e in events(n))
        waiting = sum(depth(channel, q) for q in all_queues() if not q.endswith(".dlq"))
        timetable = json.loads((DATA / "timetable.json").read_text()) if (DATA / "timetable.json").exists() else {"days": {}}
        rows = [e["exam_id"] for day in timetable["days"].values() for e in day]
        finished = len(lines(OUTBOX)) + dead >= total and len(rows) >= total and waiting == 0
        quiet_since = (quiet_since or time.time()) if finished else None
        if quiet_since and time.time() - quiet_since > 3:
            break
        if time.time() > deadline:
            print("WARNING: timed out before everything was handled")
            break
        time.sleep(0.5)

    outbox = lines(OUTBOX)
    per_worker = Counter(line.split("worker=")[1].split()[0] for line in outbox)
    emailed = Counter(line.split("exam=")[1].split()[0] for line in outbox)
    logs = [e for n in ("notifier-1", "notifier-2") for e in events(n)]
    retries = [e for e in logs if e["event"] == "retry_scheduled"]
    published = sum(e.get("event") == "event_published" for e in events("scheduler"))
    row_count = Counter(rows)

    print("=== client");  print("\n".join(l for l in lines(LOGS / "client.log") if l.startswith(("BATCH", "CLIENT"))))
    print(f"=== events published: {published}/{total}")
    print(f"=== notifier-2 killed when the outbox had {at_kill} lines")
    print(f"emails: {len(outbox)} | per worker: {dict(sorted(per_worker.items()))} | "
          f"exams emailed twice: {sum(c > 1 for c in emailed.values())}")
    print(f"retries: {len(retries)} over {len({e['message_id'] for e in retries})} messages")
    for queue in messaging.QUEUES:
        bodies = read_dlq(channel, f"{queue}.dlq")
        print(f"{queue}.dlq: {len(bodies)} -> {[b.decode(errors='replace') for b in bodies]}")
    print(f"timetable: {len(rows)} rows, {len(row_count)} unique exams, "
          f"duplicates: {sum(c > 1 for c in row_count.values())}, missing: {total - len(row_count)}")
    connection.close()

    if retries:
        attempts = Counter(e["message_id"] for e in retries)
        chosen = attempts.most_common(1)[0][0]
        print("=== log lines of one retried event")
        for e in sorted((e for e in logs if e.get("message_id") == chosen), key=lambda e: e["ts"]):
            print(json.dumps(e, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    finally:
        for process in processes:
            process.kill()
