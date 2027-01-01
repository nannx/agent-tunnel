"""Entry point for the 24/7 Edge Staging Gateway (`python -m gateway`)."""

from __future__ import annotations

import logging

import uvicorn

from gateway.app import create_gateway_app
from gateway.config import GatewayConfig


def main() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(levelname)s %(name)s: %(message)s",
        )
    cfg = GatewayConfig.from_env()
    uvicorn.run(create_gateway_app(cfg), host=cfg.bind_host, port=cfg.bind_port)


if __name__ == "__main__":
    main()
