import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml
from openapi_schema_validator import OAS30Validator

from scripts.validate_examples import expand_schema

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = {
    name: yaml.safe_load((ROOT / "contracts" / f"{name}-api.yaml").read_text())
    for name in ("order", "fulfilment")
}


def checked(response, api, path, method, status):
    assert response.status_code == status, response.text
    document = CONTRACTS[api]
    declaration = document["paths"][path][method]["responses"][str(status)]
    declaration = expand_schema(declaration, document)
    for header, shape in declaration.get("headers", {}).items():
        OAS30Validator(shape["schema"]).validate(response.headers[header])
    body = response.json()
    OAS30Validator(declaration["content"]["application/json"]["schema"]).validate(body)
    return body


def stop(process):
    process.terminate()
    try:
        process.wait(timeout=6)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def launch(stack, module, log, **settings):
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                f"lab.{module}:configured_app",
                "--factory",
                "--fd",
                str(bound.fileno()),
            ],
            cwd=ROOT,
            pass_fds=(bound.fileno(),),
            stdout=log,
            stderr=log,
            env={**os.environ, **settings},
        )
        stack.callback(stop, process)
    return f"http://127.0.0.1:{port}"


def eventually(action, predicate, timeout=16):
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = action()
            if predicate(result):
                return result
        except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError):
            pass
        if time.monotonic() >= deadline:
            pytest.fail("Timed out waiting for the expected API state")
        time.sleep(0.05)


@pytest.fixture(scope="module")
def services(tmp_path_factory):
    directory = tmp_path_factory.mktemp("services")
    with ExitStack() as stack:
        order_url = os.getenv("ORDER_TEST_URL")
        fulfilment_url = os.getenv("FULFILMENT_TEST_URL")
        if bool(order_url) != bool(fulfilment_url):
            pytest.fail("Set both service URLs or neither")
        if not order_url:
            log = stack.enter_context((directory / "services.log").open("w+"))
            fulfilment_url = launch(
                stack,
                "fulfilment",
                log,
                FULFILMENT_DB=str(directory / "fulfilment.db"),
                LAB_FAULTS="1",
            )
            order_url = launch(
                stack,
                "orders",
                log,
                ORDERS_DB=str(directory / "orders.db"),
                FULFILMENT_URL=fulfilment_url,
            )
        order = stack.enter_context(httpx.Client(base_url=order_url, trust_env=False))
        fulfilment = stack.enter_context(
            httpx.Client(base_url=fulfilment_url, trust_env=False)
        )
        eventually(
            lambda: order.get("/orders/readiness"),
            lambda response: response.status_code == 404,
        )
        eventually(
            lambda: fulfilment.get("/fulfilment-orders/readiness"),
            lambda response: response.status_code == 404,
        )
        yield order, fulfilment, directory


@pytest.fixture
def scenario(services):
    order, fulfilment, _ = services
    uid = uuid4().hex
    yield (
        order,
        fulfilment,
        {"orderId": uid, "productId": "CHAIR-001", "quantity": 2},
        {
            "Idempotency-Key": f"key-{uid}",
            "X-Correlation-ID": f"corr-{uid}",
        },
    )
    fault(fulfilment, "off")


def fault(fulfilment, mode, count=None):
    assert (
        fulfilment.put("/lab/fault", json={"mode": mode, "count": count}).status_code
        == 200
    )


def submit(order, payload, headers, code):
    return checked(
        order.post("/orders", json=payload, headers=headers),
        "order",
        "/orders",
        "post",
        code,
    )


def status(order, uid, expected):
    return eventually(
        lambda: checked(
            order.get(f"/orders/{uid}"), "order", "/orders/{orderId}", "get", 200
        ),
        lambda body: body["status"] == expected,
    )


def destination(fulfilment, payload, code):
    uid = payload["orderId"]
    body = checked(
        fulfilment.get(f"/fulfilment-orders/{uid}"),
        "fulfilment",
        "/fulfilment-orders/{externalOrderId}",
        "get",
        code,
    )
    if code == 200:
        assert body == {
            "externalOrderId": uid,
            "sku": payload["productId"],
            "units": payload["quantity"],
        }
    return body


def replay(order, uid):
    return order.post(f"/orders/{uid}/replay")


