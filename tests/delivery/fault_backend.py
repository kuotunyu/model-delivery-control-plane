"""Explicit test-only injected HTTP errors/delays, never part of serving identity."""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--mode", choices=["http_error", "timeout", "slow_success"], required=True)
    parser.add_argument("--events", type=Path, required=True)
    args = parser.parse_args()
    runtime = None
    if args.mode == "slow_success":
        from mdcp.delivery.manifest import build_manifest
        from mdcp.predictor.runtime import OnnxPredictor

        root = Path(__file__).resolve().parents[2]
        manifest = build_manifest(root, "candidate")
        runtime = OnnxPredictor(
            onnx_path=root / "tests/fixtures/artifacts/candidate/model.onnx",
            expected_sha256=manifest["artifact_sha256"],
            release_id=manifest["release_id"],
            route_revision=1,
        )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            with args.events.open("a", encoding="utf-8") as output:
                output.write(
                    json.dumps({"at": time.monotonic(), "request": json.loads(raw)}) + "\n"
                )
            if args.mode == "timeout":
                time.sleep(3)
            if args.mode == "slow_success":
                from mdcp.contracts.workload import BikeRequest

                time.sleep(0.5)
                request = BikeRequest.model_validate_json(raw)
                response = {
                    "request_id": request.request_id,
                    "release_id": runtime.release_id,
                    "prediction": runtime.predict(request),
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
                return
            self.send_response(503)
            self.end_headers()

        def log_message(self, *_args):
            pass

    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
