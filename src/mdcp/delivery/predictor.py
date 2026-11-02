"""Token protected, fixture-only CPU inference in the synthetic lab namespace."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException

from mdcp.contracts.workload import BikeRequest
from mdcp.delivery.manifest import artifact_path, build_manifest
from mdcp.predictor.runtime import OnnxPredictor


def create_app(root: Path, role: str, token: str) -> FastAPI:
    if not token:
        raise ValueError('a nonempty internal token is required')
    manifest = build_manifest(root, role)
    predictor = OnnxPredictor(
        onnx_path=artifact_path(root, role),
        expected_sha256=manifest['artifact_sha256'],
        release_id=manifest['release_id'],
        route_revision=1,
    )
    application = FastAPI()

    def authorize(x_mdcp_token: str = Header(default='')) -> None:
        if not secrets.compare_digest(x_mdcp_token, token):
            raise HTTPException(401, 'unauthorized')

    @application.get('/health/ready')
    def ready() -> dict:
        return {**manifest, 'ready': True}

    @application.post('/v1/predict', dependencies=[Depends(authorize)])
    def predict(request: BikeRequest) -> dict:
        return {'request_id': request.request_id, 'release_id': manifest['release_id'],
                'prediction': predictor.predict(request)}

    return application


if os.environ.get('MDCP_DELIVERY_ROLE') and os.environ.get('MDCP_DELIVERY_TOKEN'):
    app = create_app(Path(os.environ.get('MDCP_DELIVERY_ROOT', '.')),
                     os.environ['MDCP_DELIVERY_ROLE'], os.environ['MDCP_DELIVERY_TOKEN'])
