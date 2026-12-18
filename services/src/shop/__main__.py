"""Entry point: ``python -m shop orders`` or ``python -m shop payments``."""

from __future__ import annotations

import argparse
import os

import uvicorn

from shop import telemetry

SERVICES = ("orders", "payments")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="shop")
    parser.add_argument("service", choices=SERVICES)
    args = parser.parse_args(argv)

    tel = telemetry.configure(args.service)
    if args.service == "orders":
        from shop.orders.app import build_from_env
    else:
        from shop.payments.app import build_from_env

    app = build_from_env()
    telemetry.instrument_app(app)
    try:
        uvicorn.run(
            app,
            host=os.environ.get("HOST", "0.0.0.0"),  # noqa: S104 - container listens on all interfaces
            port=int(os.environ.get("PORT", "8080")),
            log_config=None,  # keep our JSON handlers on the root logger
            access_log=False,
            timeout_graceful_shutdown=10,
        )
    finally:
        tel.shutdown()


if __name__ == "__main__":
    main()
