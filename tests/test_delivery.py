import asyncio

import httpx
import pytest

from lab.common import Order
from lab.orders import mapped, send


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
