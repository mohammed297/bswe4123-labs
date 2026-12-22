#!/usr/bin/env python3
"""Safe command-line client for the Campus Exam Scheduler."""
from __future__ import annotations
import argparse
import csv
import math
import json
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

BASE_URL = os.getenv("EXAM_SCHEDULER_URL", "http://127.0.0.1:8001").rstrip("/")
TIMEOUT = float(os.getenv("CLIENT_TIMEOUT", "1.0"))
RETRIES = max(0, int(os.getenv("CLIENT_RETRIES", "2")))
BACKOFF = float(os.getenv("CLIENT_BACKOFF_SECONDS", "0.25"))
LOG_PATH = Path(os.getenv("CLIENT_LOG", str(Path(__file__).resolve().parent.parent / "logs" / "client.jsonl")))


def log_event(event: dict[str, Any]) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, separators=(",", ":"), default=str) + "\n")


def request_with_retry(method: str, path: str, *, request_id: str,
                       idempotency_key: str | None = None, json_body=None,
                       params=None, retries: int = RETRIES, timeout: float = TIMEOUT):
    headers = {"X-Request-ID": request_id}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    # POST is retried only when it carries an Idempotency-Key.
    attempts = retries + 1 if method.upper() != "POST" or idempotency_key else 1
    url = BASE_URL + path
    operation_started = time.perf_counter()
    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        try:
            response = httpx.request(method, url, headers=headers, json=json_body,
                                     params=params, timeout=timeout)
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            log_event({"service": "exam-client", "event": "http_request",
                       "request_id": request_id, "method": method, "path": path,
                       "status": response.status_code, "duration_ms": elapsed_ms,
                       "attempt": attempt, "idempotency_key": idempotency_key})
            if response.status_code >= 500 and attempt < attempts:
                delay = BACKOFF * (2 ** (attempt - 1))
                log_event({"service": "exam-client", "event": "retry",
                           "request_id": request_id, "attempt": attempt,
                           "reason": f"http_{response.status_code}", "backoff_seconds": delay,
                           "idempotency_key": idempotency_key})
                time.sleep(delay)
                continue
            total_ms = round((time.perf_counter() - operation_started) * 1000, 2)
            log_event({"service": "exam-client", "event": "operation_complete", "request_id": request_id,
                       "method": method, "path": path, "status": response.status_code,
                       "duration_ms": total_ms, "attempts": attempt, "idempotency_key": idempotency_key})
            return response, total_ms, attempt, None
        except (httpx.TimeoutException, httpx.ConnectError, httpx.TransportError) as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            reason = f"{type(exc).__name__}: {exc}"
            log_event({"service": "exam-client", "event": "transport_error",
                       "request_id": request_id, "method": method, "path": path,
                       "duration_ms": elapsed_ms, "attempt": attempt,
                       "reason": type(exc).__name__, "idempotency_key": idempotency_key})
            if attempt >= attempts:
                total_ms = round((time.perf_counter() - operation_started) * 1000, 2)
                log_event({"service": "exam-client", "event": "operation_complete", "request_id": request_id,
                           "method": method, "path": path, "status": "unknown",
                           "duration_ms": total_ms, "attempts": attempt, "idempotency_key": idempotency_key})
                return None, total_ms, attempt, reason
            delay = BACKOFF * (2 ** (attempt - 1))
            log_event({"service": "exam-client", "event": "retry",
                       "request_id": request_id, "attempt": attempt,
                       "reason": type(exc).__name__, "backoff_seconds": delay,
                       "idempotency_key": idempotency_key})
            time.sleep(delay)
    return None, 0.0, attempts, "No response"


def exam_body(args) -> dict[str, Any]:
    return {"exam_id": args.exam_id, "course_code": args.course_code,
            "day": args.day, "start_hour": args.start_hour,
            "end_hour": args.end_hour, "students": args.students}


def error_summary(payload: Any) -> str:
    if not isinstance(payload, dict):
        return str(payload)
    error = payload.get("error", payload)
    message = error.get("message", "Request failed")
    details = error.get("details") or []
    problems = [f"{item.get('field', 'input')}: {item.get('message', 'invalid')}" for item in details]
    return message + (" | " + "; ".join(problems) if problems else "")


def print_result(label: str, request_id: str, response, elapsed_ms: float,
                 attempts: int, transport_error: str | None = None) -> tuple[str, int | None]:
    if response is None:
        print(f"{label}: unknown | request_id={request_id} | attempts={attempts} | reason={transport_error}")
        return "unknown", None
    try:
        payload = response.json()
    except ValueError:
        payload = {"message": response.text[:200]}
    code = response.status_code
    if code in (200, 201):
        state = "replayed" if code == 200 else "new"
        room = payload.get("room", {}).get("id", "?") if isinstance(payload, dict) else "?"
        print(f"{label}: {state} | HTTP {code} | room={room} | request_id={request_id} | attempts={attempts} | {elapsed_ms:.2f} ms")
    elif code == 422:
        print(f"{label}: rejected | HTTP 422 | request_id={request_id} | {error_summary(payload)}")
    else:
        print(f"{label}: HTTP {code} | request_id={request_id} | {error_summary(payload)}")
    if code >= 500:  # e.g. 504: the booking may have been made
        return "unknown", code
    return ("new" if code == 201 else "replayed" if code == 200 else "rejected"), code


