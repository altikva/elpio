#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Two isolated tenants on the published 0.3.2, and a service outside
#              of them, upgraded to the code under test: the services of a tenant
#              answer through the gateway, its task reads its own queue, and the
#              pods of the two tenants still cannot call each other. A third tenant
#              has the name of a namespace of the platform: it stays, a new one is refused.
#
#   PRODUCT_DIR=. ENGINE=knative hack/checks/tenants.sh
#
# Needs a kind whose network applies the network policies: the script checks it first.
set -euo pipefail

OLD=0.3.2
ENGINE="${ENGINE:-knative}"

# Between two releases the code still has the version of the last one, and the upgrade would
# keep its image: try a copy of it with a version of its own.
product=$(cd "${PRODUCT_DIR:?set PRODUCT_DIR to the checkout of the code under test}" && pwd)
if grep -q "^version = \"$OLD\"" "$product/pyproject.toml"; then
  copy=$(mktemp -d)
  git -C "$product" archive HEAD | tar -x -C "$copy"
  sed -i.bak "s/^version = \"$OLD\"/version = \"0.3.99\"/" "$copy/pyproject.toml"
  sed -i.bak "s/\"$OLD\"/\"0.3.99\"/" "$copy/src/elpio/version.py"
  # The build of the image compares the packages it holds with the lock, this one included.
  sed -i.bak "/^name = \"elpio\"$/{n;s/\"$OLD\"/\"0.3.99\"/;}" "$copy/uv.lock"
  sed -i.bak -E "s/^(version|appVersion): \"?$OLD\"?/\1: \"0.3.99\"/" "$copy/deploy/helm/elpio/Chart.yaml"
  export PRODUCT_DIR="$copy"
fi
# shellcheck source=hack/checks/lib.sh
. "$(dirname "$0")/lib.sh"
[ "$VERSION" != "$OLD" ] || fail "the code under test still says $OLD"
export KNATIVE_VERSION="${KNATIVE_VERSION:-v1.24.0}" KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.0}"

case "$ENGINE" in
  knative) LABEL=serving.knative.dev/service PORT=8012 ;;
  keda) LABEL=app PORT=8080 ;;
  *) fail "ENGINE is knative or keda" ;;
esac

ask_from() { # <namespace> <curl arguments...>
  local ns=$1
  shift
  kubectl exec -n "$ns" client -- curl -sS "$@"
}
# through_gateway <service> <namespace> [curl arguments...]: from a pod that is in no tenant.
through_gateway() {
  local name=$1 ns=$2
  shift 2
  if [ "$ENGINE" = knative ]; then
    ask_from "$NS" "$@" "http://$name.$ns.svc.cluster.local/"
  else
    ask_from "$NS" "$@" -H "Host: $name.$ns" \
      http://keda-add-ons-http-interceptor-proxy.keda.svc.cluster.local:8080/
  fi
}
served() { [[ $(through_gateway "$1" "$2" -m "${3:-10}" 2>/dev/null) == *"Hello $2"* ]]; }
pod_ip() {
  kubectl get pods -n "$1" -l "$LABEL=web" --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].status.podIP}'
}
has_pod() { [ -n "$(pod_ip "$1")" ]; }
no_pod() { local pods; pods=$(kubectl get pods -n "$1" -l "$LABEL=web" -o name) && [ -z "$pods" ]; }
# From the client of a namespace, straight to a pod of the service of another.
reaches() { ask_from "$1" -m 5 -o /dev/null "http://$(pod_ip "$2"):$PORT/" 2>/dev/null; }

