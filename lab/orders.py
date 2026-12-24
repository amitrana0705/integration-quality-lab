import asyncio
import json
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse


from lab.common import (
    TRACKING_ID, APIError, FulfilmentOrder, Order, api, database, identifier, read_payload,
)

logger = logging.getLogger("uvicorn.error")
BACKOFF = (0, 1, 2)
FAILURES = {
    "RETRY_EXHAUSTED": "Delivery could not be confirmed within three attempts.",
    "DOWNSTREAM_REJECTED": "Fulfilment rejected the delivery.",
    "DOWNSTREAM_PROTOCOL_ERROR": "Fulfilment returned a response that did not match the order.",
    "WORKER_ERROR": "The order worker could not process the delivery.",
}


def mapped(order):
    return FulfilmentOrder(
        externalOrderId=order.orderId, sku=order.productId, units=order.quantity
    )


def representation(row):
    failure = row["failure"]
    return {
        "orderId": row["id"],
        "status": row["status"],
        "correlationId": row["correlation"],
        "deliveryCycle": row["cycle"],
        "attemptCount": row["attempts"],
        "failure": None if failure is None else {
            "code": failure,
            "message": FAILURES[failure],
            "replayEligible": failure == "RETRY_EXHAUSTED",
        },
    }


def lookup(db, order_id):
    row = db.execute("SELECT * FROM orders WHERE id = ?", (identifier(order_id),)).fetchone()
    if row is None:
        raise APIError(404, "ORDER_NOT_FOUND", "Order not found.")
    return row


def event(name, row, **fields):
    logger.info(json.dumps({
        "event": name,
        "orderId": row["id"],
        "correlationId": row["correlation"],
        "deliveryCycle": row["cycle"],
        **fields,
    }))


async def send(client, payload, correlation):
    try:
        response = await client.post(
            "/fulfilment-orders", json=payload.model_dump(),
            headers={"X-Correlation-ID": correlation},
        )
    except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError):
        return "retry"
    except httpx.HTTPError:
        return "DOWNSTREAM_PROTOCOL_ERROR"
    if response.status_code in {502, 503, 504}:
        return "retry"
    if response.status_code not in {200, 201}:
        return "DOWNSTREAM_REJECTED"
    try:
        received = FulfilmentOrder.model_validate(response.json())
    except ValueError:
        return "DOWNSTREAM_PROTOCOL_ERROR"
    return "delivered" if received == payload else "DOWNSTREAM_PROTOCOL_ERROR"


async def process(path, client, row, wait):
    payload = mapped(Order.model_validate_json(row["payload"]))
    for attempt in range(row["attempts"] + 1, len(BACKOFF) + 1):
        await wait(BACKOFF[attempt - 1])
        with database(path, write=True) as db:
            db.execute("UPDATE orders SET attempts = ? WHERE id = ?", (attempt, row["id"]))
            db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?)",
                (row["id"], row["cycle"], attempt, "started"),
            )
        event("attempt_started", row, attempt=attempt)
        result = await send(client, payload, row["correlation"])
        if result == "retry" and attempt == len(BACKOFF):
            result = "RETRY_EXHAUSTED"
        with database(path, write=True) as db:
            db.execute(
                "UPDATE attempts SET outcome = ? WHERE order_id = ? AND cycle = ? AND attempt = ?",
                (result, row["id"], row["cycle"], attempt),
            )
            if result != "retry":
                status = "DELIVERED" if result == "delivered" else "FAILED"
                failure = None if result == "delivered" else result
                db.execute(
                    "UPDATE orders SET status = ?, failure = ? WHERE id = ?",
                    (status, failure, row["id"]),
                )
        event("attempt_finished", row, attempt=attempt, outcome=result)
        if result != "retry":
            return


def claim(path):
    with database(path, write=True) as db:
        row = db.execute("""
            SELECT * FROM orders WHERE status IN ('PENDING', 'PROCESSING')
            ORDER BY status = 'PROCESSING' DESC, rowid LIMIT 1
        """).fetchone()
        if row is None:
            return None
        if row["attempts"] == len(BACKOFF):
            db.execute("""
                UPDATE orders SET status = 'FAILED', failure = 'RETRY_EXHAUSTED' WHERE id = ?
            """, (row["id"],))
            event("delivery_unconfirmed", row, outcome="RETRY_EXHAUSTED")
            return None
        db.execute("UPDATE orders SET status = 'PROCESSING' WHERE id = ?", (row["id"],))
        return row


