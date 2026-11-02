import asyncio
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = json.loads((ROOT / 'tests/fixtures/workload/single-row.json').read_text())
TOKEN = {'X-MDCP-Token': 'secret'}


def registered_manifest(role):
    body = {'schema_version': 'mdcp.delivery-manifest.v1', 'evidence_class': 'synthetic_test',
            'role': role, 'artifact_sha256': '1' * 64, 'request_schema_sha256': '2' * 64,
            'source_sha256': '3' * 64}
    identity = hashlib.sha256(json.dumps(body, sort_keys=True,
                                       separators=(',', ':')).encode()).hexdigest()
    return {**body, 'release_id': 'sha256:' + identity}


STABLE_MANIFEST = registered_manifest('stable')
CANDIDATE_MANIFEST = registered_manifest('candidate')
STABLE = STABLE_MANIFEST['release_id']
CANDIDATE = CANDIDATE_MANIFEST['release_id']


class Network:
    def __init__(self, phase='PRODUCTION'):
        self.phase = phase
        self.admissions = []
        self.outcomes = []
        self.received = []
        self.refuse = False
        self.telemetry_fail = False
        self.backend_mode = 'success'
        self.route_delay = 0
        self.shadow_gate = None
        self.bad_response = None
        self.bad_registry = False
        self.state_revision = 7
        self.admission_delay = 0
        self.malformed_path = None
        self.malformed_kind = 'stable'
        self.malformed_value = None
        self.event_kinds = {}
        self.route_fetches = 0
        self.on_admission = None

    async def handle(self, request):
        assert request.headers['X-MDCP-Token'] == 'secret'
        path = request.url.path
        payload = json.loads(request.content) if request.content else None
        if request.url.port == 55440:
            if path == '/v1/state':
                return httpx.Response(200, json={'revision': self.state_revision, 'registry': {
                    STABLE: {**STABLE_MANIFEST, 'role': 'unknown' if self.bad_registry
                             else 'stable'},
                    CANDIDATE: CANDIDATE_MANIFEST,
                }})
            if path == '/v1/route':
                self.route_fetches += 1
                await asyncio.sleep(self.route_delay)
                return httpx.Response(200, json={
                    'revision': 7, 'phase': self.phase, 'stable': STABLE,
                    'candidate': CANDIDATE if self.phase != 'PRODUCTION' else None,
                    'candidate_percent': 10 if self.phase == 'CANARY' else 0,
                    'shadow': self.phase == 'SHADOW', 'lease_seconds': 2.0,
                })
            if path == '/v1/admissions':
                self.admissions.append(payload)
                self.event_kinds[payload['event_id']] = payload['kind']
                await asyncio.sleep(self.admission_delay)
                if self.on_admission:
                    self.on_admission()
                if self.malformed_path == path and payload['kind'] == self.malformed_kind:
                    return httpx.Response(200, content=json.dumps(self.malformed_value))
                return httpx.Response(409 if self.refuse else 200,
                                      json={'event_id': payload['event_id']})
            if path == '/v1/outcomes':
                self.outcomes.append(payload)
                if (self.malformed_path == path
                        and self.event_kinds[payload['event_id']] == self.malformed_kind):
                    return httpx.Response(200, content=json.dumps(self.malformed_value))
                return httpx.Response(503 if self.telemetry_fail else 200,
                                      json={'event_id': payload['event_id'],
                                            'revision': 7, 'phase': self.phase})
        role = 'stable' if request.url.port == 55441 else 'candidate'
        self.received.append((role, payload))
        if role == 'candidate' and self.shadow_gate:
            await self.shadow_gate.wait()
        if self.backend_mode == 'timeout':
            raise httpx.ReadTimeout('timeout', request=request)
        if self.backend_mode == 'transport_error':
            raise httpx.ConnectError('gone', request=request)
        if self.backend_mode == 'http_error':
            return httpx.Response(500)
        release = STABLE if role == 'stable' else CANDIDATE
        body = {'request_id': payload['request_id'], 'release_id': release, 'prediction': 12.5}
        return httpx.Response(200, json={**body, **(self.bad_response or {})})


