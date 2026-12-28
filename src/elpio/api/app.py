# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: FastAPI application for the management / fleet tier.

"""FastAPI application for the management / fleet tier.

Endpoints author the same ElpioService CRs the CLI does, across registered
clusters. Every mutating call is authenticated (OIDC bearer token) and authorized
through the ``IdentityProvider`` seam. The app never mutates clusters directly —
it writes CRs the in-cluster operators reconcile.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ValidationError

from elpio.api.gateway import ApplyRefused, CRGateway, FleetRegistry, InMemoryCRGateway, KubeCRGateway
from elpio.models.service import ElpioServiceSpec
from elpio.providers.identity import IdentityProvider, NullIdentityProvider, Principal

logger = logging.getLogger("elpio.api")

# Credential fields that must never appear in a response.
_SENSITIVE = ("token", "ca")


def _redact(record: Dict[str, Any]) -> Dict[str, Any]:
    """A cluster record safe to return: drop the bearer token and CA."""
    return {k: v for k, v in record.items() if k not in _SENSITIVE}


class SecretRef(BaseModel):
    name: str
    namespace: str = "default"
    key: Optional[str] = None  # defaults to "token"/"ca" inside the Secret's data


class ClusterCreate(BaseModel):
    name: str
    # Reach the cluster either by kubeconfig context, or directly by server+token.
    context: Optional[str] = None
    server: Optional[str] = None
    token: Optional[str] = None
    ca: Optional[str] = None
    # Source the bearer token / CA from a Secret instead of inline plaintext. The
    # ref itself carries no secret material, so it is safe to persist and return.
    tokenSecretRef: Optional[SecretRef] = None
    caSecretRef: Optional[SecretRef] = None
    insecure: bool = False  # skip TLS verification (dev only)


class ServiceCreate(BaseModel):
    name: str
    namespace: str = "default"
    spec: Dict[str, Any]


def _default_identity() -> IdentityProvider:
    """Resolve the identity provider, failing closed by default.

    OIDC when ``ELPIO_OIDC_JWKS_URI`` is set. Otherwise the API refuses to start
    unless ``ELPIO_DEV_INSECURE=1`` is set, which selects the allow-everything
    NullIdentityProvider for local development only (with a loud warning).
    """
    jwks = os.getenv("ELPIO_OIDC_JWKS_URI")
    if jwks:
        from elpio.providers.identity import OIDCIdentityProvider

        return OIDCIdentityProvider(
            jwks_uri=jwks,
            issuer=os.getenv("ELPIO_OIDC_ISSUER"),
            audience=os.getenv("ELPIO_OIDC_AUDIENCE"),
        )
    if os.getenv("ELPIO_DEV_INSECURE") in ("1", "true", "True"):
        logger.warning(
            "ELPIO_DEV_INSECURE set: the management API authenticates everyone as "
            "'dev' and authorizes everything. NEVER use this outside local dev."
        )
        return NullIdentityProvider()
    raise RuntimeError(
        "management API needs OIDC: set ELPIO_OIDC_JWKS_URI (and issuer/audience), "
        "or ELPIO_DEV_INSECURE=1 for local development only"
    )


def create_app(
    *,
    identity: Optional[IdentityProvider] = None,
    registry: Optional[FleetRegistry] = None,
    gateway: Optional[CRGateway] = None,
) -> FastAPI:
    identity = identity or _default_identity()
    registry = registry or FleetRegistry()
    gateway = gateway or (
        InMemoryCRGateway()
        if isinstance(identity, NullIdentityProvider)
        else KubeCRGateway(registry)
    )

    app = FastAPI(title="elpio-management-api")

    def principal(authorization: str = Header(default="")) -> Principal:
        token = authorization[7:] if authorization.lower().startswith("bearer ") else authorization
        who = identity.authenticate(token) if token else None
        if who is None:
            raise HTTPException(status_code=401, detail="invalid or missing token")
        return who

    def require(verb: str, resource: str):
        def _dep(who: Principal = Depends(principal)) -> Principal:
            if not identity.authorize(who, verb, resource):
                raise HTTPException(status_code=403, detail="forbidden")
            return who

        return _dep

    @app.get("/healthz")
    def healthz() -> Dict[str, str]:
        return {"status": "ok"}

    @app.get("/clusters")
    def list_clusters(_: Principal = Depends(require("list", "clusters"))) -> List[Dict[str, Any]]:
        return [_redact(r) for r in registry.list()]

    @app.post("/clusters", status_code=201)
    def add_cluster(body: ClusterCreate, _: Principal = Depends(require("create", "clusters"))) -> Dict[str, Any]:
        return _redact(registry.register(body.name, body.model_dump(exclude={"name"})))

    @app.get("/clusters/{cluster}/services")
    def list_services(
        cluster: str,
        namespace: Optional[str] = None,
        _: Principal = Depends(require("list", "elpioservices")),
    ) -> List[Dict[str, Any]]:
        if registry.get(cluster) is None:
            raise HTTPException(status_code=404, detail="unknown cluster")
        return gateway.list_services(cluster, namespace)

    @app.post("/clusters/{cluster}/services", status_code=201)
    def create_service(
        cluster: str,
        body: ServiceCreate,
        _: Principal = Depends(require("create", "elpioservices")),
    ) -> Dict[str, Any]:
        if registry.get(cluster) is None:
            raise HTTPException(status_code=404, detail="unknown cluster")
        # Validate the spec against the CRD mirror before authoring the CR.
        try:
            validated = ElpioServiceSpec.from_cr(body.spec).model_dump(exclude_none=True)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        try:
            return gateway.apply_service(cluster, body.name, body.namespace, validated)
        except ApplyRefused as exc:
            raise HTTPException(status_code=409 if exc.conflict else 502, detail=str(exc)) from exc

    return app


# Run with the factory so no app (and no identity provider) is built at import
# time — `uvicorn elpio.api.app:create_app --factory`. This is what makes the
# fail-closed default in _default_identity actually gate startup.
