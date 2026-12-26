from __future__ import annotations
import json, logging, os, sys, time, uuid, sqlite3, hashlib
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import messaging  # noqa: E402  (shared module in the lab folder)

ROOM_BOOKING_URL = os.getenv("ROOM_BOOKING_URL", "http://127.0.0.1:8000").rstrip("/")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "1.0"))
MAX_RETRIES = max(0, int(os.getenv("MAX_RETRIES", "3")))
BACKOFF_BASE_SECONDS = float(os.getenv("BACKOFF_BASE_SECONDS", "0.5"))
IDEMPOTENCY_DB = os.getenv("IDEMPOTENCY_DB", str(__import__("pathlib").Path(__file__).resolve().parent / "idempotency.db"))
SIMULATE_FIRST_REPLY_LOSS = os.getenv("SIMULATE_FIRST_REPLY_LOSS", "0").lower() in {"1", "true", "yes"}
LOST_REPLY_DELAY_SECONDS = float(os.getenv("LOST_REPLY_DELAY_SECONDS", "2.0"))

logger = logging.getLogger("exam_scheduler")
logger.setLevel(logging.INFO)
logger.handlers.clear()
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(handler)
logger.propagate = False

app = FastAPI(title="Exam Scheduler Service", version="2.0.0")


def emit(event: dict) -> None:
    logger.info(json.dumps(event, separators=(",", ":"), default=str))


def error_payload(request_id: str, code: str, message: str, details=None):
    error = {"code": code, "message": message, "request_id": request_id}
    if details is not None:
        error["details"] = details
    return {"error": error}


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    request.state.retry_count = 0
    started = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Retry-Count"] = str(request.state.retry_count)
    emit({"service": "exam-scheduler", "event": "request", "request_id": request_id,
          "method": request.method, "path": request.url.path,
          "status": response.status_code, "duration_ms": elapsed_ms,
          "retry_count": request.state.retry_count,
          "idempotency_replayed": getattr(request.state, "idempotency_replayed", False),
          "idempotency_key": request.headers.get("Idempotency-Key")})
    return response


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    codes = {409: "NO_ROOM_AVAILABLE", 422: "VALIDATION_ERROR", 502: "UPSTREAM_ERROR",
             503: "UPSTREAM_UNREACHABLE", 504: "UPSTREAM_TIMEOUT"}
    return JSONResponse(status_code=exc.status_code, content=error_payload(
        getattr(request.state, "request_id", "unknown"), codes.get(exc.status_code, "HTTP_ERROR"), str(exc.detail)))


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    details = [{"field": ".".join(str(x) for x in e.get("loc", []) if x != "body"),
                "message": e.get("msg", "Invalid value"), "type": e.get("type", "value_error")}
               for e in exc.errors()]
    # Pydantic's after-model validators do not run when another field is invalid.
    # Inspect the raw body as well so independent date/time problems are still reported together.
    try:
        raw = await request.json()
    except Exception:
        raw = {}
    if isinstance(raw, dict):
        from datetime import date as _date
        try:
            raw_day = _date.fromisoformat(str(raw.get("day", "")))
            if raw_day < _date.today() and not any(d["field"] == "day" for d in details):
                details.append({"field": "day", "message": "day must not be in the past", "type": "value_error"})
        except (TypeError, ValueError):
            pass
        try:
            start, end = int(raw.get("start_hour")), int(raw.get("end_hour"))
            if end <= start and not any("end_hour" in d["message"] for d in details):
                details.append({"field": "end_hour", "message": "end_hour must be after start_hour", "type": "value_error"})
        except (TypeError, ValueError):
            pass
    return JSONResponse(status_code=422, content=error_payload(
        getattr(request.state, "request_id", "unknown"), "VALIDATION_ERROR",
        "Request validation failed", details))


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content=error_payload(
        getattr(request.state, "request_id", "unknown"), "INTERNAL_ERROR",
        "An unexpected error occurred"))


