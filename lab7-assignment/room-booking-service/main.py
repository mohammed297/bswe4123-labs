from __future__ import annotations
import asyncio, json, logging, os, random, sqlite3, time, uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.base import BaseHTTPMiddleware

APP_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("ROOM_DB_PATH", str(APP_DIR / "room_booking.db")))
OPEN_HOUR, CLOSE_HOUR = 8, 20
FAILURE_RATE = min(1.0, max(0.0, float(os.getenv("FAILURE_RATE", "0.3"))))
DELAY_SECONDS = max(0.0, float(os.getenv("ROOM_SERVICE_DELAY_SECONDS", "0")))

logger = logging.getLogger("room_booking")
logger.setLevel(logging.INFO)
logger.handlers.clear()
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(_handler)
logger.propagate = False

app = FastAPI(title="Campus Room Booking Service", version="2.0.0")


def emit(event: dict) -> None:
    logger.info(json.dumps(event, separators=(",", ":"), default=str))


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    started = time.perf_counter()
    if DELAY_SECONDS:
        await asyncio.sleep(DELAY_SECONDS)
    # Inject a transient 503 failure, but do not randomly fail health checks.
    if not request.url.path.startswith("/health") and random.random() < FAILURE_RATE:
        response = JSONResponse(
            status_code=503,
            content=error_payload(request_id, "SIMULATED_FAILURE", "Temporary simulated Room Booking Service failure"),
        )
    else:
        response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    emit({"service": "room-booking", "event": "request", "request_id": request_id,
          "method": request.method, "path": request.url.path,
          "status": response.status_code, "duration_ms": elapsed_ms})
    return response


from fastapi.responses import JSONResponse


def error_payload(request_id: str, code: str, message: str, details=None):
    err = {"code": code, "message": message, "request_id": request_id}
    if details is not None:
        err["details"] = details
    return {"error": err}


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    codes = {404: "NOT_FOUND", 409: "CONFLICT", 422: "VALIDATION_ERROR"}
    return JSONResponse(status_code=exc.status_code,
        content=error_payload(getattr(request.state, "request_id", "unknown"),
                              codes.get(exc.status_code, "HTTP_ERROR"), str(exc.detail)))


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


class RoomIn(BaseModel):
    id: str = Field(pattern=r"^[A-Z]\d{3}$")
    building: str = Field(min_length=1, max_length=50)
    capacity: int = Field(gt=0, le=1000)


class BookingIn(BaseModel):
    room_id: str = Field(pattern=r"^[A-Z]\d{3}$")
    day: date
    start_hour: int = Field(ge=OPEN_HOUR, le=CLOSE_HOUR)
    end_hour: int = Field(ge=OPEN_HOUR, le=CLOSE_HOUR)
    purpose: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def valid_hours(self):
        if self.end_hour <= self.start_hour:
            raise ValueError("end_hour must be after start_hour")
        if self.day < date.today():
            raise ValueError("day must not be in the past")
        return self


class Booking(BookingIn):
    id: str


def connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def initialize_database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS rooms (id TEXT PRIMARY KEY, building TEXT NOT NULL, capacity INTEGER NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS bookings (
            id TEXT PRIMARY KEY, room_id TEXT NOT NULL, day TEXT NOT NULL,
            start_hour INTEGER NOT NULL, end_hour INTEGER NOT NULL, purpose TEXT NOT NULL,
            FOREIGN KEY(room_id) REFERENCES rooms(id))""")
        if db.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 0:
            db.executemany("INSERT OR IGNORE INTO rooms VALUES (?, ?, ?)", [
                ("B205", "Building B", 30), ("A101", "Building A", 80),
                ("C310", "Building C", 120), ("D410", "Building D", 200)])


@app.on_event("startup")
def startup():
    initialize_database()


def to_booking(row):
    return Booking(id=row["id"], room_id=row["room_id"], day=date.fromisoformat(row["day"]),
                   start_hour=row["start_hour"], end_hour=row["end_hour"], purpose=row["purpose"])


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/live")
def live():
    """The process answers. No dependencies are checked."""
    return {"status": "alive"}


@app.get("/health/ready")
def ready():
    """Can this copy do its job? It needs its database."""
    try:
        with connect() as db:
            db.execute("SELECT 1 FROM rooms LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise HTTPException(503, f"database not ready: {exc}")
    return {"status": "ready"}


@app.get("/config")
def config():
    return {"failure_rate": FAILURE_RATE, "delay_seconds": DELAY_SECONDS}


@app.get("/rooms", response_model=list[RoomIn])
def list_rooms():
    with connect() as db:
        rows = db.execute("SELECT * FROM rooms ORDER BY capacity, id").fetchall()
    return [RoomIn(**dict(r)) for r in rows]


@app.get("/rooms/{room_id}", response_model=RoomIn)
def get_room(room_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"Room {room_id} not found")
    return RoomIn(**dict(row))


@app.put("/bookings/{booking_id}", response_model=Booking)
def put_booking(booking_id: str, body: BookingIn, response: Response):
    import re
    if not re.fullmatch(r"exam-EXAM-[A-Z0-9]{3,10}", booking_id):
        raise HTTPException(422, "booking_id must contain a valid EXAM- exam id")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT id FROM rooms WHERE id=?", (body.room_id,)).fetchone() is None:
            raise HTTPException(404, f"Room {body.room_id} not found")
        old = db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
        if old:
            saved = to_booking(old)
            if saved.model_dump(exclude={"id"}) == body.model_dump():
                response.status_code = 200
                return saved
            raise HTTPException(409, "booking id already exists with different data")
        clash = db.execute("""SELECT id FROM bookings WHERE room_id=? AND day=?
            AND start_hour < ? AND ? < end_hour LIMIT 1""",
            (body.room_id, body.day.isoformat(), body.end_hour, body.start_hour)).fetchone()
        if clash:
            raise HTTPException(409, f"Booking overlaps {clash['id']}")
        db.execute("INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?)",
                   (booking_id, body.room_id, body.day.isoformat(), body.start_hour,
                    body.end_hour, body.purpose))
        response.status_code = 201
        return Booking(id=booking_id, **body.model_dump())


@app.get("/bookings/{booking_id}", response_model=Booking)
def get_booking(booking_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"Booking {booking_id} not found")
    return to_booking(row)


@app.get("/bookings", response_model=list[Booking])
def list_bookings(day: Optional[date] = None):
    with connect() as db:
        if day:
            rows = db.execute("SELECT * FROM bookings WHERE day=? ORDER BY start_hour", (day.isoformat(),)).fetchall()
        else:
            rows = db.execute("SELECT * FROM bookings ORDER BY day, start_hour").fetchall()
    return [to_booking(r) for r in rows]
