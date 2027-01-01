# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Thin Kubernetes access layer.

"""Thin Kubernetes access layer.

Generic on purpose: in-cluster config when running as the operator, kubeconfig
otherwise — no cloud-provider assumption (this is the ``ClusterAccess`` seam).
Objects are applied with **server-side apply**, so reconciliation
is idempotent and field-ownership is tracked under the ``elpio`` field manager.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

from kubernetes import config, dynamic
from kubernetes.client import ApiException, api_client
from kubernetes.dynamic.discovery import LazyDiscoverer
from kubernetes.dynamic.exceptions import ResourceNotFoundError

logger = logging.getLogger("elpio.k8s")


# How long a kind that the cluster does not have is taken as absent without asking again.
ABSENT_SECONDS = 10.0


class _OneAtATime(LazyDiscoverer):
    """The kinds of a cluster, looked up by one thread at a time.

    The handlers share a client. To look for a kind that the cluster does not have, the
    library empties what it knows and reads it again: another thread that looks up any kind
    in the meantime fails with a ``KeyError``.

    Each such reading costs a request for the list of the groups, then one for each group
    that is needed next. With a service for each lookup, a restart of the operator would
    spend most of its time there. So a kind that was just found absent is not looked for
    again during ``ABSENT_SECONDS``: a kind that is installed is seen after that time.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._lock = threading.RLock()
        self._absent_until: Dict[Any, float] = {}
        self._keep = False
        super().__init__(*args, **kwargs)

    def invalidate_cache(self) -> None:
        if not self._keep:
            super().invalidate_cache()

    def search(self, **kwargs: Any) -> Any:
        wanted = tuple(sorted(kwargs.items()))
        with self._lock:
            # What is known is still searched: another lookup may have read the kind since.
            self._keep = time.monotonic() < self._absent_until.get(wanted, 0.0)
            found: Any = None
            try:
                found = super().search(**kwargs)
                return found
            except ResourceNotFoundError:
                found = []
                raise
            finally:
                if found:
                    self._absent_until.pop(wanted, None)
                elif found is not None and not self._keep:
                    self._absent_until[wanted] = time.monotonic() + ABSENT_SECONDS
                self._keep = False


def _dynamic(api: Any) -> "dynamic.DynamicClient":
    return dynamic.DynamicClient(api, discoverer=_OneAtATime)