class ExamRequest(BaseModel):
    exam_id: str = Field(pattern=r"^EXAM-[A-Z0-9]{3,10}$")
    course_code: str = Field(pattern=r"^[A-Z]{2,6}-\d{3,4}$")
    day: date
    start_hour: int = Field(ge=8, le=20)
    end_hour: int = Field(ge=8, le=20)
    students: int = Field(ge=1, le=500)

    @model_validator(mode="after")
    def validate_exam(self):
        problems = []
        if self.end_hour <= self.start_hour:
            problems.append("end_hour must be after start_hour")
        if self.day < date.today():
            problems.append("day must not be in the past")
        if problems:
            raise ValueError("; ".join(problems))
        return self


class ExamResult(BaseModel):
    exam_id: str
    course_code: str
    day: date
    start_hour: int
    end_hour: int
    students: int
    room: dict[str, Any]
    booking_id: str
    booking_status: int


def retryable_request(request: Request, method: str, path: str, **kwargs) -> httpx.Response:
    """Retry only timeouts, connection errors and upstream 5xx responses."""
    url = f"{ROOM_BOOKING_URL}{path}"
    request_id = request.state.request_id
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["X-Request-ID"] = request_id
    last_reason = "unknown"
    for attempt in range(1, MAX_RETRIES + 2):
        try:
            result = httpx.request(method, url, timeout=REQUEST_TIMEOUT, headers=headers, **kwargs)
            if result.status_code < 500:
                return result  # 404 and 409 are deliberately not retried.
            last_reason = f"upstream_http_{result.status_code}"
        except httpx.TimeoutException as exc:
            last_reason = f"timeout:{type(exc).__name__}"
            request.state.last_failure_kind = "timeout"
        except httpx.ConnectError as exc:
            last_reason = f"connection_error:{type(exc).__name__}"
            request.state.last_failure_kind = "connection"
        except httpx.TransportError as exc:
            last_reason = f"transport_error:{type(exc).__name__}"
            request.state.last_failure_kind = "connection"

        if attempt > MAX_RETRIES:
            if last_reason.startswith("upstream_http_"):
                raise HTTPException(502, f"Room Booking Service returned {last_reason} after {attempt} attempts")
            if getattr(request.state, "last_failure_kind", "connection") == "timeout":
                raise HTTPException(504, f"Room Booking Service timed out after {attempt} attempts")
            raise HTTPException(503, f"Room Booking Service could not be reached after {attempt} attempts")

        delay = BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
        request.state.retry_count += 1
        emit({"service": "exam-scheduler", "event": "retry", "request_id": request_id,
              "method": method, "path": path, "attempt": attempt,
              "next_attempt": attempt + 1, "reason": last_reason, "backoff_seconds": delay})
        time.sleep(delay)
    raise HTTPException(503, "Room Booking Service unavailable")


