# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-25
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Check an object against a CRD schema, as strictly as the API server.

"""Check an object against a CRD schema, as strictly as the API server.

Server-side apply refuses a value of the wrong type and a field the schema does
not declare. Neither shows when a test only compares dicts.
"""

from pathlib import Path
from typing import Any, Dict, List

import yaml

ROOT = Path(__file__).resolve().parents[1]
_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int}


def load_crds() -> Dict[str, Dict[str, Any]]:
    """The Elpio CRDs, by kind."""
    crds = [yaml.safe_load(p.read_text()) for p in sorted((ROOT / "deploy/crds").glob("*.yaml"))]
    return {crd["spec"]["names"]["kind"]: crd for crd in crds}


def crd_violations(obj: Dict[str, Any], crd: Dict[str, Any]) -> List[str]:
    """What the API server would refuse in ``obj``; empty when it is accepted."""
    version = obj["apiVersion"].rpartition("/")[2]
    (schema,) = [
        v["schema"]["openAPIV3Schema"] for v in crd["spec"]["versions"] if v["name"] == version
    ]
    found = []
    for field, value in obj.items():
        if field not in ("apiVersion", "kind", "metadata"):
            found += _check(value, schema.get("properties", {}).get(field), field)
    return found + [f"{f}: required" for f in schema.get("required", []) if f not in obj]


def _check(value: Any, schema: Any, path: str) -> List[str]:
    if schema is None:
        return [f"{path}: not declared"]
    if value is None:
        return [] if schema.get("nullable") else [f"{path}: null"]
    if schema.get("x-kubernetes-int-or-string"):
        return [] if type(value) in (int, str) else [f"{path}: expected int or string"]
    kind = schema.get("type")
    if kind == "number":
        ok = type(value) in (int, float)
    elif kind is None:
        ok = True
    else:
        ok = type(value) is _TYPES[kind]
    if not ok:
        return [f"{path}: expected {kind}, got {value!r}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: {value!r} not in {schema['enum']}"]

    found: List[str] = []
    if isinstance(value, dict):
        declared = schema.get("properties", {})
        extra = schema.get("additionalProperties")
        for key, item in value.items():
            if key in declared:
                found += _check(item, declared[key], f"{path}.{key}")
            elif isinstance(extra, dict):
                found += _check(item, extra, f"{path}.{key}")
            elif not (extra or schema.get("x-kubernetes-preserve-unknown-fields")):
                found.append(f"{path}.{key}: not declared")
        found += [f"{path}.{key}: required" for key in schema.get("required", []) if key not in value]
    elif isinstance(value, list):
        for i, item in enumerate(value):
            found += _check(item, schema.get("items", {}), f"{path}[{i}]")
    return found
