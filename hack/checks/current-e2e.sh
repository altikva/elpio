#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The e2e tests of the product, both engines, on current Knative and KEDA.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
export KNATIVE_VERSION="${KNATIVE_VERSION:-v1.24.0}" KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.1}"

step "Cluster, Knative $KNATIVE_VERSION, KEDA $KEDA_VERSION, HTTP add-on $KEDA_HTTP_VERSION"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
kubectl version
install_serving
helm upgrade --install keda-add-ons-http keda-add-ons-http --repo https://kedacore.github.io/charts \
  --version "$KEDA_HTTP_VERSION" -n keda --wait --timeout 5m >/dev/null
kubectl apply -f "$PRODUCT_DIR/deploy/crds" -f "$PRODUCT_DIR/deploy/operator/rbac.yaml"

cd "$PRODUCT_DIR"
uv sync -q --locked --extra dev
failed=""
for engine in knative keda; do
  step "Engine $engine"
  export ELPIO_ENGINE=$engine ELPIO_E2E=1
  # The program itself and not "uv run", so that stopping it stops the operator.
  .venv/bin/kopf run -m elpio.operator.handlers --standalone >"$WORK/$engine.log" 2>&1 &
  operator=$!
  sleep 10
  if .venv/bin/python -m pytest -m e2e -rs; then
    note "$engine: the e2e tests pass on Knative $KNATIVE_VERSION, KEDA $KEDA_VERSION, HTTP add-on $KEDA_HTTP_VERSION"
  else
    failed="$failed $engine"
    tail -150 "$WORK/$engine.log"
  fi
  kill "$operator"
  wait "$operator" || true
done
[ -z "$failed" ] || fail "the e2e tests fail on current versions:$failed"
