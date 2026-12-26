"""Notifier consumer: "emails" the students of a course (one line in an outbox file)."""
from __future__ import annotations

import argparse
import os
import random
import socket
import sqlite3
import time
from pathlib import Path

import messaging

DATA = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent / "data_runtime")))
OUTBOX = DATA / "outbox.log"
DB = DATA / "notifier.db"                 # shared by all notifier copies
FAILURE_RATE = float(os.getenv("NOTIFIER_FAILURE_RATE", "0"))
WORK_SECONDS = float(os.getenv("NOTIFIER_WORK_SECONDS", "0"))


def already_in_outbox(message_id: str) -> bool:
    if not OUTBOX.exists():
        return False
    with OUTBOX.open(encoding="utf-8") as f:
        return any(f"message_id={message_id} " in line for line in f)


def send_email(event: dict, worker: str) -> str:
    time.sleep(WORK_SECONDS)
    db = sqlite3.connect(DB, timeout=30, isolation_level=None)
    try:
        # One writer at a time across both workers: check, send and record
        # cannot interleave.
        db.execute("BEGIN IMMEDIATE")
        message_id = event["message_id"]
        if db.execute("SELECT 1 FROM handled WHERE message_id=?", (message_id,)).fetchone():
            db.execute("COMMIT")
            return "duplicate"
        if random.random() < FAILURE_RATE:
            raise messaging.TemporaryFailure("simulated mail server failure")
        # If a worker died after writing the line but before COMMIT, the line is
        # already there: record it, do not send it twice.
        sent_before = already_in_outbox(message_id)
        if not sent_before:
            with OUTBOX.open("a", encoding="utf-8") as f:
                f.write(f"message_id={message_id} worker={worker} to=students-of-{event['course_code']} "
                        f"exam={event['exam_id']} day={event['day']} "
                        f"time={event['start_hour']}-{event['end_hour']} room={event['room_id']}\n")
                f.flush()
                os.fsync(f.fileno())
        db.execute("INSERT INTO handled(message_id) VALUES (?)", (message_id,))
        db.execute("COMMIT")
        return "duplicate" if sent_before else "done"
    finally:
        db.close()  # an open transaction is rolled back here


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default=socket.gethostname())
    name = parser.parse_args().name
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=30)
    db.execute("CREATE TABLE IF NOT EXISTS handled (message_id TEXT PRIMARY KEY)")
    db.commit()
    db.close()
    messaging.consume("notifications", name, lambda event: send_email(event, name))


if __name__ == "__main__":
    main()
