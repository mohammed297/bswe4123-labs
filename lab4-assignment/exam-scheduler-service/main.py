from __future__ import annotations
import json, logging, os, time, uuid
from datetime import date
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

ROOM_BOOKING_URL = os.getenv("ROOM_BOOKING_URL", "http://127.0.0.1:8000").rstrip("/")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "1.0"))
MAX_RETRIES = max(0, int(os.getenv("MAX_RETRIES", "3")))
BACKOFF_BASE_SECONDS = float(os.getenv("BACKOFF_BASE_SECONDS", "0.5"))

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
          "retry_count": request.state.retry_count})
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


@app.get("/config")
def get_config():
    return {"room_booking_url": ROOM_BOOKING_URL, "timeout_seconds": REQUEST_TIMEOUT,
            "max_retries": MAX_RETRIES, "backoff_base_seconds": BACKOFF_BASE_SECONDS,
            "retry_delays_seconds": [BACKOFF_BASE_SECONDS * (2 ** i) for i in range(MAX_RETRIES)]}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/exams", response_model=ExamResult, status_code=201)
def schedule_exam(exam: ExamRequest, request: Request, response: Response):
    booking_id = f"exam-{exam.exam_id}"
    # Deterministic idempotency key: the same exam always maps to the same booking.
    old = existing_exam(request, exam, booking_id)
    if old:
        booking, room = old
        response.status_code = 200
        return result_for(exam, booking, room, 200)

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
            response.status_code = booking_response.status_code
            return result_for(exam, booking, room, booking_response.status_code)
        if booking_response.status_code == 409:
            # A concurrent request may have created this exam. Check its deterministic ID.
            old = existing_exam(request, exam, booking_id)
            if old:
                booking, old_room = old
                response.status_code = 200
                return result_for(exam, booking, old_room, 200)
            continue
        if booking_response.status_code == 404:
            continue
        parse_upstream(booking_response, {200, 201})
    raise HTTPException(409, "No free room large enough for this exam")
