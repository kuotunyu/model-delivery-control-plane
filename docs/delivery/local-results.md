# Local delivery M1 validation — 2026-11-03

This report concerns the new synthetic local delivery lab only. Existing offline
closure, historical benchmarks, v1/v2 identities and sealed H2 were not modified.
No remote push, external deployment, paid API, training or GPU execution occurred.

## Qualified configuration

Windows 11, Python 3.12.13, Docker Linux engine 29.8.1, pinned PostgreSQL 16.10;
four loopback Python HTTP services and a dedicated persistent database volume.
The two existing synthetic artifacts executed through CPU ONNX Runtime.

End-to-end policy: full 30-second observation windows, at least 10 successful
candidate outcomes, zero candidate failures or incomplete evidence; canary
selection uses 10 of 100 deterministic request-ID buckets. The 75-request canary
burst used four concurrent clients and selected 12 candidate requests. These are
actual sample counts, not a claim that every small sample is exactly 10%.
Control/request deadline 1 second and route lease 2 seconds remained unchanged.
The application default 10-second window was not qualified for this same load.

## Executed end-to-end cases

`tests/delivery/test_e2e.py`: **8 passed in 384.95 seconds**. Passing a fault case
means the required failure handling was observed, not that its requests succeeded.

| Case | Client observations | Durable records, including shadow | Final behavior |
|---|---|---|---|
| Shadow, canary, promotion; control/router/PostgreSQL restarts |98 HTTP 200 |118 successful terminal outcomes |Committed production recovered |
| Exact candidate process terminated |30 HTTP 200, 1 HTTP 504 |50 success, 1 timeout |Automatic rollback |
| Control restart during observation |21 HTTP 200 |41 success |PAUSED, no promotion |
| No traffic |0 requests |0 records |UNKNOWN / PAUSED |
| Injected candidate HTTP errors |37 HTTP 200, 2 HTTP 502, 2 HTTP 503 |57 success, 2 HTTP errors; two stale admissions refused |Automatic rollback |
| Injected candidate timeout |34 HTTP 200, 4 HTTP 504 |54 success, 4 timeout |Automatic rollback |
| Six clients exceed four-shadow bound |6 HTTP 200 |10 success, 2 explicit shadow drops |UNKNOWN / PAUSED |
| Router terminated after backend received request |20 HTTP 200 and one expected client transport exception |40 success, 1 missing terminal outcome |UNKNOWN / PAUSED |

Admission is not equivalent to network send. No exact sent count is inferred
from admissions or timeout outcomes. The last case's client log has 21 offers and
20 HTTP responses; its expected transport exception is separately asserted by
the test. The database's missing terminal outcome remains unknown.

Seven passing windows were independently recomputed from raw receipts. Every
one lasted at least 30 seconds, met the minimum sample count and had zero pending,
failed, dropped, rejected or incomplete candidate evidence. The two fault cutoff
cases checked all candidate/shadow admissions in the current observation against
the rollback audit timestamp plus 2 seconds. Audit insertion precedes commit, so
this is a conservative timing anchor, not a precise commit timestamp. One and
three already-admitted outcomes respectively completed after that audit time;
they were retained separately instead of claiming instantaneous cancellation.

All eight runs had identical before/after source snapshots and no cleanup errors.
An independent review recomputed window gates, cutoff checks, counts and source
hash consistency from the raw files.

## Evidence locations

Acceptance coverage combines real-process cases with focused boundary tests:

| Requirement | Evidence |
|---|---|
| Actual CPU inference, shadow, deterministic canary, explicit promotion | E2E case 1; `test_predictor_real_cpu_identity_and_auth`, `test_canary_bucket_selection_is_deterministic` |
| Full-window gates and durable gate snapshots | Seven audited E2E windows; `test_full_window_required_pending_pauses`, `test_canary_audit_preserves_shadow_gate_snapshot`, `test_promote_persists_fresh_pass_without_background_evaluator` |
| Atomic commands, idempotency and competing revisions | Real-PostgreSQL `test_commands_are_atomic_and_immutable` |
| Manifest bytes, role, schema and source validation | `test_manifest_detects_actual_file_tampering`, `test_recomputed_manifest_cannot_authorize_changed_or_cross_role_artifact`, `test_restart_revalidates_registered_artifact_bytes` |
| Durable admission before dispatch and immutable terminal evidence | `test_rejected_admission_prevents_backend_send`, `test_terminal_timestamp_is_durable_and_immutable_on_retry`, `test_malformed_durable_ack_fails_closed_without_unhandled_task` |
| True process loss, HTTP errors, timeouts and rollback convergence | E2E cases 2, 5 and 6; admission cutoff and in-flight checks in cases 5 and 6 |
| Missing evidence and bounded shadow work cannot authorize promotion | E2E cases 3, 4, 7 and 8 |
| Lease expiry and telemetry failure fail closed | `test_expired_fetch_start_lease_never_dispatches`, `test_lease_expiry_after_admission_is_not_transport_failure`, `test_failed_terminal_telemetry_returns_unavailable` |
| Restart recovery, persistent database and conservative active observation | E2E cases 1 and 3 |
| Old observations cannot poison a new window | `test_old_pending_failure_cannot_poison_new_window`, `test_only_current_window_rejections_block_pass` |
| Loopback token boundary, safe lifecycle and retained failure evidence | `test_router_rejects_non_loopback_token_destinations`, `test_live_identity_and_recycled_pid_are_distinguished`, `test_cleanup_always_preserves_summary_when_a_stage_fails` |

