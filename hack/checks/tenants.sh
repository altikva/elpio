#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Two isolated tenants on the last published version, and a service outside
#              of them, upgraded to the code under test: the services of a tenant
#              answer through the gateway, its task reads its own queue, and the
#              pods of the two tenants still cannot call each other. The setting then
#              names a third tenant: it stays, and a new one is refused.
#
#   PRODUCT_DIR=. ENGINE=knative hack/checks/tenants.sh
#
# Needs a kind whose network applies the network policies: the script checks it first.
set -euo pipefail

ENGINE="${ENGINE:-knative}"
# shellcheck source=hack/checks/previous.sh
. "$(dirname "$0")/previous.sh"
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
  kubectl get mutatingwebhookconfiguration elpio-tenants -o yaml >"$WORK/webhook.yaml"
  kubectl delete mutatingwebhookconfiguration elpio-tenants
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
install_old --set "engine=$ENGINE"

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
# A role that goes down on $OLD, for a member that stays and one that leaves, and a move.
bindings() { kubectl get rolebinding -n "$1" -o name | sed -n 's|.*/elpio-tenant-||p' | sort | tr '\n' ' '; }
bound_to() { [ "$(bindings "$1")" = "$2" ]; }
may_create() { # A "no" can come with its reason.
  local answer
  answer=$(kubectl auth can-i create deployments -n "$1" --as="$2" 2>/dev/null || true)
  echo "${answer%% *}"
}
# What a member with the role admin can do to keep a binding.
hold() { kubectl patch rolebinding elpio-tenant-edit -n held --type merge -p "{\"metadata\":{\"finalizers\":[$1]}}"; }
member() { # <tenant> <namespace> <role> <user...>
  local name=$1 home=$2 role=$3
  shift 3
  kubectl apply -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: $name }
spec: { namespace: $home, rbac: { role: $role, users: [$(IFS=,; echo "$*")] } }
EOF
}
member reduced reduced edit stays leaves
member mover first-home edit stays
member held held edit stays
until_ok 60 "reduced has its first role" bound_to reduced "edit "
until_ok 60 "mover has its first namespace" bound_to first-home "edit "
until_ok 60 "held has its first role" bound_to held "edit "
hold '"example.com/hold"'
[ "$(may_create reduced leaves)" = yes ] || fail "on $OLD, the member has no right to lose"
kubectl create rolebinding by-hand -n reduced --clusterrole=edit --user=other
kubectl label rolebinding by-hand -n reduced app.kubernetes.io/managed-by=elpio elpio.io/tenant=reduced
kubectl create configmap data -n first-home --from-literal=kept=yes
member reduced reduced view stays
member mover second-home edit stays
member held held view stays
until_ok 60 "reduced has its second role" kubectl get rolebinding/elpio-tenant-view -n reduced
until_ok 60 "mover has its second namespace" bound_to second-home "edit "
until_ok 60 "held has its second role" kubectl get rolebinding/elpio-tenant-view -n held
note "$ENGINE: on $OLD: bindings of reduced: $(bindings reduced), create for stays: $(may_create reduced stays), for leaves: $(may_create reduced leaves)"
sheet=$(kubectl get elpiotenant reduced mover -o jsonpath='{.items[*].metadata.generation}')
# A tenant whose spec asks for less on $OLD, one that will after the upgrade, and a Secret of someone else.
guarded() { # <tenant> <more or less>
  local more=''
  [ "$2" = less ] || more='resourceQuota: { pods: 20 }, limits: {}, secrets: [{ name: registry, data: { a: not-to-show } }],'
  kubectl apply -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: $1 }
spec: { $more networkIsolation: $([ "$2" = less ] && echo false || echo true) }
EOF
}
guards() { # what a tenant has of them: 4 when all are there
  kubectl get resourcequota/elpio-quota limitrange/elpio-limits networkpolicy/elpio-isolation secret/registry \
    -n "$1" -o name --ignore-not-found | wc -l | tr -d ' '
}
has_guards() { [ "$(guards "$1")" = "$2" ]; }
applied() { [ "$(tenant "$1" '{.metadata.generation}')" = "$(tenant "$1" '{.status.observedGeneration}')" ]; }
for name in shrunk shrinks; do
  guarded "$name" more
  until_ok 60 "$name has its four objects" has_guards "$name" 4
done
guarded shrunk less
until_ok 60 "the change of shrunk is applied" applied shrunk
note "$ENGINE: on $OLD: objects of shrunk that its spec no longer asks for: $(guards shrunk)"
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
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values \
  --set 'tenants.allowedNamespaces={green,later}' --wait --timeout 5m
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

