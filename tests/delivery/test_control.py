import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def lab(monkeypatch):
    dsn = os.getenv("MDCP_DELIVERY_TEST_DSN")
    if not dsn:
        pytest.skip("MDCP_DELIVERY_TEST_DSN required: real PostgreSQL integration")
    from mdcp.delivery.control import create_app

    monkeypatch.setenv("MDCP_DELIVERY_SCHEMA", "test_" + uuid.uuid4().hex)
    app = create_app(dsn, "secret", ROOT, window_seconds=1.2, min_samples=1)
    with TestClient(app, headers={"X-MDCP-Token": "secret"}) as client:
        yield client


def command(client, action, **extra):
    for _ in range(3):
        response = client.post(
            "/v1/commands",
            json={
                "key": uuid.uuid4().hex,
                "expected_revision": client.get("/v1/state").json()["revision"],
                "action": action,
                **extra,
            },
        )
        if (
            response.status_code != 409
            or response.json().get("detail") != "stale expected_revision"
        ):
            return response
    return response


def observe(client, kind="shadow"):
    from mdcp.delivery.manifest import build_manifest

    assert command(client, "submit", release=build_manifest(ROOT, "candidate")).status_code == 200
    assert command(client, "shadow").status_code == 200
    state = client.get("/v1/state").json()
    event = {
        "event_id": uuid.uuid4().hex,
        "request_id": "r",
        "revision": state["revision"],
        "release_id": state["candidate"],
        "kind": kind,
    }
    assert client.post("/v1/admissions", json=event).status_code == 200
    return event


def test_commands_are_atomic_and_immutable(lab):
    client = lab
    payload = {"key": "same", "expected_revision": 1, "action": "rollback"}
    first = client.post("/v1/commands", json=payload)
    assert first.status_code == 200
    assert client.post("/v1/commands", json=payload).json() == first.json()
    assert client.post("/v1/commands", json={**payload, "action": "evaluate"}).status_code == 409
    assert command(client, "promote").status_code == 409
    rev = client.get("/v1/state").json()["revision"]

    def send(i):
        return client.post(
            "/v1/commands", json={"key": str(i), "expected_revision": rev, "action": "rollback"}
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, range(2))) == [200, 409]


def test_full_window_required_pending_pauses(lab):
    client = lab
    observe(client)
    assert command(client, "canary").status_code == 409
    time.sleep(1.3)
    assert command(client, "evaluate").json()["phase"] == "PAUSED"
    assert client.get("/v1/route").json()["candidate_percent"] == 0


def test_terminal_binding_failure_rollback_and_stale_events(lab):
    client = lab
    event = observe(client)
    assert client.post("/v1/admissions", json=event).status_code == 200
    assert client.post("/v1/admissions", json={**event, "request_id": "changed"}).status_code == 409
    outcome = {"event_id": event["event_id"], "outcome": "timeout", "latency_ms": 1000}
    assert client.post("/v1/outcomes", json=outcome).json()["phase"] == "ROLLED_BACK"
    assert client.post("/v1/outcomes", json=outcome).status_code == 200
    assert client.post("/v1/outcomes", json={**outcome, "outcome": "success"}).status_code == 409
    assert client.post("/v1/admissions", json={**event, "event_id": "stale"}).status_code == 409


