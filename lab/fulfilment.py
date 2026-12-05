import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse

from lab.common import APIError, FulfilmentOrder, Payload, api, database, identifier, invalid, read_payload


class Fault(Payload):
    mode: Literal["off", "unavailable", "reject", "timeout_after_commit"]
    count: int | None = None


def create_app(path: Path, *, enable_faults=False):
    @asynccontextmanager
    async def lifespan(app):
        path.parent.mkdir(parents=True, exist_ok=True)
        with database(path, write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS fulfilment (
                    externalOrderId TEXT PRIMARY KEY, sku TEXT NOT NULL, units INTEGER NOT NULL
                )
            """)
        app.state.fault = Fault(mode="off")
        yield

    app = api(lifespan)

    if enable_faults:
        @app.put("/lab/fault")
        async def set_fault(request: Request):
            fault = await read_payload(request, Fault)
            if fault.count is not None and fault.count < 1:
                raise invalid()
            app.state.fault = fault
            return fault

    @app.post("/fulfilment-orders")
    async def accept(request: Request):
        payload = (await read_payload(request, FulfilmentOrder)).model_dump()
        fault = app.state.fault
        if fault.count is not None:
            app.state.fault = (
                Fault(mode="off") if fault.count == 1
                else Fault(mode=fault.mode, count=fault.count - 1)
            )
        if fault.mode == "unavailable":
            raise APIError(503, "SERVICE_UNAVAILABLE", "Simulated unavailability.")
        if fault.mode == "reject":
            raise APIError(422, "VALIDATION_ERROR", "Simulated permanent rejection.")
        with database(path, write=True) as db:
            existing = db.execute(
                "SELECT * FROM fulfilment WHERE externalOrderId = ?", (payload["externalOrderId"],)
            ).fetchone()
            if existing is None:
                db.execute(
                    "INSERT INTO fulfilment VALUES (:externalOrderId, :sku, :units)", payload
                )
            elif dict(existing) != payload:
                raise APIError(409, "FULFILMENT_ORDER_CONFLICT", "Order already has a different payload.")
        if fault.mode == "timeout_after_commit":
            await asyncio.sleep(3)
        return JSONResponse(payload, status_code=201 if existing is None else 200)

    @app.get("/fulfilment-orders/{externalOrderId}")
    def get_order(externalOrderId: str):
        with database(path) as db:
            row = db.execute(
                "SELECT * FROM fulfilment WHERE externalOrderId = ?", (identifier(externalOrderId),)
            ).fetchone()
        if row is None:
            raise APIError(404, "FULFILMENT_ORDER_NOT_FOUND", "Fulfilment order not found.")
        return dict(row)

    return app


def configured_app():
    return create_app(
        Path(os.getenv("FULFILMENT_DB", "data/fulfilment.sqlite3")),
        enable_faults=os.getenv("LAB_FAULTS") == "1",
    )
