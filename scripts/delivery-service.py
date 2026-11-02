"""Local-only service host with authenticated, graceful test/lab shutdown."""

import argparse
import importlib
import logging
import os
import secrets

import uvicorn
from fastapi import Header, HTTPException


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("component", choices=["control", "router", "predictor"])
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if os.getenv("MDCP_DELIVERY_DIAGNOSTICS") == "1":
        logger = logging.getLogger("mdcp.delivery")
        logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
        logger.propagate = False
    app = importlib.import_module(f"mdcp.delivery.{args.component}").app
    config = uvicorn.Config(
        app, host="127.0.0.1", port=args.port, access_log=False, timeout_graceful_shutdown=10
    )
    server = uvicorn.Server(config)

    @app.post("/_local/stop", include_in_schema=False)
    def stop(x_mdcp_token: str = Header(default="")):
        if not secrets.compare_digest(x_mdcp_token, os.environ["MDCP_DELIVERY_TOKEN"]):
            raise HTTPException(status_code=403)
        server.should_exit = True
        return {"stopping": True}

    server.run()


if __name__ == "__main__":
    main()
