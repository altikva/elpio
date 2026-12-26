#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The upgrade from 0.1.0 with the command line instead of the chart:
#              the package is installed alone, away from the repository.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

OLD=0.1.0
[ "$VERSION" != "$OLD" ] || fail "the code under test still says $OLD: give the release branch"
IMAGE=ghcr.io/altikva/elpio
one_pod() { [ "$(kubectl get pods -n elpio-system -l app.kubernetes.io/name=elpio-operator -o name | wc -l | tr -d ' ')" = 1 ]; }
operator_runs() {
  kubectl rollout status deploy/elpio-operator -n elpio-system --timeout=3m
  until_ok 60 "one operator pod" one_pod
  local version
  version=$(kubectl exec -n elpio-system deploy/elpio-operator -- elpio version 2>/dev/null)
  [ "$version" = "$1" ] || fail "the operator in the cluster is $version, expected $1"
  echo "ok: the operator in the cluster is $1"
}

step "Cluster, Knative"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
start_client

step "Elpio $OLD, from its clone"
# "latest" was $OLD when it was published.
docker pull -q "$IMAGE:$OLD"
docker tag "$IMAGE:$OLD" "$IMAGE:latest"
kind load docker-image "$IMAGE:latest" --name "$CLUSTER"
mkdir "$WORK/old"
git -C "$PRODUCT_DIR" archive "v$OLD" deploy | tar -x -C "$WORK/old"
cd "$WORK"
if uvx "elpio@$OLD" install; then fail "the published $OLD installs without a clone: this check is out of date"; fi
note "the published $OLD cannot install without a clone"
uvx "elpio@$OLD" install --manifests "$WORK/old/deploy"
operator_runs "$OLD"
kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: hello }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "$OLD" }]
EOF
until_ok 300 "the service answers on $OLD" answers hello / "Hello $OLD"
uid=$(field ksvc/hello '{.metadata.uid}')

step "Elpio $VERSION, from its package alone"
load_product_images
uv build -q --wheel --out-dir "$WORK/dist" "$PRODUCT_DIR"
elpio() { uvx --from "$WORK"/dist/elpio-"$VERSION"-*.whl elpio "$@"; }
elpio install
operator_runs "$VERSION"
[ "$(field ksvc/hello '{.metadata.uid}')" = "$uid" ] || fail "the service was recreated"
answers hello / "Hello $OLD" || fail "the service does not answer after the upgrade"
until_ok 60 "the service is Ready" is esvc/hello '{.status.ready}' true
kubectl patch esvc hello -n "$NS" --type merge -p "{\"spec\":{\"env\":[{\"name\":\"TARGET\",\"value\":\"$VERSION\"}]}}"
until_ok 180 "a change to the service goes through" answers hello / "Hello $VERSION"
elpio status hello -n "$NS"
note "elpio install: $OLD to $VERSION, service kept"
