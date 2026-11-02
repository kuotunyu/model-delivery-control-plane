"""Real-process helpers exclusively for opt-in local delivery fault experiments."""

import ctypes
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("delivery_lab_e2e", ROOT / "scripts/delivery-lab.py")
LAB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LAB)


def kill_record(record):
    """Intentional crash of this experiment's exact process instance only."""
    if os.name != "nt":
        if not LAB.is_owned_process(record):
            raise RuntimeError("fault target no longer owned")
        import signal

        os.kill(record["pid"], signal.SIGKILL)
        return
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1001, False, record["pid"])
    if not handle:
        raise RuntimeError("cannot open owned fault target")
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            raise RuntimeError("cannot verify fault target creation")
        actual = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        if actual != record["identity"]:
            raise RuntimeError("fault target PID recycled")
        if not kernel.TerminateProcess(handle, 137):
            raise RuntimeError("owned process termination failed")
    finally:
        kernel.CloseHandle(handle)


class RunningLab:
    def __init__(self):
        self.info = LAB.start()
        self.run = Path(self.info["run_path"])
        self.token = (self.run / "token.txt").read_text()
        self.http = httpx.Client(timeout=5, trust_env=False, headers={"X-MDCP-Token": self.token})
        self.records = []
        self.record_lock = threading.Lock()
        self.children = []
        self.base = self.info["base_port"]

    def record(self, event, **values):
        with self.record_lock:
            entry = {"event": event, "monotonic": time.monotonic(), **values}
            self.records.append(entry)
            with (self.run / "client-events.jsonl").open("a", encoding="utf-8") as output:
                output.write(json.dumps(entry) + "\n")

    def state(self):
        response = self.http.get(LAB.service_url(self.base) + "/v1/state")
        response.raise_for_status()
        return response.json()

    def command(self, action, release=None):
        import uuid

        payload = {
            "key": str(uuid.uuid4()),
            "expected_revision": self.state()["revision"],
            "action": action,
        }
        if release is not None:
            payload["release"] = release
        response = self.http.post(LAB.service_url(self.base) + "/v1/commands", json=payload)
        self.record("command", action=action, status=response.status_code, body=response.json())
        response.raise_for_status()
        return response.json()

    def predict(self, request_id):
        request = {
            "request_id": request_id,
            "season": 1,
            "mnth": 1,
            "hr": 1,
            "holiday": 0,
            "weekday": 1,
            "workingday": 1,
            "weathersit": 1,
            "temp": 0.5,
            "atemp": 0.5,
            "hum": 0.5,
            "windspeed": 0.2,
        }
        self.record("offered", request_id=request_id)
        response = self.http.post(LAB.service_url(self.base + 3) + "/v1/predict", json=request)
        self.record(
            "client_terminal",
            request_id=request_id,
            status=response.status_code,
            body=response.json(),
        )
        return response

    def wait_pass(self):
        deadline = time.monotonic() + self.state()["policy"]["window_seconds"] + 5
        while time.monotonic() < deadline:
            state = self.state()
            if state["evidence"].get("verdict") == "PASS":
                self.record("window_pass", state=state)
                return state
            if state["phase"] in ("PAUSED", "ROLLED_BACK"):
                raise AssertionError(state)
            time.sleep(0.1)
        raise AssertionError("window did not pass within deadline")

    def shadow(self):
        from mdcp.delivery.manifest import build_manifest

        self.command("submit", build_manifest(ROOT, "candidate"))
        state = self.command("shadow")
        time.sleep(2.05)  # Let the prior boot lease expire before this bounded workload.
        for index in range(20):
            response = self.predict(f"shadow-{index}")
            assert response.status_code == 200, response.text
            assert response.json()["release_id"] == state["stable"]
        self.wait_pass()

    def canary(self):
        self.shadow()
        state = self.command("canary")
        time.sleep(2.05)
        return state

    def restart(self, role):
        record = self.info["processes"][role]
        kill_record(record)
        deadline = time.monotonic() + 5
        while LAB.is_owned_process(record) and time.monotonic() < deadline:
            time.sleep(0.05)
        component = "predictor" if role in ("stable", "candidate") else role
        environment = {
            **os.environ,
            "MDCP_DELIVERY_ROOT": str(ROOT),
            "MDCP_DELIVERY_TOKEN": self.token,
            "MDCP_DELIVERY_DSN": (LAB.RUNTIME / "app-dsn.txt").read_text(),
            "MDCP_DELIVERY_SCHEMA": self.info["schema"],
            "MDCP_DELIVERY_ROLE": role,
            "MDCP_DELIVERY_CONTROL_URL": LAB.service_url(self.base),
            "MDCP_DELIVERY_STABLE_URL": LAB.service_url(self.base + 1),
            "MDCP_DELIVERY_CANDIDATE_URL": LAB.service_url(self.base + 2),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        with (self.run / f"{role}-restart.log").open("ab") as output:
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "scripts/delivery-service.py"),
                    component,
                    "--port",
                    str(record["port"]),
                ],
                env=environment,
                cwd=ROOT,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        self.children.append(child)
        self.info["processes"][role] = {
            "pid": child.pid,
            "port": record["port"],
            "identity": LAB.process_identity(child.pid),
        }
        LAB.save(LAB.RUNTIME / "active.json", self.info)
        for _ in range(100):
            try:
                if (
                    self.http.get(LAB.service_url(record["port"]) + "/health/ready").status_code
                    == 200
                ):
                    self.record("restart_ready", role=role)
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise AssertionError(f"{role} restart not ready")

    @contextmanager
    def injected_backend(self, mode):
        record = self.info["processes"]["candidate"]
        kill_record(record)
        deadline = time.monotonic() + 5
        while LAB.is_owned_process(record) and time.monotonic() < deadline:
            time.sleep(0.05)
        events = self.run / f"injected-{mode}.jsonl"
        with (self.run / f"injected-{mode}.log").open("ab") as output:
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "tests/delivery/fault_backend.py"),
                    "--port",
                    str(record["port"]),
                    "--mode",
                    mode,
                    "--events",
                    str(events),
                ],
                cwd=ROOT,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        try:
            for _ in range(50):
                try:
                    if self.http.get(LAB.service_url(record["port"])).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("injected backend did not start")
            self.record("injected_fault", mode=mode, pid=child.pid)
            yield events
        finally:
            child.terminate()
            child.wait(timeout=10)

    def read_durable(self):
        import psycopg
        from psycopg import sql
        from psycopg.rows import dict_row

        with psycopg.connect(
            (LAB.RUNTIME / "app-dsn.txt").read_text(), row_factory=dict_row
        ) as connection:
            connection.execute(
                sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(self.info["schema"]))
            )
            rows = connection.execute(
                "SELECT body,outcome,observation_id,admitted_at::text,terminal_at::text "
                "FROM admissions "
                "ORDER BY admitted_at,event_id"
            ).fetchall()
            audit = connection.execute(
                "SELECT id,at::text,action,detail FROM audit ORDER BY id"
            ).fetchall()
            state = connection.execute("SELECT body FROM deployment WHERE id=1").fetchone()["body"]
        return {"admissions": rows, "audit": audit, "state": state}

    def export_durable(self):
        evidence = self.read_durable()
        rows = evidence["admissions"]
        LAB.save(self.run / "durable-evidence.json", evidence)
        outcomes = {}
        for row in rows:
            outcome = row["outcome"]["outcome"] if row["outcome"] else "unknown_or_dropped"
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        return {
            "evidence_class": "synthetic_test",
            "events": len(self.records),
            "client_offered": sum(row["event"] == "offered" for row in self.records),
            "client_terminal": sum(row["event"] == "client_terminal" for row in self.records),
            "durable_admissions_including_shadow_drops": len(rows),
            "durable_terminal": sum(row["outcome"] is not None for row in rows),
            "outcomes": outcomes,
            "limits": [
                "Sent count is not inferred from admission alone.",
                "Unknown/pending records are not counted as success.",
                "Synthetic fixture evidence is not model quality or production proof.",
            ],
        }

    def close(self):
        errors, failures = [], []
        summary = {"evidence_class": "synthetic_test"}
        try:
            self.record("final_state", state=self.state())
        except Exception as exc:
            errors.append({"stage": "final_http_state", "error": type(exc).__name__})
        finally:
            self.http.close()
        try:
            summary["stopped"] = LAB.stop(keep_db=True)
        except Exception as exc:
            errors.append({"stage": "stop", "error": type(exc).__name__})
            failures.append(exc)
        try:
            summary.update(self.export_durable())
        except Exception as exc:
            errors.append({"stage": "durable_export", "error": type(exc).__name__})
            failures.append(exc)
        end_snapshot = LAB.source_snapshot()
        unchanged = end_snapshot == self.info["source_snapshot"]
        summary.update(
            cleanup_errors=errors,
            source_unchanged=unchanged,
            source_start=self.info["source_snapshot"],
            source_end=end_snapshot,
        )
        LAB.save(self.run / "summary.json", summary)
        if not unchanged:
            failures.append(AssertionError("source changed during integration run"))
        if failures:
            raise ExceptionGroup("lab cleanup/export failures; raw evidence preserved", failures)