def test_success_windows_promote_and_restart_recovery(lab):
    from mdcp.delivery.control import create_app

    client = lab
    dsn = os.environ["MDCP_DELIVERY_TEST_DSN"]
    event = observe(client)
    assert (
        client.post(
            "/v1/outcomes",
            json={"event_id": event["event_id"], "outcome": "success", "latency_ms": 1},
        ).status_code
        == 200
    )
    assert command(client, "canary").status_code == 409
    time.sleep(1.3)
    assert command(client, "evaluate").json()["evidence"]["verdict"] == "PASS"
    assert command(client, "canary").status_code == 200
    state = client.get("/v1/state").json()
    event.update(event_id=uuid.uuid4().hex, revision=state["revision"], kind="candidate")
    assert client.post("/v1/admissions", json=event).status_code == 200
    assert (
        client.post(
            "/v1/outcomes",
            json={"event_id": event["event_id"], "outcome": "success", "latency_ms": 1},
        ).status_code
        == 200
    )
    time.sleep(1.3)
    assert command(client, "evaluate").json()["evidence"]["verdict"] == "PASS"
    promoted = command(client, "promote").json()
    assert promoted["phase"] == "PRODUCTION"
    with TestClient(
        create_app(dsn, "secret", ROOT, 1.2, 1), headers={"X-MDCP-Token": "secret"}
    ) as restarted:
        assert restarted.get("/v1/state").json()["stable"] == state["candidate"]
        event.update(event_id=uuid.uuid4().hex, revision=promoted["revision"], kind="stable")
        assert restarted.post("/v1/admissions", json=event).status_code == 200
        failed = restarted.post(
            "/v1/outcomes",
            json={"event_id": event["event_id"], "outcome": "transport_error", "latency_ms": 1},
        ).json()
        assert failed["phase"] == "ROLLED_BACK"
        assert failed["stable"] != state["candidate"]


def test_restart_pauses_active_observation(lab):
    from mdcp.delivery.control import create_app

    client = lab
    dsn = os.environ["MDCP_DELIVERY_TEST_DSN"]
    observe(client)
    with TestClient(
        create_app(dsn, "secret", ROOT, 1.2, 1), headers={"X-MDCP-Token": "secret"}
    ) as restarted:
        assert restarted.get("/v1/state").json()["phase"] == "PAUSED"


def test_old_pending_failure_cannot_poison_new_window(lab):
    client = lab
    event = observe(client)
    assert command(client, "rollback").status_code == 200
    observe(client)
    result = client.post(
        "/v1/outcomes",
        json={"event_id": event["event_id"], "outcome": "transport_error", "latency_ms": 1},
    )
    assert result.status_code == 200
    assert client.get("/v1/state").json()["phase"] == "SHADOW"


def test_shadow_drop_prevents_pass(lab):
    client = lab
    observe(client, "shadow_dropped")
    time.sleep(1.3)
    assert command(client, "evaluate").json()["phase"] == "PAUSED"


@pytest.mark.parametrize("current_revision", [True, False])
def test_only_current_window_rejections_block_pass(lab, observation_clock, current_revision):
    client = lab
    event = observe(client)
    # Setup may exceed the full window in wall time under host/DB contention.
    # The test controls the observation clock rather than racing the evaluator.
    time.sleep(1.3)
    client.app.state.store.tick()
    assert client.get("/v1/state").json()["phase"] == "SHADOW"
    assert (
        client.post(
            "/v1/outcomes",
            json={"event_id": event["event_id"], "outcome": "success", "latency_ms": 1},
        ).status_code
        == 200
    )
    rejected = {**event, "event_id": uuid.uuid4().hex}
    if current_revision:
        rejected["release_id"] = client.get("/v1/state").json()["stable"]
    else:
        rejected["revision"] -= 1
    assert client.post("/v1/admissions", json=rejected).status_code == 409
    before_deadline = client.get("/v1/state").json()
    assert before_deadline["phase"] == "SHADOW"
    assert before_deadline["revision"] == event["revision"]
    observation_clock.advance(1.3)
    result = command(client, "evaluate").json()
    assert result["evidence"]["rejected"] == int(current_revision)
    assert result["phase"] == ("PAUSED" if current_revision else "SHADOW")
    assert result["evidence"]["verdict"] == ("UNKNOWN" if current_revision else "PASS")
    assert result["revision"] == event["revision"] + int(current_revision)


@pytest.fixture
def observation_clock(monkeypatch):
    import mdcp.delivery.store as store_module

    class Clock:
        current = datetime.now(UTC)
        fromisoformat = staticmethod(datetime.fromisoformat)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

        @classmethod
        def advance(cls, seconds):
            cls.current += timedelta(seconds=seconds)

    monkeypatch.setattr(store_module, "datetime", Clock)
    return Clock