step "A tenant has the binding of its spec, and no other that it made"
until_ok 120 "reduced only has the one of its role, without a change of its spec" bound_to reduced "view "
until_ok 60 "mover has none in its first namespace" bound_to first-home ""
[ "$(kubectl get elpiotenant reduced mover -o jsonpath='{.items[*].metadata.generation}')" = "$sheet" ] || fail "the spec of a tenant changed"
for user in stays leaves; do
  [ "$(may_create reduced "$user")" = no ] || fail "$user can still create a Deployment in reduced"
done
[ "$(may_create first-home stays)" = no ] || fail "stays can still create a Deployment in the first namespace"
[ "$(may_create second-home stays)" = yes ] || fail "stays has lost its right in the second namespace"
[ "$(kubectl auth can-i list deployments -n reduced --as=stays || true)" = yes ] || fail "stays cannot read in reduced"
[ "$(may_create reduced other)" = yes ] || fail "the binding made by hand is gone"
[ "$(field configmap/data '{.data.kept}' first-home)" = yes ] || fail "the first namespace of mover lost its data"
says_where() { [[ "$(tenant mover '{.status.ready} {.status.conditions[?(@.type=="Ready")].message}')" == "true "*"namespace first-home of an earlier spec"*"Deleting the tenant deletes it too"* ]]; }
until_ok 60 "the state of mover names its first namespace" says_where
not_ready() { [[ "$(tenant held '{.status.ready} {.status.conditions[?(@.type=="Ready")].message}')" == "false "*"held/elpio-tenant-edit"* ]]; }
until_ok 120 "held is not ready, and names the binding that a finalizer keeps" not_ready
note "$ENGINE: while a finalizer holds the earlier binding, create for stays: $(may_create held stays)"
hold ''
until_ok 30 "held only has the one of its role once the finalizer is gone" bound_to held "view "
lost() { [ "$(may_create held stays)" = no ]; }
until_ok 30 "stays cannot create a Deployment in held any more" lost
ready_again() { [ "$(tenant held '{.status.ready}')" = true ]; }
until_ok 150 "held is ready again" ready_again
note "$ENGINE: a tenant reduced and a tenant moved on $OLD only have the binding of their spec after the upgrade"

step "A tenant loses what a change of its spec takes off, and the upgrade takes nothing"
names_rest() { [[ "$(tenant shrunk '{.status.ready} {.status.conditions[?(@.type=="Ready")].message}')" == "true "*"still there and in force: LimitRange elpio-limits, NetworkPolicy elpio-isolation, ResourceQuota elpio-quota, Secret registry"* ]]; }
until_ok 120 "the state of shrunk names what $OLD left" names_rest
has_guards shrunk 4 || fail "the upgrade deleted objects of shrunk"
# The command of guides/upgrade.md, which must not show the secrets of a spec.
states=$(kubectl get elpiotenants -o custom-columns='TENANT:.metadata.name,STATE:.status.conditions[?(@.type=="Ready")].message')
[[ "$states" == *"shrunk "*"Secret registry"* ]] || fail "the command of the guide does not show the state of shrunk"
if [[ "$states" == *not-to-show* ]]; then fail "the command of the guide shows a secret"; fi
kubectl create secret generic by-hand -n shrinks --from-literal=a=1
kubectl label secret by-hand -n shrinks app.kubernetes.io/managed-by=elpio elpio.io/tenant=shrinks
# The change comes while the operator is down, and a finalizer holds the Secret at first.
kubectl patch secret registry -n shrinks --type merge -p '{"metadata":{"finalizers":["example.com/hold"]}}'
kubectl scale deploy/elpio-operator -n elpio-system --replicas=0
stopped() { local pods; pods=$(kubectl get pods -n elpio-system -l app=elpio-operator -o name) && [ -z "$pods" ]; }
until_ok 120 "the operator is down" stopped
guarded shrinks less
has_guards shrinks 4 || fail "someone else deleted objects of shrinks"
kubectl scale deploy/elpio-operator -n elpio-system --replicas=1
kubectl rollout status deploy/elpio-operator -n elpio-system --timeout=3m
until_ok 120 "only the Secret that is held is left" has_guards shrinks 1
held_back() { [[ "$(tenant shrinks '{.status.conditions[?(@.type=="SpecApplied")].message}')" == *"Secret registry, still there"* ]]; }
until_ok 60 "the state of shrinks names it" held_back
kubectl patch secret registry -n shrinks --type merge -p '{"metadata":{"finalizers":null}}'
until_ok 60 "nothing is left of what the change takes off" has_guards shrinks 0
until_ok 150 "the change of shrinks is applied" applied shrinks
kubectl get secret by-hand -n shrinks >/dev/null || fail "the Secret of someone else is gone"
note "$ENGINE: a change made while the operator was down deletes the four objects that it takes off, and the upgrade none"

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
