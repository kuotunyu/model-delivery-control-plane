# Local Delivery M1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Track actual evidence in the plan's local SDD ledger.

**Goal:** Deliver a runnable local CPU model-delivery system with evidence-gated shadow/canary/promotion, automatic rollback and durable recovery.

**Architecture:** One PostgreSQL-backed control service, one HTTP router, and two real CPU ONNX predictors. The router records durable admissions before forwarding, records outcomes, uses a short-lived routing lease, and fails closed when evidence/control cannot be trusted. Operator commands and state changes are atomic, revision-checked and idempotent.

**Tech Stack:** Existing locked Python 3.12, FastAPI, httpx, psycopg, ONNX Runtime, pytest; isolated PostgreSQL 16 Docker container. No dependency lock changes.

## Global Constraints

- Local implementation, dependency/image installation, tests and local commits are approved. No push, external deployment, paid APIs, training, GPU or model downloads.
- H2 stays sealed. Existing benchmark, descriptors, serving identity v1/v2 and public offline-closure evidence remain byte-identical. New lab identity is explicitly `synthetic_test`, not release-CI/OCI or production authority.
- All new application code is under `src/mdcp/delivery/`; tests under `tests/delivery/`; documentation under `docs/delivery/`; scripts start with `delivery-`. Do not modify frozen source/config inventories.
- Reuse the two tiny synthetic ONNX fixtures, and the frozen BikeRequest and OnnxPredictor by import only. New manifests bind artifact digest, request schema, delivery source identity and role. Only two allowlisted local artifacts/backends: no supplied URLs/paths.
- One control and one router process are supported. No HA/multiple-router claim. Internal endpoints only on a private container network or loopback with a local shared token; PostgreSQL not public. Credentials stay in ignored runtime state.
- Fixed default policy: 10-second observation window, minimum 10 candidate outcomes, zero candidate error/timeout tolerance; configurable bounded window/minimum for local tests only. PASS requires elapsed full window, sufficient terminal successes, no pending or rejected admissions, and live evidence. Missing or incomplete evidence is UNKNOWN/PAUSED; failures are FAIL/ROLLED_BACK. A successful shadow window permits canary; a successful canary window permits explicit promotion. No automatic promotion.
- Canary selects deterministic SHA256(request_id) buckets modulo 100 <10, without depending on Python hash seed. Shadow copies the same request to the candidate, bounded concurrency, stable response only. Dropped shadow work counts as incomplete evidence. Client-selected IDs mean this is demonstrative routing, not adversarially unbiased randomization.
- Routing revisions are owned by the router/control, not the frozen predictor's boot-time revision. Route lease is at most 2 seconds from start of control fetch, not response receipt. No new candidate admissions after rollback commit +2 seconds; already-admitted requests separately retained. Request timeout 1 second. Expired lease/control failure returns 503 rather than guessing.
- Admission authorization is persisted and checked against current revision/state before sending; terminal outcomes bind to admission identity and are immutable/idempotent. Transport error and timeout are distinct, failures never erased by retrying stable. Conservative pause on lost telemetry; pending admissions cannot PASS.
- PostgreSQL row lock serializes deployment transitions with idempotency payload digest and optimistic expected_revision; state, route and audit committed together. No network calls while holding transition locks. Database errors fail closed.
- Control restart recovers committed PRODUCTION; an in-progress observation is conservatively PAUSED with fresh revision. Router restart reacquires route and never reuses an expired lease. PostgreSQL restart preserves committed state on its dedicated volume.
- Synthetic fixtures establish delivery behavior only, not real workload/model quality. Document local limitations and retain failing run evidence.

## HTTP contract and component boundaries

All control and predictor endpoints except readiness require `X-MDCP-Token` from environment. Router public prediction is unauthenticated and loopback-only; it trusts the local workstation, not arbitrary network clients. HTTP control is internal. JSON uses `extra=forbid` schemas. M1 upstream origins are restricted to loopback.