@functools.lru_cache(maxsize=1)
def client() -> "dynamic.DynamicClient":
    """The default client: in-cluster when running as the operator, else kubeconfig."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return _dynamic(api_client.ApiClient())


@functools.lru_cache(maxsize=None)
def client_for(context: Optional[str] = None) -> "dynamic.DynamicClient":
    """A client for a named kubeconfig context.

    ``None`` returns the default client (in-cluster or current context); a
    context name selects that entry from the kubeconfig — this is how the
    management API reaches each cluster in the fleet.
    """
    if context is None:
        return client()
    config.load_kube_config(context=context)
    return _dynamic(api_client.ApiClient())


def connection_kind(record: Optional[Dict[str, Any]]) -> str:
    """How to reach a cluster from its registry record: ``token`` or ``context``."""
    record = record or {}
    if record.get("server") and record.get("token"):
        return "token"
    return "context"


def _ca_cache_dir() -> str:
    """Per-user CA cache directory (mode 0700), created on demand.

    Trust-anchor material must not live in a world-writable dir like /tmp, where
    another user could pre-create or symlink the file and poison the cluster's
    TLS trust anchor.
    """
    path = os.path.join(os.path.expanduser("~"), ".cache", "elpio", "ca")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _ca_cert_path(ca_cert: str) -> str:
    """Deterministic filename for a CA bundle within the per-user cache dir.

    The same ``ca_cert`` always maps to the same file, so reconnecting reuses one
    file instead of accumulating temp files.
    """
    digest = hashlib.sha256(ca_cert.encode()).hexdigest()[:16]
    return os.path.join(_ca_cache_dir(), f"elpio-ca-{digest}.crt")


def _materialize_ca(ca_cert: str) -> str:
    """Write the CA to a private file and return its path.

    Created with ``O_CREAT|O_EXCL|O_NOFOLLOW`` at mode 0600, so a hostile
    pre-existing or symlinked file can't be trusted as the CA. If the file
    already exists, its contents are verified against ``ca_cert`` before reuse.
    """
    path = _ca_cert_path(ca_cert)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(ca_cert)
    except FileExistsError:
        with open(path, "r") as handle:
            if handle.read() != ca_cert:
                raise RuntimeError(f"CA cache file {path} does not match the expected bundle")
    return path


@functools.lru_cache(maxsize=None)
def _client_from_token(
    server: str, token: str, ca_cert: Optional[str] = None, insecure: bool = False
) -> "dynamic.DynamicClient":
    from kubernetes import client as kclient

    cfg = kclient.Configuration()
    cfg.host = server
    cfg.api_key = {"authorization": token}
    cfg.api_key_prefix = {"authorization": "Bearer"}
    if ca_cert:
        cfg.ssl_ca_cert = _materialize_ca(ca_cert)
    elif insecure:
        # Explicit opt-in only (local/dev). Never the silent default.
        logger.warning("TLS verification disabled for %s (insecure=true)", server)
        cfg.verify_ssl = False
    else:
        # No CA given: verify against the system trust store.
        cfg.verify_ssl = True
    return _dynamic(api_client.ApiClient(cfg))


def client_for_record(record: Optional[Dict[str, Any]]) -> "dynamic.DynamicClient":
    """Resolve a client from a fleet-registry cluster record.

    A record with ``server`` + ``token`` (and optional ``ca``) connects directly;
    otherwise it falls back to the kubeconfig ``context`` (or the default client).
    Set ``insecure: true`` on the record to skip TLS verification (dev only).
    """
    record = record or {}
    if connection_kind(record) == "token":
        return _client_from_token(
            record["server"], record["token"], record.get("ca"), bool(record.get("insecure"))
        )
    return client_for(record.get("context"))


def get_object(
    api_version: str,
    kind: str,
    name: str,
    namespace: Optional[str] = None,
    dyn: Optional["dynamic.DynamicClient"] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch an object as a dict, or ``None`` if it doesn't exist yet."""
    dyn = dyn or client()
    api = dyn.resources.get(api_version=api_version, kind=kind)
    try:
        return api.get(name=name, namespace=namespace).to_dict()
    except Exception:
        return None


def read_object(obj: Dict[str, Any], dyn: Optional["dynamic.DynamicClient"] = None) -> Optional[Dict[str, Any]]:
    """The object of the cluster that applying ``obj`` would change, if any.

    Unlike ``get_object`` it raises when the cluster cannot answer: an error is not
    a proof that nothing is there. A kind the cluster does not know has no object.
    """
    dyn = dyn or client()
    meta = obj["metadata"]
    try:
        api = dyn.resources.get(api_version=obj["apiVersion"], kind=obj["kind"])
        return api.get(name=meta["name"], namespace=meta.get("namespace")).to_dict()
    except ResourceNotFoundError:
        return None
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return None
        raise