def parse_upstream(response: httpx.Response, expected: set[int]):
    if response.status_code not in expected:
        if response.status_code == 409:
            raise HTTPException(409, "Room Booking Service reported a booking conflict")
        raise HTTPException(502, f"Unexpected Room Booking Service response: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise HTTPException(502, "Room Booking Service returned invalid JSON")


def booking_payload(exam: ExamRequest, room_id: str):
    return {"room_id": room_id, "day": exam.day.isoformat(), "start_hour": exam.start_hour,
            "end_hour": exam.end_hour, "purpose": f"Exam {exam.course_code} - {exam.students} students"}


def existing_exam(request: Request, exam: ExamRequest, booking_id: str):
    response = retryable_request(request, "GET", f"/bookings/{booking_id}")
    if response.status_code == 404:
        return None
    saved = parse_upstream(response, {200})
    expected = booking_payload(exam, saved["room_id"])
    if any(saved.get(k) != v for k, v in expected.items()):
        raise HTTPException(409, "This exam_id has already been used with different exam details")
    room_response = retryable_request(request, "GET", f"/rooms/{saved['room_id']}")
    room = parse_upstream(room_response, {200})
    return saved, room


def result_for(exam, booking, room, booking_status):
    return ExamResult(exam_id=exam.exam_id, course_code=exam.course_code, day=exam.day,
        start_hour=exam.start_hour, end_hour=exam.end_hour, students=exam.students,
        room=room, booking_id=booking["id"], booking_status=booking_status)


def initialize_idempotency_db():
    with sqlite3.connect(IDEMPOTENCY_DB, timeout=15) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS idempotency (
            key TEXT PRIMARY KEY, body_hash TEXT NOT NULL,
            response_json TEXT NOT NULL, original_status INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE TABLE IF NOT EXISTS simulated_lost_replies (key TEXT PRIMARY KEY)")


def get_idempotent_response(key: str):
    initialize_idempotency_db()
    with sqlite3.connect(IDEMPOTENCY_DB, timeout=15) as db:
        row = db.execute("SELECT body_hash, response_json, original_status FROM idempotency WHERE key=?", (key,)).fetchone()
    return row


def save_idempotent_response(key: str, body_hash: str, payload: dict, original_status: int):
    initialize_idempotency_db()
    with sqlite3.connect(IDEMPOTENCY_DB, timeout=15) as db:
        db.execute("INSERT OR IGNORE INTO idempotency(key, body_hash, response_json, original_status) VALUES (?, ?, ?, ?)",
                   (key, body_hash, json.dumps(payload, separators=(",", ":"), default=str), original_status))
        row = db.execute("SELECT body_hash FROM idempotency WHERE key=?", (key,)).fetchone()
        if row and row[0] != body_hash:
            raise HTTPException(422, "Idempotency-Key was already used with a different request body")



def maybe_simulate_lost_first_reply(key: str):
    """Commit the operation, then delay its first response so the client times out."""
    if not SIMULATE_FIRST_REPLY_LOSS:
        return
    with sqlite3.connect(IDEMPOTENCY_DB, timeout=15) as db:
        cursor = db.execute("INSERT OR IGNORE INTO simulated_lost_replies(key) VALUES (?)", (key,))
        first = cursor.rowcount == 1
    if first:
        emit({"service": "exam-scheduler", "event": "simulated_lost_reply",
              "idempotency_key": key, "delay_seconds": LOST_REPLY_DELAY_SECONDS})
        time.sleep(LOST_REPLY_DELAY_SECONDS)


def publish_exam_scheduled(result: dict, request_id: str) -> None:
    """Runs after the response is sent. A broker failure never fails the exam."""
    # Same exam -> same id, so publishing it again (recovery path) is harmless.
    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"exam.scheduled:{result['exam_id']}"))
    event = {"message_id": message_id, "type": messaging.ROUTING_KEY,
             "occurred_at": datetime.now(timezone.utc).isoformat(),
             **{k: result[k] for k in ("exam_id", "course_code", "day", "start_hour", "end_hour", "students")},
             "room_id": result["room"]["id"]}
    fields = {"service": "exam-scheduler", "request_id": request_id,
              "message_id": message_id, "exam_id": result["exam_id"]}
    try:
        messaging.publish_event(event)
        emit({**fields, "event": "event_published"})
    except Exception as exc:
        # The booking stands. The event is in this log line so it can be re-sent.
        emit({**fields, "event": "publish_failed", "error": f"{type(exc).__name__}: {exc}",
              "unpublished_event": event})


