"""RabbitMQ topology and helpers shared by the publisher and the consumers."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Callable

import pika

AMQP_URL = os.getenv("AMQP_URL", "amqp://guest:guest@127.0.0.1:5672/%2F")
EXCHANGE = "exams.events"            # topic exchange
ROUTING_KEY = "exam.scheduled"
QUEUES = ("notifications", "timetable")  # one durable queue per consumer service
MAX_ATTEMPTS = 3
RETRY_DELAYS_MS = (1000, 2000)       # wait before attempt 2 and attempt 3
PERSISTENT = 2


class MalformedMessage(Exception):
    """Retrying cannot fix this message: send it to the DLQ at once."""


class TemporaryFailure(Exception):
    """Worth retrying."""


def log(service: str, event: str, **fields) -> None:
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
              "service": service, "event": event, **fields}
    print(json.dumps(record, separators=(",", ":"), default=str), flush=True)


def connect() -> pika.BlockingConnection:
    params = pika.URLParameters(AMQP_URL)
    # Short timeouts: a stopped or stuck broker must not hang the caller.
    params.connection_attempts = 1
    params.socket_timeout = 2
    params.stack_timeout = 3
    params.blocked_connection_timeout = 3
    return pika.BlockingConnection(params)


def declare_topology(channel) -> None:
    """Idempotent. The publisher declares the queues too, so an event published
    before any consumer has ever started is still stored."""
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    for queue in QUEUES:
        channel.queue_declare(queue, durable=True)
        channel.queue_bind(queue, EXCHANGE, ROUTING_KEY)
        channel.queue_declare(f"{queue}.dlq", durable=True)
        for attempt, delay in enumerate(RETRY_DELAYS_MS, start=1):
            # A message waits here, expires, and returns to its own queue only.
            channel.queue_declare(f"{queue}.retry.{attempt}", durable=True, arguments={
                "x-message-ttl": delay,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": queue,
            })


def publish(channel, exchange: str, routing_key: str, body: bytes,
            message_id: str | None, headers: dict | None = None) -> None:
    """Persistent publish. The channel must have confirm_delivery() enabled, so
    this raises if the broker does not accept (or cannot route) the message."""
    channel.basic_publish(
        exchange, routing_key, body,
        pika.BasicProperties(delivery_mode=PERSISTENT, content_type="application/json",
                             message_id=message_id, headers=headers or {}),
        mandatory=True)


def publish_event(event: dict) -> None:
    connection = connect()
    try:
        channel = connection.channel()
        channel.confirm_delivery()
        declare_topology(channel)
        publish(channel, EXCHANGE, ROUTING_KEY, json.dumps(event).encode(), event["message_id"])
    finally:
        connection.close()


FIELDS = {"message_id": str, "exam_id": str, "course_code": str, "day": str,
          "start_hour": int, "end_hour": int, "students": int, "room_id": str}


def parse_event(body: bytes) -> dict:
    try:
        event = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MalformedMessage(f"not valid JSON: {exc}") from exc
    if not isinstance(event, dict):
        raise MalformedMessage("event is not a JSON object")
    bad = [name for name, kind in FIELDS.items()
           if not isinstance(event.get(name), kind) or event.get(name) == ""]
    if bad:
        raise MalformedMessage("missing or invalid fields: " + ", ".join(bad))
    return event


def consume(queue: str, worker: str, handle: Callable[[dict], str]) -> None:
    """Consume for ever. While RabbitMQ is unreachable, wait 1, 2, 4 ... 30 s."""
    delay = 1
    while True:
        try:
            connection = connect()
            delay = 1
            _consume_on(connection, queue, worker, handle)
        except KeyboardInterrupt:
            log(queue, "consumer_stopped", worker=worker)
            return
        except (pika.exceptions.AMQPError, OSError) as exc:
            log(queue, "broker_unavailable", worker=worker, error=type(exc).__name__,
                retry_in_s=delay)
            time.sleep(delay)
            delay = min(delay * 2, 30)


def _consume_on(connection, queue: str, worker: str, handle: Callable[[dict], str]) -> None:
    """Run a reliable consumer. handle(event) does the work and returns a short
    outcome ("done" or "duplicate"). The original delivery is acked only after
    the work, or after the broker confirmed the retry/DLQ copy."""
    channel = connection.channel()
    channel.confirm_delivery()
    declare_topology(channel)
    channel.basic_qos(prefetch_count=1)  # fair sharing between worker copies

    def on_message(ch, method, properties, body):
        headers = dict(properties.headers or {})
        attempt = int(headers.get("x-attempt", 1))
        info = {"worker": worker, "message_id": properties.message_id, "attempt": attempt}
        try:
            event = parse_event(body)
            info.update(message_id=event["message_id"], exam_id=event["exam_id"])
            outcome = handle(event)
            log(queue, outcome, redelivered=method.redelivered, **info)
        except MalformedMessage as exc:
            headers["x-error"] = str(exc)
            publish(ch, "", f"{queue}.dlq", body, properties.message_id, headers)
            log(queue, "dead_lettered", reason="malformed", error=str(exc), **info)
        except Exception as exc:  # anything else is treated as temporary
            headers["x-error"] = f"{type(exc).__name__}: {exc}"
            if attempt >= MAX_ATTEMPTS:
                publish(ch, "", f"{queue}.dlq", body, properties.message_id, headers)
                log(queue, "dead_lettered", reason="max_attempts", error=str(exc), **info)
            else:
                headers["x-attempt"] = attempt + 1
                publish(ch, "", f"{queue}.retry.{attempt}", body, properties.message_id, headers)
                log(queue, "retry_scheduled", error=str(exc),
                    delay_ms=RETRY_DELAYS_MS[attempt - 1], **info)
        ch.basic_ack(method.delivery_tag)

    channel.basic_consume(queue, on_message)
    log(queue, "consumer_started", worker=worker)
    channel.start_consuming()
