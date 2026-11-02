import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = json.loads((ROOT / 'tests/fixtures/workload/single-row.json').read_text())


@pytest.mark.parametrize('role, expected, hour_delta', [
    ('stable', 13.6816, 3.0), ('candidate', 14.31344, 2.7),
])
def test_predictor_real_cpu_identity_and_auth(role, expected, hour_delta):
    from mdcp.delivery.predictor import create_app

    with TestClient(create_app(ROOT, role, 'secret')) as client:
        ready = client.get('/health/ready').json()
        assert ready['role'] == role
        assert ready['evidence_class'] == 'synthetic_test'
        assert client.post('/v1/predict', json=PAYLOAD).status_code == 401
        response = client.post('/v1/predict', json=PAYLOAD,
                               headers={'X-MDCP-Token': 'secret'})
        assert response.status_code == 200
        body = response.json()
        assert body['release_id'] == ready['release_id']
        assert body['request_id'] == 'review-row-1'
        # Fixed fixture's linear coefficients give these hand-calculated values.
        assert body['prediction'] == pytest.approx(expected, abs=1e-5)
        changed = client.post('/v1/predict', json={**PAYLOAD, 'hr': 1},
                              headers={'X-MDCP-Token': 'secret'}).json()
        assert changed['prediction'] - body['prediction'] == pytest.approx(hour_delta, abs=1e-5)
        assert set(body) == {'release_id', 'request_id', 'prediction'}
        assert client.post('/v1/predict', json={**PAYLOAD, 'extra': 1},
                           headers={'X-MDCP-Token': 'secret'}).status_code == 422


def test_predictor_only_accepts_registered_role():
    from mdcp.delivery.predictor import create_app

    with pytest.raises(ValueError):
        create_app(ROOT, 'arbitrary', 'secret')
