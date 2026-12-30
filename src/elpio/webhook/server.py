# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: FastAPI wrapper around the admission policy.

"""FastAPI wrapper around the admission policy.

The MutatingWebhookConfiguration POSTs AdmissionReviews to ``/mutate``; the
allowed-registry list comes from ``ELPIO_ALLOWED_REGISTRIES`` (comma-separated,
empty = allow all). Two opt-in checks are toggled by env vars, both off by
default: ``ELPIO_BAN_LATEST`` (reject mutable ``:latest`` tags) and
``ELPIO_REQUIRE_REQUESTS`` (reject services missing CPU/memory requests). Run
with: ``uvicorn elpio.webhook.server:app``.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List

from fastapi import FastAPI, Request

from elpio.tenant import platform_namespaces
from elpio.webhook.policy import review

logger = logging.getLogger(__name__)


def _allowed_registries() -> List[str]:
    raw = os.getenv("ELPIO_ALLOWED_REGISTRIES", "").strip()
    return [r.strip() for r in raw.split(",") if r.strip()]


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    # A list that was lost lets every image in without any other sign.
    if not _allowed_registries():
        logger.warning("ELPIO_ALLOWED_REGISTRIES is empty: images from every registry are accepted")
    yield


app = FastAPI(title="elpio-admission", lifespan=_lifespan)


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


@app.get("/healthz")
def healthz() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/mutate")
async def mutate(request: Request) -> Dict[str, Any]:
    body = await request.json()
    return review(
        body,
        allowed_registries=_allowed_registries() or None,
        ban_latest=_env_flag("ELPIO_BAN_LATEST"),
        require_requests=_env_flag("ELPIO_REQUIRE_REQUESTS"),
        reserved=platform_namespaces(),
    )


# Validation shares the same policy (mutating webhooks may also deny).
app.add_api_route("/validate", mutate, methods=["POST"])
