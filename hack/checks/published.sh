#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-27
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A new installation of a published release: the package from PyPI,
#              the images from the registry, on an empty cluster. Nothing is
#              built. Give the tag of the release as the code under test.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

IMAGE=ghcr.io/altikva/elpio
digest() { docker buildx imagetools inspect "$1" --format '{{.Manifest.Digest}}'; }
# The image a running pod uses, as the node reports it.
runs() { kubectl get pods -n "$1" -l "$2" -o jsonpath='{.items[0].status.containerStatuses[0].image} {.items[0].status.containerStatuses[0].imageID}'; }

step "What is published as $VERSION"
published=$(digest "$IMAGE:$VERSION")
latest=$(digest "$IMAGE:latest")
echo "$IMAGE:$VERSION is $published"
[ "$published" = "$latest" ] || fail "$IMAGE:latest is $latest, not $VERSION"
echo "$IMAGE-dispatcher:$VERSION is $(digest "$IMAGE-dispatcher:$VERSION")"
# The operator of 0.2.0 starts this one: it must not go to a later version.
[ "$(digest "$IMAGE-dispatcher:latest")" = "$(digest "$IMAGE-dispatcher:0.2.0")" ] ||
  fail "$IMAGE-dispatcher:latest is no longer 0.2.0: it changes the dispatcher of the clusters on 0.2.0"
echo "ok: latest is $VERSION for the operator, and 0.2.0 for the dispatcher"

step "The package from PyPI, in an empty environment"
export UV_TOOL_DIR="$WORK/tools" UV_TOOL_BIN_DIR="$WORK/bin"
export PATH="$WORK/bin:$PATH"
cp "$PRODUCT_DIR/README.md" "$WORK/README.md"
cd "$WORK"
# Just after a release, the index does not show the new version everywhere yet.
for try in $(seq 20); do
  uv tool install -q --no-cache --default-index https://pypi.org/simple "elpio==$VERSION" && break
  [ "$try" -lt 20 ] || fail "elpio $VERSION does not install from PyPI after $try tries"
  sleep 15
done
home=$("$WORK/tools/elpio/bin/python" -c 'import elpio, os; print(os.path.dirname(elpio.__file__))')
case "$home" in "$WORK/tools/"*) ;; *) fail "elpio runs from $home, not from the installed package" ;; esac
[ "$(elpio version 2>/dev/null)" = "$VERSION" ] || fail "the installed package is not $VERSION"
note "elpio $VERSION installed from PyPI"

step "elpio install, on an empty cluster"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
start_client
elpio install
kubectl rollout status deploy/elpio-operator -n elpio-system --timeout=5m
version=$(kubectl exec -n elpio-system deploy/elpio-operator -- elpio version 2>/dev/null)
[ "$version" = "$VERSION" ] || fail "the operator in the cluster is $version, expected $VERSION"
echo "operator: $(runs elpio-system app.kubernetes.io/name=elpio-operator)"
note "the published operator $VERSION runs"

step "The first service of the README"
awk '/^```yaml$/ { on = 1; next } /^```$/ { if (on) exit } on' README.md >hello.yaml
cat hello.yaml
elpio deploy -f hello.yaml
ready() { [ "$(kubectl get esvc hello -n default -o jsonpath='{.status.ready}')" = true ]; }
until_ok 300 "the service is Ready" ready
elpio status hello
answer=$(ask http://hello.default.svc.cluster.local)
[[ "$answer" == *Hello* ]] || fail "the service answers: $answer"
note "a service answers"

step "A Redis task at rest, with the default dispatcher image"
start_counter
kubectl apply -n "$NS" -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: { name: redis }
spec:
  selector: { matchLabels: { app: redis } }
  template:
    metadata: { labels: { app: redis } }
    spec:
      containers: [{ name: redis, image: "redis:7-alpine", ports: [{ containerPort: 6379 }] }]
---
apiVersion: v1
kind: Service
metadata: { name: redis }
spec: { selector: { app: redis }, ports: [{ port: 6379 }] }
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: worker }
spec:
  broker: { type: redis, address: "redis.$NS.svc.cluster.local:6379" }
  queue: jobs
  handlerService: counter
EOF
kubectl wait deploy/redis deploy/counter -n "$NS" --for=condition=Available --timeout=3m
until_ok 180 "the task is Ready" is elpiotask/worker '{.status.conditions[?(@.type=="Ready")].status}' True
for n in 1 2 3; do
  kubectl exec -n "$NS" deploy/redis -- redis-cli RPUSH jobs "{\"id\": \"job-$n\"}" >/dev/null
done
received() { [ "$(ask http://counter/job)" = "3 3" ]; }
until_ok 300 "three messages received, each once" received
echo "dispatcher: $(runs "$NS" elpio.io/task=worker)"
tag=$VERSION
[ "$VERSION" != 0.2.0 ] || tag=latest
[ "$(field deploy/worker '{.spec.template.spec.containers[0].image}')" = "$IMAGE-dispatcher:$tag" ] || fail "the dispatcher is not $tag"
note "the published dispatcher $VERSION delivers"
