# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Dispatcher entrypoint.

"""Dispatcher entrypoint.

``python -m elpio.dispatcher.main`` runs the loop from the ELPIO_* env the
ElpioTask reconciler sets. ``... main tick`` does a one-shot dispatch (a POST to
the handler), which the scheduled-dispatch CronJob invokes.
"""

from __future__ import annotations

import os
import signal
import sys
from typing import List, Optional

from elpio.dispatcher.core import Dispatcher, Poster, httpx_poster


def build_from_env() -> Dispatcher:
    broker_type = os.getenv("ELPIO_BROKER_TYPE", "nats")
    address = os.getenv("ELPIO_BROKER_ADDRESS", "")
    queue = os.getenv("ELPIO_QUEUE", "")
    handler = os.getenv("ELPIO_HANDLER_URL", "")
    max_attempts = int(os.getenv("ELPIO_MAX_ATTEMPTS", "3"))
    rate_raw = os.getenv("ELPIO_RATE_LIMIT")
    rate = int(rate_raw) if rate_raw else None

    from elpio.dispatcher.brokers import (
        credentials_from_env,
        make_broker,
        tls_from_env,
    )

    broker = make_broker(
        broker_type,
        address,
        queue,
        dlq=os.getenv("ELPIO_DLQ"),
        creds=credentials_from_env(),
        tls=tls_from_env(),
    )
    return Dispatcher(broker, handler, max_attempts=max_attempts, rate_limit=rate)


def tick(poster: Optional[Poster] = None) -> int:
    """One-shot scheduled dispatch: POST a tick to the handler."""
    poster = poster or httpx_poster()
    return poster(os.getenv("ELPIO_HANDLER_URL", ""), {"event": "tick"})


def main(argv: Optional[List[str]] = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "tick":
        tick()
        return
    dispatcher = build_from_env()
    # Kubernetes sends SIGTERM on a scale down: finish the message, then close.
    signal.signal(signal.SIGTERM, lambda signum, frame: dispatcher.stop())
    try:
        dispatcher.run()
    finally:
        dispatcher.close()


if __name__ == "__main__":  # pragma: no cover
    main()
