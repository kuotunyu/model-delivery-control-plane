"""Authenticated internal HTTP control for the single-process local lab."""

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import perf_counter

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

from mdcp.delivery.contracts import Admission, Command, Outcome
from mdcp.delivery.manifest import build_manifest, validate_manifest
from mdcp.delivery.store import Conflict, Store


def create_app(
    dsn: str, token: str, root: Path, window_seconds: float = 10, min_samples: int = 10
) -> FastAPI:
    if not token:
        raise ValueError("internal token required")
    store = Store(
        dsn,
        os.getenv("MDCP_DELIVERY_SCHEMA", "mdcp_delivery"),
        build_manifest(root, "stable"),
        window_seconds,
        min_samples,
    )
    # File IO stays outside transition locks. A restart cannot revive stale bindings.
    for registered in store.state()["registry"].values():
        validate_manifest(root, registered)
    healthy = True

    async def evaluator():
        nonlocal healthy
        while True:
            await asyncio.sleep(0.25)
            try:
                await asyncio.to_thread(store.tick)
                healthy = True
            except psycopg.Error:
                healthy = False

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(evaluator())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan)
    app.state.store = store

    @app.middleware("http")
    async def request_timing(request, call_next):
        started = perf_counter()
        status = 500
        error = "none"
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            if os.getenv("MDCP_DELIVERY_DIAGNOSTICS") == "1":
                path = request.url.path
                if path not in {
                    "/health/ready",
                    "/v1/state",
                    "/v1/route",
                    "/v1/commands",
                    "/v1/admissions",
                    "/v1/outcomes",
                }:
                    path = "<unmatched>"
                logging.getLogger("uvicorn.error").info(
                    "delivery_control path=%s status=%s total_ms=%.3f error=%s",
                    path,
                    status,
                    (perf_counter() - started) * 1000,
                    error,
                )

    def authorize(x_mdcp_token: str = Header(default="")):
        if not hmac.compare_digest(x_mdcp_token, token):
            raise HTTPException(401, "invalid internal token")

    auth = [Depends(authorize)]

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(psycopg.Error)
    async def database_failure(request, exc):
        return JSONResponse(status_code=503, content={"detail": "durable control unavailable"})

    @app.get("/health/ready")
    def ready():
        store.state()
        if not healthy:
            raise HTTPException(503, "evaluator unavailable")
        return {"ready": True}

    @app.get("/v1/state", dependencies=auth)
    def state():
        return store.state()

    @app.get("/v1/route", dependencies=auth)
    def route():
        if not healthy:
            raise HTTPException(503, "evaluator unavailable")
        current = store.state()
        return {
            "revision": current["revision"],
            "phase": current["phase"],
            "stable": current["stable"],
            "candidate": current["candidate"],
            "candidate_percent": 10 if current["phase"] == "CANARY" else 0,
            "shadow": current["phase"] == "SHADOW",
            "lease_seconds": 2.0,
        }

    @app.post("/v1/commands", dependencies=auth)
    def command(payload: Command):
        invalid = None
        if payload.action == "submit" and payload.release is not None:
            try:
                validate_manifest(root, payload.release.model_dump())
            except (ValueError, OSError):
                invalid = "manifest does not match allowlisted current identity"
        status, result = store.command(payload, invalid=invalid)
        return JSONResponse(status_code=status, content=result)

    @app.post("/v1/admissions", dependencies=auth)
    def admission(payload: Admission):
        if not store.admit(payload):
            raise HTTPException(409, "stale or unauthorized admission")
        return {"event_id": payload.event_id}

    @app.post("/v1/outcomes", dependencies=auth)
    def outcome(payload: Outcome):
        return {**store.outcome(payload), "event_id": payload.event_id}

    return app


if os.getenv("MDCP_DELIVERY_DSN"):
    app = create_app(
        os.environ["MDCP_DELIVERY_DSN"],
        os.environ["MDCP_DELIVERY_TOKEN"],
        Path(os.environ["MDCP_DELIVERY_ROOT"]),
        float(os.getenv("MDCP_DELIVERY_WINDOW_SECONDS", "10")),
        int(os.getenv("MDCP_DELIVERY_MIN_SAMPLES", "10")),
    )
