"""Timetable consumer: keeps the list of exams per day in a JSON file.

Run ONE copy: the JSON file is not locked between processes."""
from __future__ import annotations

import json
import os
from pathlib import Path

import messaging

DATA = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent / "data_runtime")))
FILE = DATA / "timetable.json"


def load() -> dict:
    if not FILE.exists():
        return {"handled": [], "days": {}}
    return json.loads(FILE.read_text(encoding="utf-8"))


def add_exam(event: dict) -> str:
    state = load()
    if event["message_id"] in state["handled"]:
        return "duplicate"
    exams = state["days"].setdefault(event["day"], [])
    exams.append({key: event[key] for key in
                  ("exam_id", "course_code", "start_hour", "end_hour", "room_id", "students")})
    exams.sort(key=lambda e: (e["start_hour"], e["exam_id"]))
    state["handled"].append(event["message_id"])
    # The row and its message_id are saved in ONE atomic replace, so a crash
    # leaves either both or neither.
    temp = FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, FILE)
    return "done"


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    messaging.consume("timetable", "timetable-1", add_exam)


if __name__ == "__main__":
    main()
