"""Run a success and recovery walkthrough against a lab with fault simulation enabled."""

import json
import time
from uuid import uuid4

import httpx


def show(label, response, expected):
    if response.status_code != expected:
        raise RuntimeError(f"{label} expected HTTP {expected}, got {response.status_code}: {response.text}")
    body = response.json()
    print(f"{label} — HTTP {response.status_code}\n{json.dumps(body, indent=2)}", flush=True)
    return body


def submit(orders, order_id):
    return show("Submit order", orders.post(
        "/orders",
        json={"orderId": order_id, "productId": "CHAIR-001", "quantity": 2},
        headers={"Idempotency-Key": order_id, "X-Correlation-ID": order_id},
    ), 202)


def wait_for(orders, order_id, expected):
    path = f"/orders/{order_id}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        response = orders.get(path)
        response.raise_for_status()
        state = response.json()["status"]
        if state in {"DELIVERED", "FAILED"}:
            body = show("Delivery status", response, 200)
            if state != expected:
                raise RuntimeError(f"Expected {expected}, got {state}")
            return body
        time.sleep(0.1)
    raise RuntimeError(f"Timed out waiting for {expected} for {order_id}")


def main():
    run_id = uuid4().hex[:8]
    healthy = f"demo-healthy-{run_id}"
    recovery = f"demo-recovery-{run_id}"
    with (
        httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as orders,
        httpx.Client(base_url="http://127.0.0.1:8001", trust_env=False) as fulfilment,
    ):
        submit(orders, healthy)
        wait_for(orders, healthy, "DELIVERED")
        show("Destination record", fulfilment.get(f"/fulfilment-orders/{healthy}"), 200)

        show("Simulate downstream outage", fulfilment.put("/lab/fault", json={"mode": "unavailable"}), 200)
        try:
            submit(orders, recovery)
            failed = wait_for(orders, recovery, "FAILED")
            if failed["attemptCount"] != 3 or not failed["failure"]["replayEligible"]:
                raise RuntimeError("Expected three attempts and a replayable failure")
            show("Destination during outage", fulfilment.get(f"/fulfilment-orders/{recovery}"), 404)
        finally:
            show("Restore downstream", fulfilment.put("/lab/fault", json={"mode": "off"}), 200)

        show("Replay order", orders.post(f"/orders/{recovery}/replay"), 202)
        wait_for(orders, recovery, "DELIVERED")
        show("Recovered destination record", fulfilment.get(f"/fulfilment-orders/{recovery}"), 200)


if __name__ == "__main__":
    main()