def router_client(monkeypatch, network):
    from mdcp.delivery.router import create_app

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(
        **{**kwargs, 'transport': httpx.MockTransport(network.handle)}))
    return TestClient(create_app('http://127.0.0.1:55440', 'http://127.0.0.1:55441',
                                 'http://127.0.0.1:55442', 'secret'))


def test_router_public_prediction_has_actual_revision(monkeypatch):
    network = Network()
    with router_client(monkeypatch, network) as client:
        response = client.post('/v1/predict', json=PAYLOAD)
        assert response.status_code == 200
        assert response.json()['route_revision'] == 7
        assert response.json()['release_id'] == STABLE
        assert network.admissions[0]['event_id'] == network.outcomes[0]['event_id']


def test_rejected_admission_prevents_backend_send(monkeypatch):
    network = Network()
    network.refuse = True
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.received == []


@pytest.mark.parametrize('mode', ['timeout', 'transport_error', 'http_error'])
def test_terminal_failure_is_reported_without_stable_retry(monkeypatch, mode):
    network = Network('CANARY')
    network.backend_mode = mode
    # Independently checked SHA256('request-11') modulo 100 is 3.
    with router_client(monkeypatch, network) as client:
        response = client.post('/v1/predict', json={**PAYLOAD, 'request_id': 'request-11'})
        assert response.status_code in (502, 504)
        assert len(network.received) == 1
        assert network.received[0][0] == 'candidate'
        assert network.outcomes[0]['outcome'] == mode


def test_expired_fetch_start_lease_never_dispatches(monkeypatch):
    network = Network()
    network.route_delay = 2.05
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.received == []


def test_failed_terminal_telemetry_returns_unavailable(monkeypatch):
    network = Network()
    network.telemetry_fail = True
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.outcomes[0]['outcome'] == 'success'


def test_shadow_saturation_does_not_wait_for_candidate(monkeypatch):
    network = Network('SHADOW')
    with router_client(monkeypatch, network) as client:
        network.shadow_gate = asyncio.Event()
        for index in range(12):
            response = client.post('/v1/predict', json={**PAYLOAD, 'request_id': str(index)})
            assert response.status_code == 200
            assert response.json()['release_id'] == STABLE
        assert any(event['kind'] == 'shadow_dropped' for event in network.admissions)
        assert all(payload == {**PAYLOAD, 'request_id': payload['request_id']}
                   for _, payload in network.received)
        client.portal.call(network.shadow_gate.set)


@pytest.mark.parametrize('bad_response', [
    {'request_id': 'different'}, {'request_id': ' review-row-1 '},
    {'release_id': CANDIDATE}, {'prediction': -1}, {'prediction': '12.5'}, {'extra': 1},
])
def test_backend_contract_failure_is_terminal(monkeypatch, bad_response):
    network = Network()
    network.bad_response = bad_response
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 502
        assert network.outcomes[0]['outcome'] == 'invalid_response'


def test_invalid_registry_prevents_token_forwarding(monkeypatch):
    network = Network()
    network.bad_registry = True
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.received == []


def test_canary_bucket_selection_is_deterministic(monkeypatch):
    network = Network('CANARY')
    with router_client(monkeypatch, network) as client:
        for request_id, release in [('request-11', CANDIDATE), ('request-0', STABLE),
                                    ('request-11', CANDIDATE), ('request-18', CANDIDATE)]:
            response = client.post('/v1/predict', json={**PAYLOAD, 'request_id': request_id})
            assert response.json()['release_id'] == release


def test_inconsistent_route_and_registry_snapshot_fail_closed(monkeypatch):
    network = Network()
    network.state_revision = 8
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.received == []


