# Integration Quality Lab

A runnable retail order-to-fulfilment integration that demonstrates API contract conformance, idempotency, bounded retries, replay, and delivery traceability using synthetic data.

An order goes from `PENDING` to `PROCESSING`, then to `DELIVERED` once the destination confirms the mapped data. For example, `{"orderId":"ORD-1","productId":"CHAIR-001","quantity":2}` maps to `{"externalOrderId":"ORD-1","sku":"CHAIR-001","units":2}`. A delivery that fails after three attempts can be replayed after the downstream service recovers.

## Run the lab

With Docker Compose and Python 3.12, run these commands from the repository root.

```bash
docker compose up --build -d
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m scripts.demo
```

Wait for both services to finish starting before running the demo. The demo prints real HTTP responses for a successful delivery and for an outage followed by replay. To follow the matching events, run `docker compose logs orders` and search for the response's `correlationId`.

The Order API listens on `127.0.0.1:8000` and the Fulfilment API on `127.0.0.1:8001`. Run `docker compose down` when finished. To start over with empty databases, running `docker compose down -v` also deletes the lab volumes and their data.

### Run without Docker

After creating the virtual environment and installing dependencies as above, start each API in its own terminal with the environment activated.

```bash
LAB_FAULTS=1 python -m uvicorn lab.fulfilment:configured_app --factory --port 8001
```

```bash
python -m uvicorn lab.orders:configured_app --factory --port 8000
```

The same demo works against these processes. Local state is stored in `data/`.

## Verify the lab

```bash
openapi-spec-validator contracts/order-api.yaml contracts/fulfilment-api.yaml
python scripts/validate_examples.py
python -m pytest --junitxml=reports/results.xml
```

On Linux and macOS, the test suite starts its own service processes with isolated databases. To check a fresh Compose environment, run the E2E suite against the running containers.

```bash
ORDER_TEST_URL=http://127.0.0.1:8000 FULFILMENT_TEST_URL=http://127.0.0.1:8001 \
  python -m pytest tests/test_e2e.py --junitxml=reports/compose.xml
```

| Evidence | What it covers |
|---|---|
| OpenAPI checks and example validation | Contract structure and embedded payload conformance |
| Unit tests | Mapping and representative downstream response classifications |
| Live HTTP tests | Strict validation, concurrent duplicate submissions and replay, destination records, attempt history, transient and permanent failures, and lost confirmations |
| [GitHub Actions](https://github.com/amitrana0705/integration-quality-lab/actions/workflows/quality.yml) | Local-process and Compose verification, JUnit XML reports, service logs, and the demo transcript |

## Design and contracts

- [Pull request review and approval automation](docs/pr-automation.md)
- [Architecture decisions and limitations](docs/architecture.md)
- [Business scenario and system boundaries](docs/business-scenario.md)
- [Acceptance criteria and integration risks](docs/acceptance-criteria.md)
- [API contracts and mapping rules](docs/api-contracts.md)
- [Order API OpenAPI specification](contracts/order-api.yaml)
- [Fulfilment API OpenAPI specification](contracts/fulfilment-api.yaml)

This is a single-instance lab. Run one process per service and restrict fault simulation to local testing.

## Author

Amit Rana