def test_late_failure_after_pause_still_rolls_back_same_observation(lab):
    client = lab
    event = observe(client)
    time.sleep(1.3)
    assert command(client, "evaluate").json()["phase"] == "PAUSED"
    assert (
        client.post(
            "/v1/outcomes",
            json={"event_id": event["event_id"], "outcome": "http_error", "latency_ms": 1},
        ).json()["phase"]
        == "ROLLED_BACK"
    )


def test_auth_unknown_outcome_and_manifest_rejection(lab):
    from mdcp.delivery.manifest import build_manifest

    client = lab
    assert client.get("/v1/state", headers={"X-MDCP-Token": "wrong"}).status_code == 401
    assert (
        client.post(
            "/v1/outcomes", json={"event_id": "missing", "outcome": "success", "latency_ms": 1}
        ).status_code
        == 409
    )
    bad = {**build_manifest(ROOT, "candidate"), "artifact_sha256": "0" * 64}
    before = client.get("/v1/state").json()
    assert command(client, "submit", release=bad).status_code == 422
    assert client.get("/v1/state").json()["revision"] == before["revision"]


def test_lease_expiry_is_incomplete_evidence_not_model_failure(lab):
    client = lab
    event = observe(client)
    response = client.post(
        "/v1/outcomes",
        json={"event_id": event["event_id"], "outcome": "lease_expired", "latency_ms": 1},
    )
    assert response.status_code == 200
    assert response.json()["phase"] == "PAUSED"
    assert response.json()["evidence"]["verdict"] == "UNKNOWN"


def test_outcome_ack_binds_event_without_polluting_deployment_state(lab):
    client = lab
    event = observe(client)
    payload = {"event_id": event["event_id"], "outcome": "success", "latency_ms": 1}
    response = client.post("/v1/outcomes", json=payload)
    assert response.json()["event_id"] == event["event_id"]
    assert "event_id" not in client.get("/v1/state").json()
    assert client.post("/v1/outcomes", json=payload).json()["event_id"] == event["event_id"]


def test_policy_change_cannot_reinterpret_durable_evidence(lab):
    from mdcp.delivery.control import create_app

    with pytest.raises(ValueError, match="source/policy drift"):
        create_app(os.environ["MDCP_DELIVERY_TEST_DSN"], "secret", ROOT, 2, 1)


def test_restart_revalidates_registered_artifact_bytes(lab, tmp_path):
    from shutil import copy2, copytree

    from mdcp.delivery.control import create_app

    for name in ("src", "schemas", "tests/fixtures/artifacts"):
        copytree(ROOT / name, tmp_path / name)
    copy2(ROOT / "uv.lock", tmp_path / "uv.lock")
    artifact = tmp_path / "tests/fixtures/artifacts/stable/model.onnx"
    artifact.write_bytes(b"wrong artifact")
    with pytest.raises(ValueError, match="manifest"):
        create_app(os.environ["MDCP_DELIVERY_TEST_DSN"], "secret", tmp_path, 1.2, 1)


@pytest.fixture
def lab_without_evaluator(monkeypatch):
    dsn = os.getenv("MDCP_DELIVERY_TEST_DSN")
    if not dsn:
        pytest.skip("MDCP_DELIVERY_TEST_DSN required: real PostgreSQL integration")
    from mdcp.delivery.control import create_app

    monkeypatch.setenv("MDCP_DELIVERY_SCHEMA", "test_" + uuid.uuid4().hex)
    app = create_app(dsn, "secret", ROOT, window_seconds=1.2, min_samples=1)
    # No lifespan context: exercise promotion independently of periodic evaluator timing.
    client = TestClient(app, headers={"X-MDCP-Token": "secret"})
    yield client
    client.close()