def test_lease_expiry_after_admission_is_not_transport_failure(monkeypatch):
    import mdcp.delivery.router as router

    now = [100.0]
    monkeypatch.setattr(router, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    network = Network()
    network.on_admission = lambda: now.__setitem__(0, now[0] + 2.05)
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.received == []
        assert network.outcomes[0]['outcome'] == 'lease_expired'


@pytest.mark.parametrize('url', ['http://example.com', 'http://8.8.8.8',
                                 'http://192.168.1.2', 'http://localhost.evil.com'])
def test_router_rejects_non_loopback_token_destinations(url):
    from mdcp.delivery.router import create_app

    with pytest.raises(ValueError):
        create_app('http://127.0.0.1:55440', url, 'http://127.0.0.1:55442', 'secret')


@pytest.mark.parametrize('path', ['/v1/admissions', '/v1/outcomes'])
@pytest.mark.parametrize('malformed', [[], None, {'event_id': 1}, {'event_id': 'other'}])
@pytest.mark.parametrize('kind', ['stable', 'shadow'])
def test_malformed_durable_ack_fails_closed_without_unhandled_task(
        monkeypatch, path, malformed, kind):
    network = Network('SHADOW' if kind == 'shadow' else 'PRODUCTION')
    network.malformed_path = path
    network.malformed_kind = kind
    network.malformed_value = malformed
    unhandled = []
    with router_client(monkeypatch, network) as client:
        async def capture_errors():
            asyncio.get_running_loop().set_exception_handler(
                lambda loop, context: unhandled.append(context))

        client.portal.call(capture_errors)
        response = client.post('/v1/predict', json=PAYLOAD)
        assert response.status_code == (200 if kind == 'shadow' else 503)
        client.portal.call(asyncio.sleep, 0.01)
        assert client.get('/health/ready').status_code == 200
        assert network.route_fetches == 2  # Bad acknowledgement invalidated the cached lease.
        if path == '/v1/admissions':
            assert not any(role == ('candidate' if kind == 'shadow' else 'stable')
                           for role, _ in network.received)
    assert unhandled == []


def test_near_expiry_lease_refreshes_before_legitimate_admission_latency(monkeypatch):
    import mdcp.delivery.router as router

    now = [100.0]
    monkeypatch.setattr(router, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    network = Network()
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 200
        now[0] = 101.9
        network.on_admission = lambda: now.__setitem__(0, now[0] + 0.2)
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 200
        assert network.route_fetches == 2
        assert len(network.received) == 2
        assert [outcome['outcome'] for outcome in network.outcomes] == ['success', 'success']


def test_control_exchange_enforces_total_budget_before_dispatch(monkeypatch):
    network = Network()
    network.admission_delay = 1.1
    with router_client(monkeypatch, network) as client:
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
        assert network.received == []
        assert network.outcomes == []  # No confirmed admission ack; pending remains durable.


def test_control_failure_log_is_safe_and_names_timing_layer(monkeypatch, caplog):
    network = Network()
    network.refuse = True
    with caplog.at_level(logging.WARNING, logger='mdcp.delivery.router'):
        with router_client(monkeypatch, network) as client:
            assert client.post('/v1/predict', json=PAYLOAD).status_code == 503
    records = [record for record in caplog.records
               if record.name == 'mdcp.delivery.router']
    assert len(records) == 1
    assert records[0].getMessage().startswith('control_exchange_failure path=/v1/admissions ')
    assert 'elapsed_ms=' in records[0].getMessage()
    assert 'exception=HTTPStatusError' in records[0].getMessage()
    assert all(secret not in records[0].getMessage()
               for secret in ('secret', PAYLOAD['request_id'], '127.0.0.1', 'http://'))


@pytest.mark.parametrize('enabled', [False, True])
def test_control_success_debug_logging_is_explicit_opt_in(monkeypatch, caplog, enabled):
    if enabled:
        monkeypatch.setenv('MDCP_DELIVERY_HTTP_DEBUG', '1')
    else:
        monkeypatch.delenv('MDCP_DELIVERY_HTTP_DEBUG', raising=False)
    with caplog.at_level(logging.DEBUG, logger='mdcp.delivery.router'):
        with router_client(monkeypatch, Network()) as client:
            assert client.post('/v1/predict', json=PAYLOAD).status_code == 200
    records = [record for record in caplog.records
               if record.name == 'mdcp.delivery.router']
    assert len(records) == (4 if enabled else 0)
    assert all('control_exchange_success path=/v1/' in record.getMessage()
               and 'elapsed_ms=' in record.getMessage() for record in records)