def body_fingerprint(exam: ExamRequest) -> str:
    canonical = json.dumps(exam.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@app.get("/config")
def get_config():
    return {"room_booking_url": ROOM_BOOKING_URL, "timeout_seconds": REQUEST_TIMEOUT,
            "max_retries": MAX_RETRIES, "backoff_base_seconds": BACKOFF_BASE_SECONDS,
            "retry_delays_seconds": [BACKOFF_BASE_SECONDS * (2 ** i) for i in range(MAX_RETRIES)]}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/live")
def live():
    """The process answers. No dependencies are checked."""
    return {"status": "alive"}


@app.get("/health/ready")
def ready():
    """Ready only if the Room Booking Service is ready. RabbitMQ is left out on
    purpose: without it exams are still scheduled."""
    try:
        upstream = httpx.get(f"{ROOM_BOOKING_URL}/health/ready", timeout=REQUEST_TIMEOUT, trust_env=False)
        upstream.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(503, f"Room Booking Service is not ready: {type(exc).__name__}")
    return {"status": "ready"}


@app.get("/rooms")
def scheduler_list_rooms(request: Request):
    return parse_upstream(retryable_request(request, "GET", "/rooms"), {200})


@app.get("/exams/{exam_id}")
def show_exam(exam_id: str, request: Request):
    booking_id = f"exam-{exam_id}"
    booking_response = retryable_request(request, "GET", f"/bookings/{booking_id}")
    if booking_response.status_code == 404:
        raise HTTPException(404, f"No booking found for exam {exam_id}")
    booking = parse_upstream(booking_response, {200})
    room = parse_upstream(retryable_request(request, "GET", f"/rooms/{booking['room_id']}"), {200})
    return {"exam_id": exam_id, "booking_id": booking_id, "booking": booking, "room": room}


@app.post("/exams", response_model=ExamResult, status_code=201)
def schedule_exam(exam: ExamRequest, request: Request, response: Response,
                  background: BackgroundTasks):
    key = request.headers.get("Idempotency-Key")
    if not key or len(key) > 200:
        raise HTTPException(422, "A valid Idempotency-Key header is required (1-200 characters)")
    fingerprint = body_fingerprint(exam)
    previous = get_idempotent_response(key)
    if previous:
        old_hash, saved_json, original_status = previous
        if old_hash != fingerprint:
            raise HTTPException(422, "Idempotency-Key was already used with a different request body")
        response.status_code = 200
        request.state.idempotency_replayed = True
        return json.loads(saved_json)

    booking_id = f"exam-{exam.exam_id}"
    # The deterministic booking ID is a second line of defence if a process
    # crashes after the room service commits but before this idempotency record is saved.
    old = existing_exam(request, exam, booking_id)
    if old:
        booking, room = old
        result = result_for(exam, booking, room, 200).model_dump(mode="json")
        save_idempotent_response(key, fingerprint, result, 200)
        background.add_task(publish_exam_scheduled, result, request.state.request_id)
        maybe_simulate_lost_first_reply(key)
        response.status_code = 200
        return result

    rooms = parse_upstream(retryable_request(request, "GET", "/rooms"), {200})
    bookings = parse_upstream(retryable_request(request, "GET", "/bookings",
        params={"day": exam.day.isoformat()}), {200})
    candidates = sorted((r for r in rooms if r["capacity"] >= exam.students),
                        key=lambda r: (r["capacity"], r["id"]))
    if not candidates:
        raise HTTPException(409, "No room is large enough for this exam")

    for room in candidates:
        busy = any(b["room_id"] == room["id"] and exam.start_hour < b["end_hour"]
                   and b["start_hour"] < exam.end_hour for b in bookings)
        if busy:
            continue
        booking_response = retryable_request(request, "PUT", f"/bookings/{booking_id}",
                                               json=booking_payload(exam, room["id"]))
        if booking_response.status_code in (200, 201):
            booking = parse_upstream(booking_response, {200, 201})
            result = result_for(exam, booking, room, booking_response.status_code).model_dump(mode="json")
            save_idempotent_response(key, fingerprint, result, booking_response.status_code)
            background.add_task(publish_exam_scheduled, result, request.state.request_id)
            maybe_simulate_lost_first_reply(key)
            response.status_code = booking_response.status_code
            return result
        if booking_response.status_code == 409:
            old = existing_exam(request, exam, booking_id)
            if old:
                booking, old_room = old
                result = result_for(exam, booking, old_room, 200).model_dump(mode="json")
                save_idempotent_response(key, fingerprint, result, 200)
                background.add_task(publish_exam_scheduled, result, request.state.request_id)
                maybe_simulate_lost_first_reply(key)
                response.status_code = 200
                return result
            continue
        if booking_response.status_code == 404:
            continue
        parse_upstream(booking_response, {200, 201})
    raise HTTPException(409, "No free room large enough for this exam")