Local-only receipt directory: `.superpowers/sdd/2026-11-03-local-delivery-m1/`.
`e2e-run7.xml`, `e2e-run7.log` and `final-run-audit.json` contain the passing
execution summary. Each run below retains `client-events.jsonl`, service logs,
`durable-evidence.json`, `summary.json` and process identity records under ignored
`runtime/delivery/runs/`:

| Case order | Run ID |
|---|---|
|1 |`20261102T185709-77bb70c6` |
|2 |`20261102T185825-8d004556` |
|3 |`20261102T185907-812b58a8` |
|4 |`20261102T185947-c401b353` |
|5 |`20261102T190024-33f4b2eb` |
|6 |`20261102T190105-0a07b5d7` |
|7 |`20261102T190149-c75e369b` |
|8 |`20261102T190226-c120c19e` |

Run IDs are UTC; the work occurred on November 3 in Asia/Taipei. These private
local receipts are not a remote release attestation or a portable public bundle.

## Failures and limits retained

- The first integration run exposed admission acknowledgment arriving after a
  nearly expired lease. The router now reserves the bounded admission budget
  before lease reuse; the original failure remains recorded.
- Earlier 10-second windows paused with in-flight work at the cutoff. No policy
  verdict was rewritten. Late terminal counts do not automatically reopen a
  paused rollout. The qualified 30-second policy is explicitly different.
- One isolated control acknowledgment exceeded one second. A later instrumented
  twenty-request diagnostic did not reproduce it; its underlying cause remains
  unconfirmed. No speculative connection pool or relaxed deadline was adopted.
- A twelve-client shadow run returned eleven stable HTTP200 responses and one
  HTTP 503. The four shadow successes and eight dropped shadows were retained.
  This is a measured local capacity limit, not a production SLO.
- On Windows, connecting after confirmed process termination yielded timeout;
  it was not relabeled as a proven transport interruption.
- The first combined regression had 1 failure, 1,721 passes and 15 skips. The
  rejection-boundary test's 1.2-second observation window expired during setup;
  retained database timestamps confirmed that the application correctly excluded
  the now-stale revision. A deliberately slow setup reproduced this failure.
  Commit `756eea8` changes only that test's clock control and adds phase/revision
  assertions. Both branches and all 19 control tests then passed. Application
  behavior was unchanged; the original failing run is retained.

The failed runs, review findings and red/green regressions remain in the local
receipt directory and their original run directories. No historical evaluation
or receipt was overwritten to turn failure into success.

The run7 source snapshots belong to the tree actually exercised in those runs.
The subsequent clock correction changes only `tests/delivery/test_control.py`;
application modules, imported runtime, model bytes and the E2E harness still
match the recorded snapshots. The final full regression covers the corrected
test tree separately.

## Regression and resource closure

Before implementation, the existing full suite passed 1,641 tests with 7 skips.
The final combined regression passed **1,722 tests with 15 skips in 1,494.00
seconds**, with zero failures or errors (`final-regression2.log` and XML).
Eight skips are the explicitly opt-in E2E cases, already executed separately
above. The other seven are the pre-existing optional formal-PostgreSQL profile,
explicitly authorized development-prefix check, and platform-specific cases.
The new delivery control tests used the real local PostgreSQL database.

Global Ruff, `uv lock --check`, the existing public-release verifier, the
three-case reviewer demo and `git diff --check` passed. All files tracked at the
original base commit `1ea1061` remain unchanged; this milestone adds files only.
Independent review covered implementation, raw E2E gates and the test-only clock
correction. Changes remain on local branch `feat/local-delivery-m1`; no merge,
push or remote deployment was performed.

Closure verified on November 3: all four owned HTTP services were inactive and
the labelled `mdcp-delivery-m1-db` container was stopped using the existing
launcher. Its volume, image, credentials, database schemas and raw run evidence
were retained. Pre-stop lifecycle records were copied to separate local closure
receipts before updating the active resource state. Other stacks were untouched.

For startup, graceful stop, policy scope and recovery instructions, see
[local-lab.md](local-lab.md).
