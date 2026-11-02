"""Opt-in true HTTP/ONNX/PostgreSQL tests. Never silently launch infrastructure in CI."""

import hashlib
import os
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("MDCP_DELIVERY_E2E") != "1", reason="explicit local delivery E2E opt-in required"
)


@pytest.fixture
def lab(monkeypatch):
    from lab_support import RunningLab

    # Explicit bounded test policy; production default remains10 seconds.
    # Longer observation retains all gates while allowing this workstation's
    # durable PostgreSQL transactions to finish before the cutoff.
    monkeypatch.setenv("MDCP_DELIVERY_WINDOW_SECONDS", "30")
    instance = RunningLab()
    try:
        yield instance
    finally:
        instance.close()


def selected_ids(prefix, count):
    result = []
    for index in range(100000):
        value = f"{prefix}-{index}"
        if int(hashlib.sha256(value.encode()).hexdigest(), 16) % 100 < 10:
            result.append(value)
            if len(result) == count:
                return result
    raise AssertionError("could not produce deterministic canary workload")


def test_real_shadow_canary_promotion_and_restart_recovery(lab):
    from concurrent.futures import ThreadPoolExecutor

    state = lab.canary()
    stable, candidate = state["stable"], state["candidate"]
    observed = set()
    # 75 independently bucketed IDs include12 candidate requests. Finish this
    # bounded burst before the30-second evidence cutoff, then observe the rest.
    ids = [f"canary-{index}" for index in range(75)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lab.predict, ids))
    for request_id, response in zip(ids, responses, strict=True):
        assert response.status_code == 200, response.text
        expected = (
            candidate
            if int(hashlib.sha256(request_id.encode()).hexdigest(), 16) % 100 < 10
            else stable
        )
        assert response.json()["release_id"] == expected
        observed.add(expected)
    assert observed == {stable, candidate}
    lab.wait_pass()
    promoted = lab.command("promote")
    assert promoted["stable"] == candidate
    time.sleep(2.05)
    assert lab.predict("promoted").json()["release_id"] == candidate
    lab.restart("control")
    lab.restart("router")
    assert lab.state()["stable"] == candidate
    assert lab.predict("after-process-restart").json()["release_id"] == candidate
    from lab_support import LAB

    assert LAB.docker("restart", LAB.CONTAINER).returncode == 0
    LAB.database_ready()
    time.sleep(0.5)
    assert lab.state()["stable"] == candidate
    assert lab.predict("after-postgres-restart").json()["release_id"] == candidate


def test_actual_candidate_process_crash_rolls_back_and_stays_stable(lab):
    state = lab.canary()
    from lab_support import LAB, kill_record

    kill_record(lab.info["processes"]["candidate"])
    deadline = time.monotonic() + 3
    while LAB.is_owned_process(lab.info["processes"]["candidate"]) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not LAB.is_owned_process(lab.info["processes"]["candidate"])
    response = lab.predict(selected_ids("crash", 1)[0])
    # Windows may time out connecting to a terminated listener rather than
    # immediately return a transport error. Keep the actual outcome distinct.
    assert response.status_code in (502, 504)
    assert response.json()["detail"] == (
        "transport_error" if response.status_code == 502 else "timeout"
    )
    lab.record(
        "actual_process_crash",
        target=lab.info["processes"]["candidate"],
        observed_outcome=response.json()["detail"],
    )
    rolled = lab.state()
    assert rolled["phase"] == "ROLLED_BACK"
    lab.record("rollback_observed", revision=rolled["revision"])
    time.sleep(2.05)
    for request_id in selected_ids("post-rollback", 10):
        assert lab.predict(request_id).json()["release_id"] == state["stable"]


def test_restart_during_observation_pauses_without_promoting(lab):
    lab.shadow()
    state = lab.command("canary")
    lab.restart("control")
    assert lab.state()["phase"] == "PAUSED"
    assert lab.state()["stable"] == state["stable"]
    time.sleep(2.05)
    assert lab.predict(selected_ids("paused", 1)[0]).json()["release_id"] == state["stable"]


def test_elapsed_window_without_traffic_is_unknown(lab):
    from lab_support import ROOT

    from mdcp.delivery.manifest import build_manifest

    lab.command("submit", build_manifest(ROOT, "candidate"))
    lab.command("shadow")
    deadline = time.monotonic() + lab.state()["policy"]["window_seconds"] + 5
    while time.monotonic() < deadline:
        state = lab.state()
        if state["phase"] == "PAUSED":
            assert state["evidence"]["verdict"] == "UNKNOWN"
            return
        time.sleep(0.1)
    raise AssertionError("silent window did not pause")