def list_objects(
    api_version: str,
    kind: str,
    namespace: Optional[str],
    label_selector: str = "",
    dyn: Optional["dynamic.DynamicClient"] = None,
    name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List the objects that match, in a namespace or, with ``None``, in all of them."""
    dyn = dyn or client()
    api = dyn.resources.get(api_version=api_version, kind=kind)
    asked = {"field_selector": f"metadata.name={name}"} if name else {}
    return api.get(namespace=namespace, label_selector=label_selector, **asked).to_dict().get("items") or []


def merge_object(
    api_version: str,
    kind: str,
    name: str,
    namespace: str,
    body: Dict[str, Any],
    dyn: Optional["dynamic.DynamicClient"] = None,
) -> Any:
    """Merge-patch some fields of an existing object; a missing one is not created."""
    dyn = dyn or client()
    api = dyn.resources.get(api_version=api_version, kind=kind)
    return api.patch(
        body=body,
        name=name,
        namespace=namespace,
        content_type="application/merge-patch+json",
        field_manager="elpio",
    )


def delete_object(
    api_version: str,
    kind: str,
    live: Dict[str, Any],
    dyn: Optional["dynamic.DynamicClient"] = None,
) -> None:
    """Delete an object as it was read; what it owns is removed by the cluster's garbage collector.

    The uid goes with the request: another object that took its name since then stays, and
    the one that was read counts as gone.
    """
    dyn = dyn or client()
    api = dyn.resources.get(api_version=api_version, kind=kind)
    meta = live["metadata"]
    name, namespace, uid = meta["name"], meta["namespace"], meta["uid"]
    options = {
        "apiVersion": "v1",
        "kind": "DeleteOptions",
        "propagationPolicy": "Background",
        "preconditions": {"uid": uid},
    }
    try:
        api.delete(name=name, namespace=namespace, body=options)
    except ApiException as exc:
        if exc.status == 404:
            return
        if exc.status != 409:
            raise
        # A conflict can have another cause than the uid: look.
        now = read_object({"apiVersion": api_version, "kind": kind, "metadata": meta}, dyn)
        if now and now["metadata"]["uid"] == uid:
            raise


class ApplyFailed(Exception):
    """The API server refused to write an object.

    Its text can quote a value of the object, so it is not repeated: only the object,
    the reason, the fields and, for a conflict, who holds them.
    """

    def __init__(self, obj: Dict[str, Any], exc: Exception) -> None:
        try:
            answer = json.loads(getattr(exc, "body", None) or "")
            causes = (answer.get("details") or {}).get("causes") or []
        except (AttributeError, TypeError, ValueError):
            answer, causes = {}, []
        code = str(answer.get("reason") or "")
        if isinstance(exc, ResourceNotFoundError):
            code = "KindNotInstalled"
        # An admission webhook can write a sentence there.
        self.reason = code if code.isalpha() else f"HTTP{getattr(exc, 'status', None) or 'Error'}"
        # An entry of a plain list is named by its value: [="value"].
        named = (re.sub(r'\[=.*\]', "[]", c["field"]) for c in causes if c.get("field"))
        self.fields = list(dict.fromkeys(named))
        held = (re.match(r'conflict with "([^"]+)"', c.get("message") or "") for c in causes)
        self.managers = sorted({found.group(1) for found in held if found})
        self.kind = obj["kind"]
        meta = obj["metadata"]
        message = f"{obj['kind']} {meta['name']}: {self.reason}"
        if self.fields:
            more = f" and {len(self.fields) - 5} more" if len(self.fields) > 5 else ""
            message += f" on {', '.join(self.fields[:5])}{more}"
        if self.managers:
            message += f", held by {', '.join(self.managers)}"
        super().__init__(message)


def apply_object(
    obj: Dict[str, Any],
    field_manager: str = "elpio",
    dyn: Optional["dynamic.DynamicClient"] = None,
    force: bool = False,
    dry_run: bool = False,
) -> Any:
    """Server-side apply an arbitrary Kubernetes object (CR or built-in).

    ``force`` takes the fields that someone else changed; without it they are a
    conflict. ``dry_run`` asks whether the cluster would accept it, and writes nothing.
    ``dyn`` lets a caller target a specific cluster's client; it defaults
    to the in-cluster/default client.
    """
    dyn = dyn or client()
    try:
        api = dyn.resources.get(api_version=obj["apiVersion"], kind=obj["kind"])
        return api.server_side_apply(
            body=obj,
            name=obj["metadata"]["name"],
            namespace=obj["metadata"].get("namespace"),
            field_manager=field_manager,
            force_conflicts=force,
            **({"dry_run": "All"} if dry_run else {}),
        )
    except (ApiException, ResourceNotFoundError) as exc:
        raise ApplyFailed(obj, exc) from exc
