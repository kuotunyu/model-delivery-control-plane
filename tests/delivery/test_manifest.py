from copy import deepcopy
from pathlib import Path
from shutil import copytree

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_manifest_is_bound_to_allowlisted_artifact_schema_and_source():
    from mdcp.delivery.manifest import build_manifest, validate_manifest

    manifest = build_manifest(ROOT, "candidate")
    validate_manifest(ROOT, manifest)
    assert manifest["evidence_class"] == "synthetic_test"
    assert manifest["release_id"] != build_manifest(ROOT, "stable")["release_id"]
    for field in ("artifact_sha256", "request_schema_sha256", "source_sha256", "role"):
        tampered = deepcopy(manifest)
        tampered[field] = "bad"
        with pytest.raises(ValueError):
            validate_manifest(ROOT, tampered)


def test_manifest_rejects_extra_destinations():
    from mdcp.delivery.manifest import build_manifest, validate_manifest

    manifest = build_manifest(ROOT, "stable")
    with pytest.raises(ValueError):
        validate_manifest(ROOT, {**manifest, "url": "http://untrusted"})
    with pytest.raises(ValueError):
        build_manifest(ROOT, "../../private")


@pytest.mark.parametrize(
    "relative",
    [
        "tests/fixtures/artifacts/candidate/model.onnx",
        "schemas/v1/bike-request.schema.json",
        "src/mdcp/predictor/runtime.py",
    ],
)
def test_manifest_detects_actual_file_tampering(tmp_path, relative):
    from shutil import copy2

    from mdcp.delivery.manifest import build_manifest, validate_manifest

    for name in ("src", "schemas", "tests/fixtures/artifacts"):
        copytree(ROOT / name, tmp_path / name)
    copy2(ROOT / "uv.lock", tmp_path / "uv.lock")
    manifest = build_manifest(tmp_path, "candidate")
    assert manifest == build_manifest(ROOT, "candidate")
    path = tmp_path / relative
    path.write_bytes(path.read_bytes() + b"\nchanged")
    with pytest.raises(ValueError):
        validate_manifest(tmp_path, manifest)


@pytest.mark.parametrize("replacement", ["not_onnx", "opposite_role"])
@pytest.mark.parametrize("role", ["stable", "candidate"])
def test_recomputed_manifest_cannot_authorize_changed_or_cross_role_artifact(
    tmp_path, role, replacement
):
    from shutil import copy2

    from mdcp.delivery.manifest import build_manifest

    for name in ("src", "schemas", "tests/fixtures/artifacts"):
        copytree(ROOT / name, tmp_path / name)
    copy2(ROOT / "uv.lock", tmp_path / "uv.lock")
    target = tmp_path / "tests/fixtures/artifacts" / role / "model.onnx"
    other_role = "stable" if role == "candidate" else "candidate"
    content = (ROOT / "tests/fixtures/artifacts" / other_role / "model.onnx").read_bytes()
    target.write_bytes(b"not ONNX" if replacement == "not_onnx" else content)
    with pytest.raises(ValueError, match="allowlisted.*artifact"):
        build_manifest(tmp_path, role)
