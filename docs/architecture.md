# Architecture decisions

## Services and persistence

FastAPI serves the Order and Fulfilment APIs in separate processes. The Order API stores the canonical payload, caller idempotency key, original correlation ID, and delivery state in SQLite. Fulfilment owns a second SQLite database keyed by the external order ID. Both use unique constraints and immediate write transactions to make duplicate checks and inserts atomic. The replay eligibility check and cycle update also share one transaction.

## Scheduling and restart behaviour

A single worker polls the order database and marks each claimed order as processing. It commits the attempt number and a history row before calling Fulfilment. It commits the outcome together with any terminal status. Sending the same destination identity and payload on every attempt makes ambiguous responses safe to retry.

If the worker stops after recording an attempt and before saving its result, the history row stays marked `started`. On restart, the worker continues with the remaining attempt budget. If the third attempt had already started, the order becomes a replayable failure because delivery could not be confirmed. In that case the destination may already have the record. Restart behaviour is a design property and is covered separately from HTTP retry behaviour.

One worker processes one delivery at a time, including its backoff. Run one Order API process against each database. This design makes the queue and replay easy to inspect and does not provide coordination between replicas, queue throughput guarantees, or production availability. The synchronous SQLite calls are short under normal lab conditions. Contended or slow storage can delay service progress.

## Fault simulation

Compose enables the local `PUT /lab/fault` control on Fulfilment. The default `off` mode allows normal processing. Use `unavailable` for HTTP 503 before storage, `reject` for HTTP 422 before storage, or `timeout_after_commit` to delay the response beyond the Order API's read timeout after committing the destination record. An optional positive `count` limits the fault to that many valid submissions. The control affects the whole test instance and resets on service restart.

## Traceability

Order logs record acceptance, attempt start and finish, and replay using the original correlation ID and the delivery cycle. Requests also return a request-specific correlation header. Use the Order API to inspect current status and the SQLite `attempts` table to inspect previous cycles. SQLite files and operational logs contain synthetic lab data.
