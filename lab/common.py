import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

IDENTIFIER = r"[A-Za-z0-9_-]{1,64}"
TRACKING_ID = r"[A-Za-z0-9_-]{1,128}"
Identifier = Annotated[str, Field(pattern=f"^{IDENTIFIER}$")]
Quantity = Annotated[int, Field(ge=1, le=10000)]


class Payload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Order(Payload):
    orderId: Identifier
    productId: Identifier
    quantity: Quantity


class FulfilmentOrder(Payload):
    externalOrderId: Identifier
    sku: Identifier
    units: Quantity


class APIError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def invalid():
    return APIError(422, "VALIDATION_ERROR", "Request validation failed.")


def identifier(value, pattern=IDENTIFIER):
    if not re.fullmatch(pattern, value):
        raise invalid()
    return value


async def read_payload(request, model):
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise APIError(415, "UNSUPPORTED_MEDIA_TYPE", "Expected application/json.")
    try:
        body = await request.json()
    except ValueError as exc:
        raise APIError(400, "INVALID_JSON", "Request body is not valid JSON.") from exc
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise invalid() from exc


def api(lifespan):
    app = FastAPI(lifespan=lifespan, openapi_url=None)

    @app.middleware("http")
    async def correlate(request: Request, call_next):
        supplied = request.headers.get("X-Correlation-ID")
        correlation = str(uuid4()) if supplied is None else supplied
        if not re.fullmatch(TRACKING_ID, correlation):
            correlation = str(uuid4())
            response = error_response(invalid(), correlation)
        else:
            request.state.correlation = correlation
            response = await call_next(request)
        response.headers["X-Correlation-ID"] = correlation
        return response

    @app.exception_handler(APIError)
    async def handle_api_error(request, exc):
        return error_response(exc, request.state.correlation)

    @app.exception_handler(sqlite3.Error)
    async def handle_storage_error(request, exc):
        error = APIError(503, "SERVICE_UNAVAILABLE", "Storage is unavailable.")
        return error_response(error, request.state.correlation)

    return app


def error_response(error, correlation):
    return JSONResponse(
        {"code": error.code, "message": str(error), "correlationId": correlation},
        status_code=error.status,
    )


@contextmanager
def database(path: Path, *, write=False):
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
    finally:
        connection.close()