def fail_worker_order(path, row):
    with database(path, write=True) as db:
        updated = db.execute(
            "UPDATE orders SET status = 'FAILED', failure = 'WORKER_ERROR' "
            "WHERE id = ? AND status = 'PROCESSING'",
            (row["id"],),
        ).rowcount
        if updated:
            db.execute(
                "UPDATE attempts SET outcome = 'WORKER_ERROR' "
                "WHERE order_id = ? AND cycle = ? AND outcome = 'started'",
                (row["id"], row["cycle"]),
            )
    if updated:
        event("worker_failed", row, outcome="WORKER_ERROR")


async def worker(path, client, wait):
    while True:
        row = None
        try:
            row = claim(path)
            if row is not None:
                await process(path, client, row, wait)
                continue
        except sqlite3.Error:
            logger.exception("Order worker could not access its database")
        except Exception:
            logger.exception("Order worker encountered an unexpected error")
            if row is not None:
                try:
                    fail_worker_order(path, row)
                except sqlite3.Error:
                    logger.exception("Order worker could not mark the order as failed")
        await asyncio.sleep(0.1)


def create_app(path: Path, fulfilment_url, *, transport=None, wait=asyncio.sleep):
    @asynccontextmanager
    async def lifespan(app):
        path.parent.mkdir(parents=True, exist_ok=True)
        with database(path, write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY, key TEXT UNIQUE NOT NULL, payload TEXT NOT NULL,
                    correlation TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
                    cycle INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0,
                    failure TEXT
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS attempts (
                    order_id TEXT, cycle INTEGER, attempt INTEGER, outcome TEXT NOT NULL,
                    PRIMARY KEY (order_id, cycle, attempt)
                )
            """)
        async with httpx.AsyncClient(
            base_url=fulfilment_url, timeout=2, transport=transport, trust_env=False
        ) as client:
            task = asyncio.create_task(worker(path, client, wait))
            app.state.worker_task = task
            try:
                yield
            finally:
                task.cancel()
                try:
                    with suppress(asyncio.CancelledError):
                        await task
                finally:
                    app.state.worker_task = None

    app = api(lifespan)
    app.state.worker_task = None

    @app.get("/health")
    async def health():
        task = app.state.worker_task
        if task is None or task.done():
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok"}

    @app.post("/orders")
    async def accept(request: Request):
        order = await read_payload(request, Order)
        key = identifier(request.headers.get("Idempotency-Key", ""), TRACKING_ID)
        correlation = request.state.correlation
        with database(path, write=True) as db:
            existing = db.execute("SELECT * FROM orders WHERE key = ?", (key,)).fetchone()
            if existing is not None:
                if Order.model_validate_json(existing["payload"]) != order:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The key already has a different payload.")
                return representation(existing)
            if db.execute("SELECT 1 FROM orders WHERE id = ?", (order.orderId,)).fetchone():
                raise APIError(409, "ORDER_ID_CONFLICT", "The order already has a different key.")
            db.execute(
                "INSERT INTO orders (id, key, payload, correlation) VALUES (?, ?, ?, ?)",
                (order.orderId, key, order.model_dump_json(), correlation),
            )
            row = lookup(db, order.orderId)
        event("order_accepted", row)
        return JSONResponse(
            representation(row), status_code=202, headers={"Location": f"/orders/{order.orderId}"}
        )

    @app.get("/orders/{orderId}")
    def get_order(orderId: str):
        with database(path) as db:
            return representation(lookup(db, orderId))

    @app.post("/orders/{orderId}/replay")
    def replay(orderId: str):
        with database(path, write=True) as db:
            row = lookup(db, orderId)
            if row["status"] != "FAILED" or row["failure"] != "RETRY_EXHAUSTED":
                raise APIError(409, "REPLAY_NOT_ALLOWED", "Order is not eligible for replay.")
            db.execute("""
                UPDATE orders SET status = 'PENDING', cycle = cycle + 1, attempts = 0, failure = NULL
                WHERE id = ?
            """, (orderId,))
            row = lookup(db, orderId)
        event("replay_scheduled", row)
        return JSONResponse(
            representation(row), status_code=202, headers={"Location": f"/orders/{orderId}"}
        )

    return app


def configured_app():
    return create_app(
        Path(os.getenv("ORDERS_DB", "data/orders.sqlite3")),
        os.getenv("FULFILMENT_URL", "http://127.0.0.1:8001"),
    )