Control:
- `GET /health/ready`: readiness.
- `GET /v1/state`: complete deployment state, revision, manifest registry and current evidence summary.
- `GET /v1/route`: `{revision, phase, stable, candidate, candidate_percent, shadow, lease_seconds}`; `stable`/`candidate` are registered lab release IDs, no arbitrary destinations.
- `POST /v1/commands`: `{key, expected_revision, action, release?}`. Actions `submit`, `shadow`, `canary`, `promote`, `rollback`, `evaluate`; successful response is state. `release` is a typed manifest only for submit. Conflicting/reused key with changed payload or stale revision ->409. Invalid release ->422. Same key+payload returns original response even after later transitions.
- `POST /v1/admissions`: `{event_id, request_id, revision, release_id, kind}` with kind `stable|candidate|shadow|shadow_dropped`. Persist first; reject stale route ->409. Response includes event_id. Reusing event_id with identical payload is idempotent; changed payload conflicts. Router does not forward after refused admission.
- `POST /v1/outcomes`: `{event_id, outcome, latency_ms}`; outcome `success|http_error|timeout|transport_error|invalid_response|lease_expired`. Lease expiry before forwarding is incomplete evidence (UNKNOWN), not an attempted transport failure. Immutable terminal outcome; failure of active candidate automatically rolls back in same transaction. Historical outcomes remain recorded without rolling back an unrelated current release. Retain the former stable after promotion for rollback on a true failure of the newly promoted release.
- Controller periodically evaluates elapsed observation windows; UNKNOWN pauses and routes stable. Explicit evaluate supports deterministic testing with real elapsed clocks; no client-supplied success verdicts/timestamps.

Predictor: `GET /health/ready` returns lab release identity and role; `POST /v1/predict` accepts BikeRequest and returns `{request_id, release_id, prediction}` with real CPU inference. Its process is terminated externally for crash tests; delay/error injection belongs to a separate test-only proxy, never production endpoint.

Router: `POST /v1/predict`, `GET /health/ready`; public response adds actual `route_revision` and backend `release_id`; predictor identity/request/finite prediction strictly checked. Async bounded shadow work survives the caller response and drains at shutdown. Router retains fresh lease only, resolves release IDs to fixed role endpoints from verified registry mapping. Token never sent to arbitrary URLs.

## Task 1: Contracts, manifest validation, durable control

**Files:** Create `src/mdcp/delivery/{__init__,contracts,manifest,store,control}.py`, `tests/delivery/test_control.py`, `tests/delivery/test_manifest.py`.
**Interfaces:** `manifest.build_manifest(root: Path, role: str) -> dict`; `manifest.validate_manifest(root: Path, manifest: dict) -> None`; `control.create_app(dsn: str, token: str, root: Path, window_seconds: float=10, min_samples: int=10) -> FastAPI`. Expose module app only with configured environment. Store uses psycopg and dedicated schema. Root owns container/bootstrap tooling; tests receive `MDCP_DELIVERY_TEST_DSN` and skip explicitly when absent.

- [x] Write and observe red tests for tampered model/schema/source identity, invalid state transitions, admission/outcome binding, duplicate/conflicting commands and concurrent expected_revision commands. Real PostgreSQL tests use a unique schema, do not reset a shared database.
- [x] Implement typed contracts and deterministic manifest hash in a new lab namespace. Source identity covers new delivery files and imported immutable runtime/request/features source; identity computation is stable across absolute paths.
- [x] Implement transactions, registry, audit, admission/outcome persistence and policy evaluator. Register stable fixture at initialization. Submission validates candidate before entering transaction, stores digest and rejection audit without replacing deployment on failure.
- [x] Run unit and real PostgreSQL tests, including process-independent app restart and durable state. Prove promotion denied before complete window; insufficient/pending evidence pauses; candidate failure rolls back; old events cannot poison a subsequent release/window.
- [x] Commit only owned task files with formal author; record commands, failures and passing results in SDD task report. Review contract and concurrency before Task 2.