# A connection that was open before a rule can outlive it: only new ones prove something.
restart_gateway() {
  local deploy
  if [ "$ENGINE" = knative ]; then
    kubectl rollout restart deploy/activator -n knative-serving
    kubectl rollout restart deploy/3scale-kourier-gateway -n kourier-system
    for deploy in knative-serving/activator kourier-system/3scale-kourier-gateway; do
      kubectl rollout status "deploy/${deploy#*/}" -n "${deploy%/*}" --timeout=5m
    done
  else
    kubectl rollout restart deploy/keda-add-ons-http-interceptor -n keda
    kubectl rollout status deploy/keda-add-ons-http-interceptor -n keda --timeout=5m
  fi
  # The old pods leave, and the rules reach the new ones.
  sleep 30
}
served_for() { # <seconds> <service> <namespace>
  local end=$((SECONDS + $1)) count=0
  while [ "$SECONDS" -lt "$end" ]; do
    served "$2" "$3" || { echo "$2 of $3: no answer after $count"; return 1; }
    count=$((count + 1))
    sleep 1
  done
  echo "ok: $2 of $3 answers $count times in a row"
}
is_open() {
  [ -n "$(field networkpolicy/elpio-isolation '{.spec.ingress[*].from[*].namespaceSelector}' "$1")" ]
}
two_walls() { # <when>
  local pair
  for pair in "red blue" "blue red" "$NS red" "$NS blue"; do
    # shellcheck disable=SC2086
    if reaches $pair; then fail "$1: a pod of ${pair% *} reaches a pod of ${pair#* }"; fi
  done
  for pair in red blue; do
    reaches "$pair" "$pair" || fail "$1: a pod of $pair does not reach a pod of its own tenant"
  done
  echo "ok: $1: no pod outside of a tenant reaches its pods, its own pods do"
}

service() { # <namespace> <minScale>
  kubectl apply -n "$1" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: web }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "$1" }]
  resources: { requests: { cpu: 25m, memory: 32Mi } }
  scaling: { minScale: $2, maxScale: 3 }
EOF
}
client() { kubectl run client -n "$1" --image=curlimages/curl:8.11.1 --restart=Never --command -- sleep infinity; }

# "later" is one of tenants.allowedNamespaces, and no tenant has it.
new_tenant() { kubectl create "$@" -f - <<<'{"apiVersion":"elpio.io/v1alpha1","kind":"ElpioTenant","metadata":{"name":"later"},"spec":{}}'; }
refused() { [[ "$(new_tenant --dry-run=server 2>&1 || true)" == *"has a part in the platform"* ]]; }
tenant() { kubectl get elpiotenant "$1" -o jsonpath="$2"; }
reserved() { [ "$(tenant later '{.status.conditions[?(@.type=="Ready")].reason}')" = NameReserved ]; }
new_tenant_is_refused() {
  until_ok 120 "the webhook refuses a new tenant" refused
  # Without the webhook, the operator refuses it.
  kubectl get mutatingwebhookconfiguration elpio-service-defaults -o yaml >"$WORK/webhook.yaml"
  kubectl delete mutatingwebhookconfiguration elpio-service-defaults
  new_tenant
  until_ok 60 "the operator refuses it too" reserved
  tenant later '{.status.conditions[?(@.type=="Ready")].message}{"\n"}'
  if kubectl get ns later >/dev/null 2>&1; then fail "the refused tenant has a namespace"; fi
  kubectl delete elpiotenant later --timeout=60s
  # Not as it was read: the API server refuses the version and the uid of what is gone.
  sed -E '/^  (resourceVersion|uid|creationTimestamp|generation):/d' "$WORK/webhook.yaml" | kubectl create -f -
}

step "Cluster, $ENGINE, and Elpio $OLD as published"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
if [ "$ENGINE" = keda ]; then
  helm upgrade --install keda-add-ons-http keda-add-ons-http --repo https://kedacore.github.io/charts \
    --version "$KEDA_HTTP_VERSION" -n keda --wait --timeout 5m >/dev/null
fi
install_cert_manager
load_product_images
mkdir "$WORK/old"
git -C "$product" archive "v$OLD" deploy | tar -x -C "$WORK/old"
helm install elpio "$WORK/old/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set "engine=$ENGINE" --set 'tenants.allowedNamespaces={green,later}' --wait --timeout 5m

step "Two isolated tenants, and a service outside of them"
kubectl apply -f - <<'EOF'
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: red }
spec: {}
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: blue }
spec: {}
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: green }
spec: {}
EOF
for ns in red blue green; do
  until_ok 60 "$ns is isolated" kubectl get networkpolicy elpio-isolation -n "$ns"
done
for ns in "$NS" red blue; do client "$ns"; service "$ns" 1; done
for ns in "$NS" red blue; do
  kubectl wait pod/client -n "$ns" --for=condition=Ready --timeout=3m
  until_ok 180 "the service of $ns has a pod" has_pod "$ns"
done
until_ok 180 "the service outside of the tenants answers" served web "$NS"
restart_gateway
# Without this, nothing below would prove anything: the cluster applies the policies.
two_walls "on $OLD"