def complete_without_evaluation(client, event):
    assert (
        client.post(
            "/v1/outcomes",
            json={"event_id": event["event_id"], "outcome": "success", "latency_ms": 1},
        ).status_code
        == 200
    )
    assert client.get("/v1/state").json()["evidence"]["verdict"] == "UNKNOWN"
    time.sleep(1.3)


def test_canary_audit_preserves_shadow_gate_snapshot(lab_without_evaluator):
    client = lab_without_evaluator
    event = observe(client)
    complete_without_evaluation(client, event)
    result = command(client, "canary")
    assert result.status_code == 200
    assert result.json()["evidence"]["verdict"] == "UNKNOWN"
    with client.app.state.store.connection() as conn:
        gate = conn.execute("SELECT detail FROM audit WHERE action='canary'").fetchone()["detail"][
            "gate"
        ]
    assert gate["verdict"] == "PASS"
    assert gate["successes"] == 1
    assert gate["window_complete"] is True
    assert gate["observation_id"] != result.json()["observation_id"]


def test_promote_persists_fresh_pass_without_background_evaluator(lab_without_evaluator):
    client = lab_without_evaluator
    event = observe(client)
    complete_without_evaluation(client, event)
    canary = command(client, "canary").json()
    event.update(event_id=uuid.uuid4().hex, revision=canary["revision"], kind="candidate")
    assert client.post("/v1/admissions", json=event).status_code == 200
    complete_without_evaluation(client, event)
    payload = {
        "key": "promote-without-tick",
        "expected_revision": canary["revision"],
        "action": "promote",
    }
    response = client.post("/v1/commands", json=payload)
    assert response.status_code == 200
    promoted = response.json()
    assert promoted["phase"] == "PRODUCTION"
    assert promoted["evidence"]["verdict"] == "PASS"
    assert client.get("/v1/state").json()["evidence"] == promoted["evidence"]
    assert command(client, "rollback").status_code == 200
    assert client.post("/v1/commands", json=payload).json() == promoted


def test_terminal_timestamp_is_durable_and_immutable_on_retry(lab):
    client = lab
    event = observe(client)
    payload = {"event_id": event["event_id"], "outcome": "success", "latency_ms": 1}
    assert client.post("/v1/outcomes", json=payload).status_code == 200
    store = client.app.state.store
    with store.connection() as conn:
        original = conn.execute(
            "SELECT admitted_at,terminal_at FROM admissions WHERE event_id=%s", (event["event_id"],)
        ).fetchone()
    assert original["terminal_at"] >= original["admitted_at"]
    time.sleep(0.02)
    assert client.post("/v1/outcomes", json=payload).status_code == 200
    assert client.post("/v1/outcomes", json={**payload, "outcome": "timeout"}).status_code == 409
    with store.connection() as conn:
        retained = conn.execute(
            "SELECT terminal_at FROM admissions WHERE event_id=%s", (event["event_id"],)
        ).fetchone()["terminal_at"]
    assert retained == original["terminal_at"]


def test_rollback_evidence_drains_late_outcomes_without_new_transition(lab_without_evaluator):
    client = lab_without_evaluator
    first = observe(client)
    second = {**first, "event_id": uuid.uuid4().hex}
    assert client.post("/v1/admissions", json=second).status_code == 200
    rolled_back = client.post(
        "/v1/outcomes",
        json={"event_id": first["event_id"], "outcome": "timeout", "latency_ms": 1000},
    ).json()
    assert rolled_back["phase"] == "ROLLED_BACK"
    assert rolled_back["evidence"]["pending"] == 1
    assert (
        client.post(
            "/v1/outcomes",
            json={"event_id": second["event_id"], "outcome": "success", "latency_ms": 1},
        ).status_code
        == 200
    )
    drained = client.get("/v1/state").json()
    assert drained["phase"] == "ROLLED_BACK"
    assert drained["revision"] == rolled_back["revision"]
    assert drained["evidence"]["pending"] == 0
    assert drained["evidence"]["successes"] == 1
    assert drained["evidence"]["failures"] == 1
