# Local model delivery lab (M1)

This is a new local delivery milestone. The previously frozen offline evidence,
v1/v2 identities and sealed H2 research remain historical records, unchanged.
The lab uses two tiny deterministic synthetic ONNX fixtures and **real CPU ONNX
Runtime inference**. It demonstrates delivery mechanisms, not improved model
quality, a production deployment, OCI provenance or Release-CI authority.

## Run on the Windows workstation

From this repository, with Docker Desktop's Linux engine running:

```powershell
$env:PYTHONPATH = (Resolve-Path ./src).Path
uv sync --project environments/reviewer --locked --group ml --python 3.12
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py start
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py status
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py stop
```

`start` creates a new schema by default. To recover an existing schema, pass its
recorded name using `start --schema mdcp_...` after stopping the prior instance.
It refuses active process and port collisions. Source/policy drift refuses
recovery; use a new schema intentionally for new source instead of deleting or
rewriting previous evidence. Source identity changes when delivery modules change.

Run the opt-in evidence-producing end-to-end cases **with no active lab**:

```powershell
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py demo
uv run --no-sync --project environments/reviewer python scripts/delivery-lab.py stop
```

The demo starts isolated schemas and real local HTTP processes, and includes
intentional faults. PostgreSQL and its volume remain between cases. A failed
startup or failed graceful stop is retained for diagnosis; the launcher does not
guess which unrelated processes to terminate. `stop` drains owned HTTP services
and stops the owned PostgreSQL container. It preserves volumes, images,
credentials, schema data and run directories.

The end-to-end demo explicitly uses 30-second observation windows and at most
four concurrent requests for the 75-request canary burst. It still requires at
least 10 successful candidate outcomes, zero failures and no incomplete evidence,
and waits the entire 30 seconds before proceeding. This accommodates measured
local transaction/lock latency; it does not qualify the 10-second default under
the same load. Routing lease of 2 seconds and control/request deadline of 1 second stay
unchanged. Actual policy values/digest are preserved in each run's state.

Runtime data is under ignored `runtime/delivery/`: `active.json` identifies
process birth times, `runs/<unique-id>/` keeps logs and client events, and demo
cases export durable admissions/audit/state as `durable-evidence.json` with a
separate summary. Credentials are local files, never Git artifacts. Treat that
directory as private and do not upload it wholesale.

Default ports: PostgreSQL `127.0.0.1:55437`, control `55440`, stable predictor
`55441`, candidate predictor `55442`, public router `55443`. `start --base-port`
can move the four HTTP services. PostgreSQL has a fixed dedicated container and
volume `mdcp-delivery-m1-db`, with owner label `mdcp.owner=local-delivery-m1`.
The application role is non-superuser; it owns only its lab schemas.

## Flow and boundaries

```mermaid
flowchart LR
    Operator -->|revision + idempotency key| Control
    Control -->|state + route + audit transaction| PostgreSQL
    Client --> Router
    Router -->|durable admission and terminal outcome| Control
    Router --> Stable[Stable CPU ONNX]
    Router --> Candidate[Candidate CPU ONNX]
```

`submit` accepts only a manifest bound to the local allowlisted candidate's
artifact bytes, request schema and delivery source identity. `shadow` sends
bounded copies of the same requests to candidate while returning stable's result.
A passing shadow window permits `canary`: SHA256(request_id) modulo 100 selects
buckets 0–9 for candidate. A passing canary window permits the explicit `promote`
command; the controller never promotes automatically. The previous stable remains
available as the rollback target for a newly promoted release.

Default observation policy: at least 10 successful candidate outcomes, the full
10-second elapsed window, zero true candidate failures, and no incomplete,
dropped or unknown candidate evidence. A true HTTP error, timeout, malformed
backend response or transport failure triggers rollback. Insufficient/pending
evidence pauses. Expiry after durable admission but before sending is recorded
as `lease_expired`, not a fabricated transport error. No-traffic is UNKNOWN.

Admission is durable before forwarding, outcomes bind to that event, and
duplicate commands/outcomes cannot overwrite different payloads. Concurrent
operator commands require the current revision; a single PostgreSQL row lock
serializes transitions with their audit record. Stable client traffic and shadow
candidate traffic have distinct admissions and outcomes.

The artifact allowlist is content based as well as role/path based: only the
original SHA256 for each of the two immutable fixtures is accepted. Rehashing
garbage or swapping the two files does not create an admissible release.

Routing leases last at most 2 seconds from the **start** of route retrieval.
Expired/unavailable control fails closed. A cached stale revision may yield 503
during a transition; it cannot authorize new candidate traffic after rollback.
Already-admitted requests are recorded separately and may complete after a
transition. There is no claim of instantaneous global cancellation.

A pending request at the observation cutoff conservatively pauses the rollout.
Late outcomes still update the retained counts, but do not reopen or promote a
paused rollout. Submit again to start a new observation cycle. The demo uses a
bounded request burst followed by the remaining observation time; it is not a
sustained-throughput qualification.

Control restart recovers committed production state and conservatively pauses
an active observation. Router restart fetches a new route. PostgreSQL's dedicated
volume retains committed state across container restarts. In-flight records with
lost outcomes remain unknown, not retroactively successful.

## What this deliberately does not prove

- One control process and one router only; no HA or distributed consensus.
- Trusted local workstation: public router prediction is unauthenticated on
  loopback. Internal control/predictors require the local token; configured
  upstreams are loopback-only. This is not an internet-facing auth/TLS design.
- Synthetic regression workload, not real production traffic or a model-quality
  benchmark. Request IDs are client controlled, so deterministic bucketing is not
  adversarially unbiased randomization.
- Short, bounded observation windows; no continuous 24-hour availability claim.
- Admission count is not an exact network-send count. Missing terminal records
  cannot establish whether a process sent a request before crashing.
- Injected HTTP-error/timeout servers are identified as test-only fault sources;
  ordinary happy-path predictions run the actual existing ONNX fixtures.
- Historical publication surfaces describe the older closed milestone. This new
  lab has its own documentation and evidence namespace, without rewriting those
  frozen claims or approving a remote release.

Early Windows/Docker runs also observed a control acknowledgment exceeding its
one-second deadline. The admission was durable but forwarding was not proved;
it remains unknown. A later instrumented 20-request diagnostic did not reproduce
that timeout. The underlying cause is unconfirmed; no timeout was relaxed and
no successful retry was substituted for the failed request.

One 12-client shadow saturation run returned 11 stable HTTP 200 responses and one
HTTP 503, with four completed shadow requests and eight recorded shadow drops.
The final bounded shadow test uses six simultaneous clients to exceed the
four-shadow limit without also assuming that twelve control transactions can
all meet the same deadline. These are local capacity limits, not production SLOs.

For local diagnostic runs, set `MDCP_DELIVERY_DIAGNOSTICS=1` and
`MDCP_DELIVERY_HTTP_DEBUG=1` before starting. Logs contain fixed operation paths,
status/exception classes and timing phases; they omit tokens, DSNs and payloads.

See [the implementation plan](../superpowers/plans/2026-11-03-local-delivery-m1.md)
for the acceptance contract and [local-results.md](local-results.md) for executed
cases, results and limits. Test and run results must be read from actual execution
evidence; this operating guide alone is not a passing receipt.