step "The upgrade from $OLD to the code under test, with requests all along"
# shellcheck disable=SC2016
loop='rm -f /tmp/stop; while [ ! -e /tmp/stop ]; do
  curl -s -o /dev/null -m 10 -w "%{http_code}\n" "$@"; sleep 0.3; done'
if [ "$ENGINE" = knative ]; then
  target=("http://web.$NS.svc.cluster.local/")
else
  target=(-H "Host: web.$NS" http://keda-add-ons-http-interceptor-proxy.keda.svc.cluster.local:8080/)
fi
kubectl exec -n "$NS" client -- sh -c "$loop" loop "${target[@]}" >"$WORK/codes" &
requests=$!
before=$(kubectl get pods -n "$NS" -l "$LABEL=web" -o jsonpath='{.items[*].metadata.uid}')
green=$(kubectl get ns green -o jsonpath='{.metadata.uid}')
sleep 5
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values --wait --timeout 5m
for ns in red blue; do
  until_ok 120 "the policy of $ns lets the platform in" is_open "$ns"
done
for ns in red blue; do until_ok 120 "the service of $ns answers" served web "$ns"; done
sleep 10
kubectl exec -n "$NS" client -- touch /tmp/stop
wait "$requests"
sort "$WORK/codes" | uniq -c
[ "$(sort -u "$WORK/codes")" = 200 ] || fail "requests failed during the upgrade"
after=$(kubectl get pods -n "$NS" -l "$LABEL=web" -o jsonpath='{.items[*].metadata.uid}')
[ "$before" = "$after" ] || fail "the upgrade replaced the pods of a running service"
note "$ENGINE: $(wc -l <"$WORK/codes") requests during the upgrade from $OLD, none failed, no pod replaced"

step "After the upgrade, on new connections"
restart_gateway
for ns in red blue; do
  served_for 45 web "$ns" || fail "the service of the tenant $ns does not answer through the gateway"
done
two_walls "after the upgrade"
note "$ENGINE: the services of two isolated tenants answer through the gateway, and their pods do not reach each other"

step "A tenant that has the name of a namespace of the platform"
[ "$(kubectl get ns green -o jsonpath='{.metadata.uid}')" = "$green" ] || fail "the namespace of green was replaced"
told() { [[ "$(tenant green '{.status.ready} {.status.conditions[?(@.type=="Ready")].message}')" == "true "*"move this tenant"* ]]; }
until_ok 60 "green goes on, and its status asks to move it" told
kubectl patch elpiotenant green --type merge -p '{"spec":{"labels":{"team":"green"}}}'
changed() { [ "$(kubectl get ns green -o jsonpath='{.metadata.labels.team}')" = green ]; }
until_ok 60 "a change of green is applied" changed
new_tenant_is_refused
note "$ENGINE: a tenant with the name of a namespace of the platform goes on after the upgrade, and a new one is refused"

step "A service of a tenant that sleeps wakes up"
service blue 0
until_ok 480 "the service of blue sleeps" no_pod blue
until_ok 120 "a request wakes it up" served web blue 60

step "A task of a tenant reads its own queue, at rest"
NS=red start_counter
kubectl apply -n red -f - <<'EOF'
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
  broker: { type: redis, address: "redis.red.svc.cluster.local:6379" }
  queue: jobs
  handlerService: counter
EOF
kubectl wait deploy/redis deploy/counter -n red --for=condition=Available --timeout=3m
task_ready() { [ "$(field elpiotask/worker '{.status.conditions[?(@.type=="Ready")].status}' red)" = True ]; }
until_ok 180 "the task is Ready" task_ready
for n in 1 2 3; do
  kubectl exec -n red deploy/redis -- redis-cli RPUSH jobs "{\"id\": \"job-$n\"}" >/dev/null
done
received() { [ "$(ask_from red -m 10 http://counter/job)" = "3 3" ]; }
until_ok 300 "three messages received, each once" received
note "$ENGINE: a task of an isolated tenant wakes up on its own queue"

step "Back to $OLD"
helm rollback elpio -n elpio-system --wait --timeout 5m
served_for 20 web "$NS" || fail "the service outside of the tenants does not answer after the rollback"

step "The same files on a new cluster: the setting and the tenant together"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
install_cert_manager
load_product_images
helm install elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set "engine=$ENGINE" --set 'tenants.allowedNamespaces={green,later}' --wait --timeout 5m
new_tenant_is_refused
note "$ENGINE: on a new cluster, a tenant that the setting names is refused by the webhook, and by the operator alone"
echo "The tenants went as expected."
