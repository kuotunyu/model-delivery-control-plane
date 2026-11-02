"""Owned local processes + persistent PostgreSQL. No remote deployment support."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime" / "delivery"
CONTAINER = "mdcp-delivery-m1-db"
VOLUME = "mdcp-delivery-m1-db"
OWNER = "local-delivery-m1"
DB_PORT = 55437
IMAGE = (
    "postgres:16.10-bookworm@sha256:"
    "38471f330eb885e04de130b768d6db4e10469e2311879c7e5c699f6d2d8a1c74"
)


def service_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def source_snapshot() -> dict:
    paths = list((ROOT / "src/mdcp/delivery").glob("*.py"))
    paths += list((ROOT / "scripts").glob("delivery-*.py"))
    paths += list((ROOT / "tests/delivery").glob("*.py"))
    paths += [ROOT / "uv.lock", ROOT / "pyproject.toml"]
    paths += [
        ROOT / name
        for name in (
            "src/mdcp/predictor/runtime.py",
            "src/mdcp/contracts/workload.py",
            "src/mdcp/workload/features.py",
            "src/mdcp/common/digests.py",
            "schemas/v1/bike-request.schema.json",
        )
    ]
    paths += list((ROOT / "tests/fixtures/artifacts").glob("*/model.onnx"))
    return {
        path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
    }


def validate_schema(schema: str) -> str:
    if not re.fullmatch(r"mdcp_[a-z0-9_]{1,48}", schema):
        raise ValueError("schema must be an mdcp_ prefixed SQL identifier")
    return schema


def require_free_port(port: int) -> None:
    with socket.socket() as probe:
        if os.name == "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RuntimeError(f"local port {port} is occupied") from exc


def process_identity(pid: int) -> str | None:
    """Birth timestamp, not PID alone; a stopped/recycled PID is never owned."""
    if os.name != "nt":
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return None
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        if exit_code.value != 259:  # STILL_ACTIVE
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return None
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def is_owned_process(record: dict) -> bool:
    return (
        record.get("identity") is not None and process_identity(record["pid"]) == record["identity"]
    )


def save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def docker(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, timeout=120, check=False
    )


def database_ready() -> str:
    """Provision only this named/labelled lab; never adopt an unrelated container."""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    result = docker("inspect", CONTAINER)
    if result.returncode == 0:
        record = json.loads(result.stdout)[0]
        if record["Config"].get("Labels", {}).get("mdcp.owner") != OWNER:
            raise RuntimeError("database container ownership mismatch")
        if not (RUNTIME / "app-dsn.txt").exists():
            raise RuntimeError("existing database has no retained local credentials")
        if not record["State"]["Running"]:
            resumed = docker("start", CONTAINER)
            if resumed.returncode:
                raise RuntimeError("cannot restart owned PostgreSQL; inspect Docker state")
    else:
        require_free_port(DB_PORT)
        if docker("volume", "inspect", VOLUME).returncode == 0:
            raise RuntimeError("orphan retained database volume; explicit recovery required")
        admin_password = secrets.token_hex(32)
        (RUNTIME / "postgres.env").write_text(
            f"POSTGRES_PASSWORD={admin_password}\nPOSTGRES_DB=mdcp_delivery\n", encoding="ascii"
        )
        (RUNTIME / "test-dsn.txt").write_text(
            f"postgresql://postgres:{admin_password}@127.0.0.1:{DB_PORT}/mdcp_delivery",
            encoding="ascii",
        )
        started = docker(
            "run",
            "-d",
            "--name",
            CONTAINER,
            "--label",
            f"mdcp.owner={OWNER}",
            "--publish",
            f"127.0.0.1:{DB_PORT}:5432",
            "--env-file",
            str(RUNTIME / "postgres.env"),
            "--mount",
            f"type=volume,source={VOLUME},target=/var/lib/postgresql/data",
            "--memory",
            "512m",
            "--cpus",
            "2",
            IMAGE,
        )
        if started.returncode:
            raise RuntimeError("PostgreSQL start failed; retained credentials and volume untouched")
    admin = (RUNTIME / "test-dsn.txt").read_text(encoding="ascii")
    for _ in range(60):
        try:
            with psycopg.connect(admin, connect_timeout=2, autocommit=True) as connection:
                if not (RUNTIME / "app-dsn.txt").exists():
                    password = secrets.token_hex(32)
                    connection.execute(
                        sql.SQL(
                            "CREATE ROLE mdcp_app LOGIN PASSWORD {} "
                            "NOSUPERUSER NOCREATEDB NOCREATEROLE"
                        ).format(sql.Literal(password))
                    )
                    connection.execute(
                        "GRANT CONNECT, CREATE ON DATABASE mdcp_delivery TO mdcp_app"
                    )
                    connection.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    (RUNTIME / "app-dsn.txt").write_text(
                        f"postgresql://mdcp_app:{password}@127.0.0.1:{DB_PORT}/mdcp_delivery",
                        encoding="ascii",
                    )
                return (RUNTIME / "app-dsn.txt").read_text(encoding="ascii")
        except psycopg.OperationalError:
            time.sleep(0.25)
    raise RuntimeError("owned PostgreSQL not ready within bounded startup")


def read_state() -> dict:
    path = RUNTIME / "active.json"
    if not path.exists():
        raise RuntimeError("no local lab state; run start first")
    return json.loads(path.read_text(encoding="utf-8"))


def start(schema: str | None = None, base_port: int = 55440) -> dict:
    previous = read_state() if (RUNTIME / "active.json").exists() else None
    if previous and any(is_owned_process(item) for item in previous["processes"].values()):
        raise RuntimeError("a local lab is still active; inspect status before starting")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4)
    schema = validate_schema(schema or "mdcp_" + stamp.lower().replace("-", "_"))
    for port in range(base_port, base_port + 4):
        require_free_port(port)
    dsn = database_ready()
    run_path = RUNTIME / "runs" / stamp
    run_path.mkdir(parents=True)
    token = secrets.token_hex(32)
    (run_path / "token.txt").write_text(token, encoding="ascii")
    environment = {
        **os.environ,
        "MDCP_DELIVERY_ROOT": str(ROOT),
        "MDCP_DELIVERY_TOKEN": token,
        "MDCP_DELIVERY_DSN": dsn,
        "MDCP_DELIVERY_SCHEMA": schema,
        "MDCP_DELIVERY_CONTROL_URL": service_url(base_port),
        "MDCP_DELIVERY_STABLE_URL": service_url(base_port + 1),
        "MDCP_DELIVERY_CANDIDATE_URL": service_url(base_port + 2),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    state = {
        "owner": OWNER,
        "run_path": str(run_path),
        "schema": schema,
        "base_port": base_port,
        "processes": {},
        "status": "starting",
        "started_at": datetime.now(UTC).isoformat(),
        "source_snapshot": source_snapshot(),
    }
    save(RUNTIME / "active.json", state)
    for role, component, port in [
        ("stable", "predictor", base_port + 1),
        ("candidate", "predictor", base_port + 2),
        ("control", "control", base_port),
        ("router", "router", base_port + 3),
    ]:
        with (run_path / f"{role}.log").open("ab") as output:
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "scripts/delivery-service.py"),
                    component,
                    "--port",
                    str(port),
                ],
                cwd=ROOT,
                env={**environment, "MDCP_DELIVERY_ROLE": role},
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        state["processes"][role] = {
            "pid": child.pid,
            "identity": process_identity(child.pid),
            "port": port,
        }
        save(RUNTIME / "active.json", state)
        save(run_path / "processes.json", state)
        deadline = time.monotonic() + 30
        with httpx.Client(timeout=2, trust_env=False) as client:
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise RuntimeError(f"{role} exited; see {run_path / (role + '.log')}")
                try:
                    response = client.get(service_url(port) + "/health/ready")
                    if response.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError(f"{role} not ready; process retained for diagnosis")
    state["status"] = "running"
    save(RUNTIME / "active.json", state)
    save(run_path / "processes.json", state)
    return state


def stop(*, keep_db: bool = False) -> dict:
    state = read_state()
    if state.get("owner") != OWNER:
        raise RuntimeError("local state ownership mismatch")
    token = (Path(state["run_path"]) / "token.txt").read_text(encoding="ascii")
    outcomes = {}
    for role in ["router", "control", "candidate", "stable"]:
        record = state["processes"].get(role)
        if not record or not is_owned_process(record):
            outcomes[role] = "not_active_with_recorded_identity"
            continue
        try:
            with httpx.Client(timeout=5, trust_env=False) as client:
                response = client.post(
                    service_url(record["port"]) + "/_local/stop",
                    headers={"X-MDCP-Token": token},
                )
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"cannot gracefully stop {role}; no forced kill attempted") from exc
        deadline = time.monotonic() + 15
        while is_owned_process(record) and time.monotonic() < deadline:
            time.sleep(0.1)
        if is_owned_process(record):
            raise RuntimeError(f"{role} has not drained; preserved for diagnosis")
        outcomes[role] = "gracefully_stopped"
    if not keep_db:
        inspected = docker("inspect", CONTAINER)
        if inspected.returncode:
            raise RuntimeError("cannot inspect owned database before stop")
        info = json.loads(inspected.stdout)[0]
        if info["Config"].get("Labels", {}).get("mdcp.owner") != OWNER:
            raise RuntimeError("database ownership mismatch")
        result = docker("stop", "--time", "30", CONTAINER)
        if result.returncode:
            raise RuntimeError("owned database stop failed")
    state.update(status="stopped", stop_outcomes=outcomes, database_running=keep_db)
    save(RUNTIME / "active.json", state)
    save(Path(state["run_path"]) / "processes.json", state)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "status", "stop", "demo"])
    parser.add_argument("--schema")
    parser.add_argument("--base-port", type=int, default=55440)
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args()
    if args.action == "start":
        result = start(args.schema, args.base_port)
    elif args.action == "stop":
        result = stop(keep_db=args.keep_db)
    elif args.action == "demo":
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "-q",
                "tests/delivery/test_e2e.py",
            ],
            cwd=ROOT,
            env={**os.environ, "MDCP_DELIVERY_E2E": "1", "PYTHONIOENCODING": "utf-8"},
            check=False,
        )
        raise SystemExit(result.returncode)
    else:
        result = read_state()
        result["live"] = {
            name: is_owned_process(item) for name, item in result["processes"].items()
        }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
