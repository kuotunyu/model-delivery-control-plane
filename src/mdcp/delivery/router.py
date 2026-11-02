"""Single-process fail-closed router with durable admissions and bounded shadow work."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mdcp.contracts.workload import BikeRequest, ReleaseId, RequestId
from mdcp.delivery.contracts import Manifest
from mdcp.delivery.manifest import digest

logger = logging.getLogger(__name__)


class BackendResponse(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: RequestId
    release_id: ReleaseId
    prediction: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class AdmissionAcknowledgement(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    event_id: str


class OutcomeAcknowledgement(BaseModel):
    # Control additionally returns its current state; only the event binding is consumed here.
    model_config = ConfigDict(extra='allow', strict=True)
    event_id: str


class Route(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: Annotated[int, Field(gt=0)]
    phase: Literal['PRODUCTION', 'SUBMITTED', 'SHADOW', 'CANARY', 'PAUSED', 'ROLLED_BACK']
    stable: ReleaseId
    candidate: ReleaseId | None
    candidate_percent: Literal[0, 10]
    shadow: bool
    lease_seconds: Annotated[float, Field(gt=0, le=2)]


def create_app(control_url: str, stable_url: str, candidate_url: str, token: str) -> FastAPI:
    if not token:
        raise ValueError('a nonempty internal token is required')
    for url in (control_url, stable_url, candidate_url):
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
            raise ValueError('internal endpoints must be fixed HTTP origins')
        if parsed.hostname != 'localhost':
            try:
                local = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                local = False
            if not local:
                raise ValueError('M1 internal endpoints must use loopback IPs or localhost')
    control_url = control_url.rstrip('/')
    endpoints = {'stable': stable_url.rstrip('/'), 'candidate': candidate_url.rstrip('/')}
    lease = None
    deadline = 0.0
    lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()
    shadow_limit = 4
    closing = False
    debug_http = os.environ.get('MDCP_DELIVERY_HTTP_DEBUG') == '1'

    @asynccontextmanager
    async def lifespan(application):
        nonlocal closing
        async with httpx.AsyncClient(timeout=1.0, follow_redirects=False,
                                     headers={'X-MDCP-Token': token}, trust_env=False) as http:
            application.state.http = http
            yield
            closing = True
            if tasks:
                await asyncio.gather(*tuple(tasks), return_exceptions=True)

    application = FastAPI(lifespan=lifespan)

    def invalidate():
        nonlocal deadline, lease
        deadline = 0.0
        lease = None

    async def exchange(path, payload=None):
        started = time.monotonic()
        try:
            if payload is None:
                operation = application.state.http.get(control_url + path)
            else:
                operation = application.state.http.post(control_url + path, json=payload)
            response = await asyncio.wait_for(operation, timeout=1.0)
            response.raise_for_status()
            result = response.json()
            if debug_http:
                logger.debug('control_exchange_success path=%s elapsed_ms=%.3f',
                             path, (time.monotonic() - started) * 1000)
            return result
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            logger.warning('control_exchange_failure path=%s elapsed_ms=%.3f exception=%s',
                           path, (time.monotonic() - started) * 1000, type(exc).__name__)
            invalidate()
            raise HTTPException(503, 'control or durable telemetry unavailable') from exc

    async def acknowledge(path, payload, schema):
        result = await exchange(path, payload)
        try:
            acknowledgement = schema.model_validate(result)
            if acknowledgement.event_id != payload['event_id']:
                raise ValueError('durable acknowledgement identity mismatch')
        except ValueError as exc:
            invalidate()
            raise HTTPException(503, 'durable acknowledgement invalid') from exc

    async def route():
        nonlocal lease, deadline
        async with lock:
            # Reserve the complete admission exchange budget plus scheduling margin.
            if lease is not None and deadline - time.monotonic() > 1.05:
                return lease
            started = time.monotonic()
            try:
                value = Route.model_validate(await exchange('/v1/route'))
                state = await exchange('/v1/state')
                if type(state['revision']) is not int or state['revision'] != value.revision:
                    raise ValueError('route and registry snapshot revisions differ')
                registry = state['registry']
                mapping = {}
                for release_id in (value.stable, value.candidate):
                    if release_id is None:
                        continue
                    manifest = Manifest.model_validate(registry[release_id]).model_dump()
                    identity = manifest.pop('release_id')
                    if identity != release_id or 'sha256:' + digest(manifest) != identity:
                        raise ValueError('unregistered route identity')
                    mapping[release_id] = endpoints[manifest['role']]
                if value.shadow != (value.phase == 'SHADOW'):
                    raise ValueError('inconsistent shadow route')
                if value.candidate_percent != (10 if value.phase == 'CANARY' else 0):
                    raise ValueError('inconsistent canary route')
                if (value.shadow or value.candidate_percent) and value.candidate is None:
                    raise ValueError('missing candidate')
                expires = started + min(2.0, value.lease_seconds)
                if expires - time.monotonic() <= 1.05:
                    raise ValueError('lease has insufficient admission budget after fetch')
                deadline = expires
                lease = (value, mapping, expires)
                return lease
            except (KeyError, TypeError, ValueError, ValidationError) as exc:
                invalidate()
                raise HTTPException(503, 'routing evidence invalid or expired') from exc

    async def admit(request, current, release_id, kind, expires):
        if closing or time.monotonic() >= expires:
            invalidate()
            raise HTTPException(503, 'routing lease expired')
        event_id = str(uuid.uuid4())
        await acknowledge('/v1/admissions', {
            'event_id': event_id, 'request_id': request.request_id,
            'revision': current.revision, 'release_id': release_id, 'kind': kind},
            AdmissionAcknowledgement)
        return event_id

    async def dispatch(request, current, mapping, expires, release_id, kind):
        event_id = await admit(request, current, release_id, kind, expires)
        started = time.monotonic()
        outcome = 'success'
        body = None
        if time.monotonic() >= expires:
            outcome = 'lease_expired'
            invalidate()
        else:
            try:
                # wait_for also enforces the deadline for custom/in-process HTTP transports.
                response = await asyncio.wait_for(application.state.http.post(
                    mapping[release_id] + '/v1/predict', json=request.model_dump()), timeout=1.0)
                if not response.is_success:
                    outcome = 'http_error'
                else:
                    try:
                        raw = response.json()
                        body = BackendResponse.model_validate(raw)
                        if (body.release_id != release_id
                                or raw['request_id'] != request.request_id):
                            raise ValueError('backend identity mismatch')
                    except (ValueError, ValidationError):
                        outcome = 'invalid_response'
            except (httpx.TimeoutException, TimeoutError):
                outcome = 'timeout'
            except httpx.HTTPError:
                outcome = 'transport_error'
        await acknowledge('/v1/outcomes', {'event_id': event_id, 'outcome': outcome,
                          'latency_ms': (time.monotonic() - started) * 1000},
                          OutcomeAcknowledgement)
        if outcome != 'success':
            invalidate()
            status = 503 if outcome == 'lease_expired' else 504 if outcome == 'timeout' else 502
            raise HTTPException(status, outcome)
        return {**body.model_dump(), 'route_revision': current.revision}

    async def shadow(request, current, mapping, expires):
        # exchange invalidates the lease; pending events remain incomplete evidence.
        with suppress(HTTPException):
            await dispatch(request, current, mapping, expires, current.candidate, 'shadow')

    @application.get('/health/ready')
    async def ready():
        current, _, _ = await route()
        return {'ready': True, 'route_revision': current.revision}

    @application.post('/v1/predict')
    async def predict(request: BikeRequest):
        current, mapping, expires = await route()
        bucket = int(hashlib.sha256(request.request_id.encode()).hexdigest(), 16) % 100
        selected = (current.candidate if bucket < current.candidate_percent else current.stable)
        kind = 'candidate' if selected == current.candidate else 'stable'
        if current.shadow:
            if len(tasks) >= shadow_limit:
                await admit(request, current, current.candidate, 'shadow_dropped', expires)
            else:
                task = asyncio.create_task(shadow(request, current, mapping, expires))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        return await dispatch(request, current, mapping, expires, selected, kind)

    return application


if os.environ.get('MDCP_DELIVERY_CONTROL_URL') and os.environ.get('MDCP_DELIVERY_TOKEN'):
    app = create_app(os.environ['MDCP_DELIVERY_CONTROL_URL'],
                     os.environ['MDCP_DELIVERY_STABLE_URL'],
                     os.environ['MDCP_DELIVERY_CANDIDATE_URL'], os.environ['MDCP_DELIVERY_TOKEN'])
