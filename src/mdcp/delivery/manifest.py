"""Deterministic identities for only the two existing synthetic lab artifacts."""

import hashlib
import json
from pathlib import Path

from mdcp.delivery.contracts import Manifest


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def artifact_path(root: Path, role: str) -> Path:
    if role not in {"stable", "candidate"}:
        raise ValueError("role is not allowlisted")
    return root / "tests/fixtures/artifacts" / role / "model.onnx"


def source_identity(root: Path) -> str:
    paths = sorted((root / "src/mdcp/delivery").glob("*.py"))
    paths += [
        root / name
        for name in (
            "src/mdcp/predictor/runtime.py",
            "src/mdcp/contracts/workload.py",
            "src/mdcp/workload/features.py",
            "src/mdcp/common/digests.py",
            "uv.lock",
        )
    ]
    return digest(
        {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    )


def build_manifest(root: Path, role: str) -> dict:
    root = root.resolve()
    content = artifact_path(root, role).read_bytes()
    body = {
        "schema_version": "mdcp.delivery-manifest.v1",
        "evidence_class": "synthetic_test",
        "role": role,
        "artifact_sha256": hashlib.sha256(content).hexdigest(),
        "request_schema_sha256": hashlib.sha256(
            (root / "schemas/v1/bike-request.schema.json").read_bytes()
        ).hexdigest(),
        "source_sha256": source_identity(root),
    }
    return {**body, "release_id": "sha256:" + digest(body)}


def validate_manifest(root: Path, manifest: dict) -> None:
    parsed = Manifest.model_validate(manifest)
    if parsed.model_dump() != build_manifest(root, parsed.role):
        raise ValueError("manifest does not bind current allowlisted artifact/schema/source")
