"""Lifecycle safety: a recycled PID must never be treated as our process."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("delivery_lab", ROOT / "scripts/delivery-lab.py")
LAB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LAB)


def test_live_identity_and_recycled_pid_are_distinguished():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        identity = LAB.process_identity(child.pid)
        assert identity is not None
        assert LAB.is_owned_process({"pid": child.pid, "identity": identity})
        assert not LAB.is_owned_process({"pid": child.pid, "identity": "different-start"})
    finally:
        child.terminate()
        child.wait(timeout=10)
    assert LAB.process_identity(child.pid) is None


def test_occupied_port_is_rejected_without_touching_listener():
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(RuntimeError, match="port"):
            LAB.require_free_port(port)
        assert listener.getsockname()[1] == port


def test_invalid_schema_never_reaches_database():
    with pytest.raises(ValueError, match="schema"):
        LAB.validate_schema("public; DROP DATABASE postgres")


def test_loopback_http_only():
    assert LAB.service_url(55440) == "http://127.0.0.1:55440"


@pytest.mark.parametrize("broken_stage", ["final_http_state", "stop", "durable_export"])
def test_cleanup_always_preserves_summary_when_a_stage_fails(tmp_path, monkeypatch, broken_stage):
    import json
    import threading

    import httpx
    import lab_support

    instance = lab_support.RunningLab.__new__(lab_support.RunningLab)
    instance.run, instance.records = tmp_path, []
    instance.record_lock = threading.Lock()
    instance.http = httpx.Client()
    instance.info = {"source_snapshot": LAB.source_snapshot()}

    def unavailable():
        raise RuntimeError("injected unavailable stage")

    instance.state = unavailable if broken_stage == "final_http_state" else lambda: {}
    instance.export_durable = (
        unavailable if broken_stage == "durable_export" else lambda: {"export_completed": True}
    )

    def stop(**_kwargs):
        if broken_stage == "stop":
            unavailable()
        return {"status": "stopped"}

    monkeypatch.setattr(lab_support.LAB, "stop", stop)
    if broken_stage == "final_http_state":
        instance.close()
    else:
        with pytest.raises(ExceptionGroup):
            instance.close()
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["cleanup_errors"] == [{"stage": broken_stage, "error": "RuntimeError"}]
    assert summary["source_unchanged"]
    if broken_stage != "stop":
        assert summary["stopped"]["status"] == "stopped"
    if broken_stage != "durable_export":
        assert summary["export_completed"]