Example behavioral assertions (actual fixtures implemented in tests):
```python
assert response.status_code == 409  # stale expected revision
assert same_key_response.json() == original_response.json()
assert state['phase'] == 'PAUSED'  # elapsed window with missing terminal outcome
assert state['phase'] == 'ROLLED_BACK'  # candidate transport failure
```

## Task 2: Real prediction and bounded HTTP routing

**Files:** Create `src/mdcp/delivery/{predictor,router}.py`, `tests/delivery/test_predictor.py`, `tests/delivery/test_router.py`.
**Consumes:** Task 1 HTTP contract and manifest builder. **Produces:** `predictor.create_app(root: Path, role: str, token: str) -> FastAPI`, `router.create_app(control_url: str, stable_url: str, candidate_url: str, token: str) -> FastAPI` and environment-configured module apps.

- [x] Write failing tests for actual fixture ONNX response/binding, deterministic10% routing, stable-only shadow response, rejected admission preventing send, lease expiry anchored at fetch start, failed terminal delivery, and bounded shadow saturation.
- [x] Implement predictor using frozen OnnxPredictor by import; never expose its historical boot revision as current route revision.
- [x] Implement router with short lease and typed backend responses, bounded request timeout/concurrency, durable admission/outcome HTTP exchange and safe errors. No stable retry that hides candidate failure. Ensure candidate failure reaches control before returning failure when possible; telemetry failure invalidates lease and leaves pending evidence.
- [x] Verify with real HTTP subprocesses in Task 3 plus targeted tests. Commit only owned files; review before integration acceptance.

Example invariant:
```python
assert client_response['release_id'] == stable_id  # in SHADOW
assert backend_received_request == original_request
assert not candidate_calls_after_rollback_deadline
```

## Task 3: Local launcher, end-to-end faults, documentation

**Files:** Create `scripts/delivery-lab.py`, `tests/delivery/test_e2e.py`, `docs/delivery/local-lab.md`; root owns these, append new docs rather than modifying frozen publication surfaces.
**Consumes:** Task 1/2 module apps. **Produces:** `python scripts/delivery-lab.py start|demo|status|stop`, ignored `runtime/delivery/` credentials/process metadata/logs/results, and a standalone JSON run summary.

- [x] Build local launcher with dedicated named PostgreSQL container and persistent volume, loopback port, non-superuser application role/schema; start four HTTP services with hidden Windows processes. Record PID and process start identity, source identity, ports; refuse collisions, never kill unrelated PIDs. Stop drains router then stops owned HTTP children and PostgreSQL container, preserving volume/raw logs. Do not use docker prune/down -v.
- [x] Execute happy path through true stable/shadow/canary/promote. Report offered/admitted/terminal outcomes, selected release IDs and revision, not only HTTP status.
- [x] Execute candidate HTTP error, timeout and real process termination separately. Verify rollback commit, last new candidate admission, bounded convergence and in-flight outcomes. Include saturation/missing telemetry ->PAUSED, invalid manifests, duplicate/conflicting/concurrent commands, control/router/PostgreSQL restart recovery.
- [x] Preserve each run uniquely, including failed runs. Verify source unchanged during final integration run. Test stop retains durable state/volume and can restart safely.
- [x] Run existing public-release verifier, reviewer-demo, identity isolation and full pytest suite plus ruff. Baseline failures distinguished from regressions; do not weaken gates or recreate sealed evidence.
- [x] Independent whole-branch review, fix demonstrated scope defects, rerun affected checks. Document actual evidence, architecture, limits, recovery and commands. Commit local only and update only MDCP's board/handoff rows.

## Acceptance matrix

Each global requirement must point to a named test or raw demo case in final report. Unit test pass alone is not end-to-end evidence. No overall completion claim while restart, true ONNX, durable state, failure rollback, lease cutoff or full-window promotion evidence is missing.
