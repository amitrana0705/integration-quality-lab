import asyncio

import httpx
import pytest

from lab.common import Order
from lab.orders import create_app, mapped, send


class InvalidGzipStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"not gzip"

    async def aclose(self):
        pass


def test_mapping():
    assert mapped(
        Order(orderId="ORD-1", productId="SKU-9", quantity=2)
    ).model_dump() == {
        "externalOrderId": "ORD-1",
        "sku": "SKU-9",
        "units": 2,
    }


@pytest.mark.parametrize(
    ("status", "body", "outcome"),
    [
        (502, {}, "retry"),
        (504, {}, "retry"),
        (500, {}, "DOWNSTREAM_REJECTED"),
        (201, {}, "DOWNSTREAM_PROTOCOL_ERROR"),
        (
            200,
            {"externalOrderId": "ORD-1", "sku": "SKU-9", "units": True},
            "DOWNSTREAM_PROTOCOL_ERROR",
        ),
    ],
)
def test_delivery_decision(status, body, outcome):
    async def verify():
        def respond(request):
            assert request.headers["X-Correlation-ID"] == "corr-1"
            return httpx.Response(status, json=body)

        async with httpx.AsyncClient(
            base_url="http://fulfilment", transport=httpx.MockTransport(respond)
        ) as client:
            payload = mapped(Order(orderId="ORD-1", productId="SKU-9", quantity=1))
            assert await send(client, payload, "corr-1") == outcome

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("first_response", "failure"),
    [
        ("invalid_gzip", "DOWNSTREAM_PROTOCOL_ERROR"),
        ("unexpected_error", "WORKER_ERROR"),
    ],
)
def test_worker_continues_after_delivery_error(tmp_path, first_response, failure):
    async def verify():
        requests = 0

        def respond(request):
            nonlocal requests
            requests += 1
            if requests == 1:
                if first_response == "unexpected_error":
                    raise RuntimeError("unexpected transport failure")
                return httpx.Response(
                    200,
                    headers={"Content-Encoding": "gzip"},
                    stream=InvalidGzipStream(),
                )
            return httpx.Response(
                201,
                content=request.content,
                headers={"Content-Type": "application/json"},
            )

        app = create_app(
            tmp_path / "orders.db",
            "http://fulfilment",
            transport=httpx.MockTransport(respond),
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://orders"
            ) as client:
                for order_id in ("ORD-1", "ORD-2"):
                    response = await client.post(
                        "/orders",
                        json={"orderId": order_id, "productId": "SKU-9", "quantity": 1},
                        headers={"Idempotency-Key": f"key-{order_id}"},
                    )
                    assert response.status_code == 202

                async def statuses():
                    for _ in range(200):
                        first = (await client.get("/orders/ORD-1")).json()
                        second = (await client.get("/orders/ORD-2")).json()
                        if first["status"] == "FAILED" and second["status"] == "DELIVERED":
                            return first, second
                        await asyncio.sleep(0.01)
                    pytest.fail("Worker did not finish both orders")

                first, second = await statuses()
                assert first["failure"]["code"] == failure
                assert second["status"] == "DELIVERED"
                assert requests == 2
                assert (await client.get("/health")).status_code == 200

                app.state.worker_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await app.state.worker_task
                assert (await client.get("/health")).status_code == 503

    asyncio.run(verify())