@pytest.mark.parametrize("mode,status", [("http_error", 502), ("timeout", 504)])
def test_injected_candidate_error_has_truthful_outcome_and_bounded_rollback(lab, mode, status):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta

    state = lab.canary()
    with lab.injected_backend(mode) as events:
        with ThreadPoolExecutor(max_workers=4) as pool:
            pending = [pool.submit(lab.predict, request_id) for request_id in selected_ids(mode, 4)]
            results = [future.result() for future in pending]
        assert any(
            response.status_code == status and response.json()["detail"] == mode
            for response in results
        )
        assert all(response.status_code in (status, 503) for response in results)
        rolled = lab.state()
        assert rolled["phase"] == "ROLLED_BACK"
        observed_at = time.monotonic()
        lab.record("rollback_observed", revision=rolled["revision"])
        # Offer traffic throughout the convergence interval, not only after a quiet wait.
        for request_id in selected_ids("after-" + mode, 100):
            response = lab.predict(request_id)
            elapsed = time.monotonic() - observed_at
            if response.status_code == 200:
                assert response.json()["release_id"] == state["stable"]
            else:
                assert response.status_code == 503 and elapsed < 2
            if elapsed > 3:
                break
            time.sleep(0.05)
        received = [json.loads(line) for line in events.read_text().splitlines()]
        assert 1 <= len(received) <= 4
        assert all(item["at"] < observed_at + 2 for item in received)
        durable = lab.read_durable()
        rollback_at = datetime.fromisoformat(
            next(row["at"] for row in durable["audit"] if row["action"] == "candidate_failure")
        )
        initial_candidates = [
            row
            for row in durable["admissions"]
            if row["body"]["request_id"] in selected_ids(mode, 4)
        ]
        candidates = [
            row
            for row in durable["admissions"]
            if row["observation_id"] == rolled["observation_id"]
            and row["body"]["release_id"] == state["candidate"]
            and row["body"]["kind"] in ("candidate", "shadow")
        ]
        assert all(
            datetime.fromisoformat(row["admitted_at"]) <= rollback_at + timedelta(seconds=2)
            for row in candidates
        )
        # Audit insertion precedes commit: this is a conservative, stricter timing anchor.
        inflight = [
            row
            for row in initial_candidates
            if row["terminal_at"] and datetime.fromisoformat(row["terminal_at"]) > rollback_at
        ]
        if mode == "timeout":
            assert len(initial_candidates) >= 2 and inflight
        lab.record(
            "candidate_cutoff_verified",
            injected_receipts=received,
            rollback_observed_at=observed_at,
            rollback_audit_at=rollback_at.isoformat(),
            audit_precedes_commit=True,
            inflight_after_rollback=inflight,
            bound_seconds=2,
        )


def test_saturated_shadow_pauses_without_hiding_dropped_work(lab):
    from concurrent.futures import ThreadPoolExecutor

    from lab_support import ROOT

    from mdcp.delivery.manifest import build_manifest

    lab.command("submit", build_manifest(ROOT, "candidate"))
    with lab.injected_backend("slow_success"):
        state = lab.command("shadow")
        time.sleep(2.05)
        # Six simultaneous requests exceed the four-shadow bound without also
        # using the earlier12-request control-plane saturation workload.
        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(lab.predict, [f"saturation-{i}" for i in range(6)]))
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json()["release_id"] == state["stable"] for response in responses)
        deadline = time.monotonic() + lab.state()["policy"]["window_seconds"] + 5
        while time.monotonic() < deadline:
            state = lab.state()
            if state["phase"] == "PAUSED":
                assert state["evidence"]["dropped"] > 0
                assert state["evidence"]["verdict"] == "UNKNOWN"
                assert state["evidence"]["failures"] == 0
                return
            time.sleep(0.1)
        raise AssertionError(state)


def test_router_crash_leaves_missing_terminal_unknown(lab):
    from concurrent.futures import ThreadPoolExecutor

    import httpx
    from lab_support import kill_record

    lab.canary()
    with lab.injected_backend("timeout") as events, ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(lab.predict, selected_ids("lost-terminal", 1)[0])
        deadline = time.monotonic() + 3
        while not events.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert events.exists(), "backend must actually receive the admitted request before crash"
        kill_record(lab.info["processes"]["router"])
        with pytest.raises(httpx.HTTPError):
            request.result()
        deadline = time.monotonic() + lab.state()["policy"]["window_seconds"] + 5
        while time.monotonic() < deadline:
            state = lab.state()
            if state["phase"] == "PAUSED":
                assert state["evidence"]["pending"] == 1
                assert state["evidence"]["verdict"] == "UNKNOWN"
                return
            time.sleep(0.1)
        raise AssertionError(state)