def command_rooms(_args):
    rid = str(uuid.uuid4())
    response, elapsed, attempts, error = request_with_retry("GET", "/rooms", request_id=rid)
    if response is None:
        print(f"rooms: unknown | request_id={rid} | {error}")
        return 2
    print(f"rooms: HTTP {response.status_code} | request_id={rid}")
    if response.is_success:
        for room in response.json():
            print(f"  {room['id']} | {room['building']} | capacity={room['capacity']}")
    else:
        print(error_summary(response.json()))
    return 0 if response.is_success else 1


def command_schedule(args):
    rid = str(uuid.uuid4())
    key = args.key or f"exam-{args.exam_id}"
    response, elapsed, attempts, error = request_with_retry("POST", "/exams", request_id=rid,
        idempotency_key=key, json_body=exam_body(args))
    state, code = print_result(args.exam_id, rid, response, elapsed, attempts, error)
    return 0 if state in ("new", "replayed") else 1


def command_show(args):
    rid = str(uuid.uuid4())
    response, elapsed, attempts, error = request_with_retry("GET", f"/exams/{args.exam_id}", request_id=rid)
    if response is None:
        print(f"{args.exam_id}: unknown | request_id={rid} | {error}")
        return 2
    print(f"{args.exam_id}: HTTP {response.status_code} | request_id={rid}")
    if response.is_success:
        print(json.dumps(response.json(), indent=2))
    else:
        print(error_summary(response.json()))
    return 0 if response.is_success else 1


def command_batch(args):
    counts = {"new": 0, "replayed": 0, "rejected": 0, "unknown": 0}
    durations = []
    with open(args.csv_file, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        required = {"exam_id", "course_code", "day", "start_hour", "end_hour", "students"}
        if not required.issubset(set(reader.fieldnames or [])):
            print("CSV must contain: " + ", ".join(sorted(required)), file=sys.stderr)
            return 2
        for row in reader:
            rid = str(uuid.uuid4())
            key = f"exam-{row['exam_id']}"  # stable across batch runs
            try:
                body = {"exam_id": row["exam_id"], "course_code": row["course_code"],
                        "day": row["day"], "start_hour": int(row["start_hour"]),
                        "end_hour": int(row["end_hour"]), "students": int(row["students"])}
            except (TypeError, ValueError) as exc:
                counts["rejected"] += 1
                print(f"{row.get('exam_id', '?')}: rejected | local CSV error: {exc}")
                continue
            response, elapsed, attempts, error = request_with_retry("POST", "/exams",
                request_id=rid, idempotency_key=key, json_body=body,
                retries=args.retries, timeout=args.timeout)
            durations.append(elapsed)
            state, _ = print_result(row["exam_id"], rid, response, elapsed, attempts, error)
            counts[state] += 1
    print("BATCH SUMMARY: " + json.dumps(counts, sort_keys=True))
    if durations:
        ordered = sorted(durations)
        def percentile(p):
            index = max(0, min(len(ordered)-1, math.ceil(p * len(ordered)) - 1))
            return ordered[index]
        print(f"CLIENT TIMING: n={len(ordered)} p50={percentile(.50):.2f} ms p95={percentile(.95):.2f} ms")
    return 0 if counts["unknown"] == 0 else 2


def build_parser():
    parser = argparse.ArgumentParser(description="Safe command-line client for the Exams Office")
    sub = parser.add_subparsers(dest="command", required=True)
    rooms = sub.add_parser("rooms", help="list rooms")
    rooms.set_defaults(func=command_rooms)
    schedule = sub.add_parser("schedule", help="schedule one exam")
    for name, typ in [("exam_id", str), ("course_code", str), ("day", str),
                      ("start_hour", int), ("end_hour", int), ("students", int)]:
        schedule.add_argument("--" + name.replace("_", "-"), dest=name, required=True, type=typ)
    schedule.add_argument("--key", help="explicit Idempotency-Key; defaults to exam-<exam_id>")
    schedule.set_defaults(func=command_schedule)
    show = sub.add_parser("show", help="show one exam booking")
    show.add_argument("exam_id")
    show.set_defaults(func=command_show)
    batch = sub.add_parser("schedule-batch", help="schedule exams from a CSV file")
    batch.add_argument("csv_file")
    batch.add_argument("--retries", type=int, default=RETRIES)
    batch.add_argument("--timeout", type=float, default=TIMEOUT)
    batch.set_defaults(func=command_batch)
    return parser


if __name__ == "__main__":
    args = build_parser().parse_args()
    raise SystemExit(args.func(args))