def test_happy_path_and_duplicate(scenario, services):
    """AC-001, AC-003, AC-004, AC-010, AC-011 and AC-012."""
    order, fulfilment, payload, headers = scenario
    uid = payload["orderId"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(
            pool.map(
                lambda _: order.post("/orders", json=payload, headers=headers), range(6)
            )
        )
    assert sorted(response.status_code for response in responses) == [200] * 5 + [202]
    accepted = next(response for response in responses if response.status_code == 202)
    assert accepted.headers["Location"] == f"/orders/{uid}"
    assert checked(accepted, "order", "/orders", "post", 202)["status"] == "PENDING"
    duplicate = order.post(
        "/orders", json=payload, headers={**headers, "X-Correlation-ID": "new"}
    )
    assert duplicate.headers["X-Correlation-ID"] == "new"
    assert (
        checked(duplicate, "order", "/orders", "post", 200)["correlationId"]
        == headers["X-Correlation-ID"]
    )
    assert (
        submit(order, {**payload, "quantity": 3}, headers, 409)["code"]
        == "IDEMPOTENCY_CONFLICT"
    )
    assert (
        submit(order, payload, {**headers, "Idempotency-Key": "other"}, 409)["code"]
        == "ORDER_ID_CONFLICT"
    )
    assert status(order, uid, "DELIVERED")["attemptCount"] == 1
    destination(fulfilment, payload, 200)
    assert replay(order, uid).status_code == 409
    _, _, directory = services
    if not os.getenv("ORDER_TEST_URL"):
        with sqlite3.connect(directory / "fulfilment.db") as db:
            assert db.execute(
                "SELECT COUNT(*) FROM fulfilment WHERE externalOrderId = ?", (uid,)
            ).fetchone() == (1,)
        logs = (directory / "services.log").read_text()
        assert '"event": "attempt_finished"' in logs
        assert headers["X-Correlation-ID"] in logs


@pytest.mark.parametrize("quantity", [0, -1, 0.5, "2", None, True, 2.0, 10001])
def test_invalid_quantity(scenario, quantity):
    """AC-002."""
    order, fulfilment, payload, headers = scenario
    assert (
        submit(order, {**payload, "quantity": quantity}, headers, 422)["code"]
        == "VALIDATION_ERROR"
    )
    assert order.get(f"/orders/{payload['orderId']}").status_code == 404
    destination(fulfilment, payload, 404)
    submit(order, payload, headers, 202)
    status(order, payload["orderId"], "DELIVERED")


def test_request_errors(scenario):
    order, _, payload, headers = scenario
    assert (
        submit(order, {**payload, "productId": ""}, headers, 422)["code"]
        == "VALIDATION_ERROR"
    )
    assert (
        submit(order, {"orderId": payload["orderId"]}, headers, 422)["code"]
        == "VALIDATION_ERROR"
    )
    assert (
        submit(order, {**payload, "extra": 1}, headers, 422)["code"]
        == "VALIDATION_ERROR"
    )
    assert submit(order, payload, {}, 422)["code"] == "VALIDATION_ERROR"
    malformed = order.post(
        "/orders", content="{", headers={**headers, "Content-Type": "application/json"}
    )
    assert checked(malformed, "order", "/orders", "post", 400)["code"] == "INVALID_JSON"
    wrong_type = order.post("/orders", content=json.dumps(payload), headers=headers)
    assert (
        checked(wrong_type, "order", "/orders", "post", 415)["code"]
        == "UNSUPPORTED_MEDIA_TYPE"
    )
    invalid_corr = order.post(
        "/orders", json=payload, headers={**headers, "X-Correlation-ID": "?"}
    )
    body = checked(invalid_corr, "order", "/orders", "post", 422)
    assert body["correlationId"] == invalid_corr.headers["X-Correlation-ID"]


@pytest.mark.parametrize("mode", ["unavailable", "timeout_after_commit"])
def test_transient(scenario, mode):
    """AC-005, AC-008."""
    order, fulfilment, payload, headers = scenario
    fault(fulfilment, mode, count=1)
    submit(order, payload, headers, 202)
    assert status(order, payload["orderId"], "DELIVERED")["attemptCount"] == 2
    destination(fulfilment, payload, 200)


def test_permanent_rejection(scenario):
    """AC-006."""
    order, fulfilment, payload, headers = scenario
    uid = payload["orderId"]
    fault(fulfilment, "reject")
    submit(order, payload, headers, 202)
    result = status(order, uid, "FAILED")
    assert result["attemptCount"] == 1
    assert result["failure"]["code"] == "DOWNSTREAM_REJECTED"
    assert replay(order, uid).status_code == 409
    destination(fulfilment, payload, 404)


@pytest.mark.parametrize("mode", ["unavailable", "timeout_after_commit"])
def test_exhaustion_and_replay(scenario, services, mode):
    """AC-007, AC-008, AC-009, AC-010 and AC-012."""
    order, fulfilment, payload, headers = scenario
    uid = payload["orderId"]
    fault(fulfilment, mode)
    submit(order, payload, headers, 202)
    failed = status(order, uid, "FAILED")
    assert failed["attemptCount"] == 3
    assert failed["failure"]["code"] == "RETRY_EXHAUSTED"
    assert failed["failure"]["replayEligible"]
    destination(fulfilment, payload, 404 if mode == "unavailable" else 200)
    fault(fulfilment, "off")
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: replay(order, uid), range(2)))
    assert sorted(response.status_code for response in responses) == [202, 409]
    accepted = next(response for response in responses if response.status_code == 202)
    reset = checked(accepted, "order", "/orders/{orderId}/replay", "post", 202)
    assert (reset["deliveryCycle"], reset["attemptCount"]) == (2, 0)
    delivered = status(order, uid, "DELIVERED")
    assert delivered["attemptCount"] == 1
    assert delivered["correlationId"] == headers["X-Correlation-ID"]
    destination(fulfilment, payload, 200)
    _, _, directory = services
    if not os.getenv("ORDER_TEST_URL"):
        with sqlite3.connect(directory / "orders.db") as db:
            history = db.execute(
                "SELECT cycle, attempt FROM attempts WHERE order_id = ? ORDER BY cycle, attempt",
                (uid,),
            ).fetchall()
        assert history == [(1, 1), (1, 2), (1, 3), (2, 1)]
