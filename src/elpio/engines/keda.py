# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: KEDA engine — the lighter-weight alternative to Knative.

"""KEDA engine — the lighter-weight alternative to Knative.

Renders a Deployment + Service plus an autoscaler chosen by the scaling metric:

- **concurrency / rps** (request-driven): an ``InterceptorRoute`` of the
  keda-http-add-on, and a KEDA ``ScaledObject`` that asks the add-on for the load of
  that route. Traffic flows through the add-on's interceptor, which gives
  true request-driven **scale-to-zero** (0 ↔ N on load). Requires the
  keda-http-add-on in the cluster (``task keda-http-install``), and a KEDA that can
  scale on a route.
- **cpu**: a plain KEDA ``ScaledObject`` with a cpu trigger. A cpu/memory trigger
  cannot scale to zero (KEDA's webhook rejects ``minReplicaCount=0``), so the
  floor is 1.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from elpio.engines.base import (
    ServingEngine,
    container_env,
    container_env_from,
    container_resources,
    container_security,
    external_secret,
)
from elpio.models.service import ElpioServiceSpec

# Request-driven metrics route through the keda-http-add-on (scale-to-zero);
# everything else falls back to a cpu-triggered ScaledObject.
_HTTP_METRICS = ("concurrency", "rps")

# The oldest KEDA HTTP add-on that the checks ran with.
HTTP_ADD_ON = "0.14"
# The oldest KEDA that measures the requests of an InterceptorRoute, and asks again when the
# add-on did not know the route at first.
KEDA = "2.20"

# Where KEDA asks the HTTP add-on for the load of a route: by default, the address that the
# chart of the add-on gives it in the namespace "keda".
SCALER_SETTING = "ELPIO_KEDA_HTTP_SCALER"
_SCALER = "keda-add-ons-http-external-scaler.keda:9090"


def http_scaler() -> str:
    return os.getenv(SCALER_SETTING) or _SCALER


def measures_requests(scaled: Dict[str, Any]) -> bool:
    """Whether KEDA follows the measure that a ``ScaledObject`` on a route asks for.

    ``Ready`` alone does not tell: the names can still be those of the previous autoscaler,
    or be missing. Always true for an object without a route.
    """
    for trigger in (scaled.get("spec") or {}).get("triggers") or []:
        meta = trigger.get("metadata") or {}
        if "interceptorRoute" in meta:
            # As the add-on names it, after the place of the trigger in the list.
            kind = "rate" if meta.get("elpioMetric") == "rps" else "concurrency"
            wanted = f"s0-http_{meta['interceptorRoute']}_{kind}"
            return wanted in ((scaled.get("status") or {}).get("externalMetricNames") or [])
    return True


class KedaEngine(ServingEngine):
    name = "keda"
    replaceable = (
        ("http.keda.sh/v1beta1", "InterceptorRoute"),
        # What Elpio 0.2.0 made in its place.
        ("http.keda.sh/v1alpha1", "HTTPScaledObject"),
    )

    def render(
        self,
        name: str,
        namespace: str,
        spec: ElpioServiceSpec,
        owner: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        labels = {
            "app.kubernetes.io/managed-by": "elpio",
            "elpio.io/service": name,
            "app": name,
        }
        http = spec.scaling.metric in _HTTP_METRICS

        deployment = self._deployment(name, namespace, spec, labels, http)
        service = self._service(name, namespace, spec, labels)
        objects = [deployment, service]
        if http:
            objects.append(self._interceptor_route(name, namespace, spec, labels))
        objects.append(self._scaled_object(name, namespace, spec, labels, http))
        for es in spec.externalSecrets:
            objects.append(external_secret(es, namespace, labels))
        if owner:
            for o in objects:
                o["metadata"]["ownerReferences"] = [owner]
        return objects

    def _deployment(self, name, namespace, spec, labels, http) -> Dict[str, Any]:
        container: Dict[str, Any] = {
            "name": name,
            "image": str(spec.image),
            "ports": [{"containerPort": spec.port}],
        }
        if spec.env:
            container["env"] = [container_env(e) for e in spec.env]
        if spec.envFrom:
            container["envFrom"] = [container_env_from(f) for f in spec.envFrom]
        container.update(container_resources(spec))
        container.update(container_security(spec))
        if spec.readinessProbe:
            container["readinessProbe"] = {
                "httpGet": {"path": spec.readinessProbe.path, "port": spec.port}
            }

        pod_spec: Dict[str, Any] = {"containers": [container]}
        if spec.serviceAccount:
            pod_spec["serviceAccountName"] = spec.serviceAccount

        # A request metric can hold the deployment at 0; cpu can't.
        replicas = spec.scaling.minScale if http else max(spec.scaling.minScale, 1)
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "namespace": namespace, "labels": labels},
            "spec": {
                "replicas": replicas,
                "selector": {"matchLabels": {"app": name}},
                "template": {"metadata": {"labels": labels}, "spec": pod_spec},
            },
        }

    def _service(self, name, namespace, spec, labels) -> Dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": name, "namespace": namespace, "labels": labels},
            "spec": {
                "selector": {"app": name},
                "ports": [{"port": spec.port, "targetPort": spec.port}],
            },
        }

    def _interceptor_route(self, name, namespace, spec, labels) -> Dict[str, Any]:
        # NB: custom-domain + automatic-TLS (DomainMapping / cert-manager
        # Certificate) is a Knative-engine feature. The KEDA path only uses
        # ingress.host as the interceptor routing host; the operator says on the
        # service that ingress.tls is not supported.
        host = spec.ingress.host or f"{name}.{namespace}"
        if spec.scaling.metric == "rps":
            scaling_metric = {
                "requestRate": {
                    "granularity": "1s",
                    "targetValue": spec.scaling.target,
                    "window": "1m",
                }
            }
        else:  # concurrency
            scaling_metric = {"concurrency": {"targetValue": spec.scaling.target}}

        return {
            "apiVersion": "http.keda.sh/v1beta1",
            "kind": "InterceptorRoute",
            "metadata": {"name": name, "namespace": namespace, "labels": labels},
            "spec": {
                "target": {"service": name, "port": spec.port},
                "rules": [{"hosts": [host]}],
                "scalingMetric": scaling_metric,
            },
        }

    def _scaled_object(self, name, namespace, spec, labels, http) -> Dict[str, Any]:
        scaling: Dict[str, Any] = {
            "scaleTargetRef": {"name": name},
            # A cpu/memory trigger cannot scale to zero; KEDA rejects min 0.
            "minReplicaCount": spec.scaling.minScale if http else max(spec.scaling.minScale, 1),
            "maxReplicaCount": spec.scaling.maxScale or 10,
            # Written out: this can be the object that the HTTP add-on made.
            "advanced": {"restoreToOriginalReplicaCount": False},
        }
        if http:
            # The add-on wrote the same two on the ones it made.
            scaling.update(pollingInterval=15, cooldownPeriod=300)
            trigger = {
                "type": "external-push",
                "metadata": {
                    "scalerAddress": http_scaler(),
                    "interceptorRoute": name,
                    # Read by no one but us. KEDA asks the add-on what to measure when this
                    # object changes, not when the route does: without these two, a new
                    # metric or target would stay without effect.
                    "elpioMetric": spec.scaling.metric,
                    "elpioTarget": str(spec.scaling.target),
                },
            }
        else:
            trigger = {
                "type": "cpu",
                "metricType": "Utilization",
                "metadata": {"value": str(spec.scaling.target)},
            }
        return {
            "apiVersion": "keda.sh/v1alpha1",
            "kind": "ScaledObject",
            "metadata": {"name": name, "namespace": namespace, "labels": labels},
            "spec": {**scaling, "triggers": [trigger]},
        }

    def entrances(self) -> Tuple[str, ...]:
        # The interceptor is installed with the scaler: "<service>.<namespace>[...]:<port>".
        parts = http_scaler().rpartition(":")[0].split(".")
        return (parts[1],) if len(parts) > 1 and parts[1] else ()

    def url_for(self, name: str, namespace: str, spec: ElpioServiceSpec) -> Optional[str]:
        if spec.scaling.metric in _HTTP_METRICS:
            # Only the interceptor wakes the service up, and it finds it by the Host header. The
            # Service behind it has no pod to answer while the service sleeps.
            return f"http://{spec.ingress.host}" if spec.ingress.host else None
        return f"http://{name}.{namespace}.svc.cluster.local:{spec.port}"
