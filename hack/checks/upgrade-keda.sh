#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Services of the published 0.2.0 on the KEDA engine, with the KEDA
#              of its README. KEDA, then the HTTP add-on, then Elpio are
#              upgraded while requests go on. Then Elpio is rolled back, and
#              last runs without the kind that the HTTP add-on 1.0 removes.
#
#   PRODUCT_DIR=. KEDA_HTTP_VERSION=0.16.0 hack/checks/upgrade-keda.sh
#
# Needs docker, kind, kubectl, helm, and the tag of the old version in the clone.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

OLD=0.2.0
OLD_KEDA=2.15.1
# Before InterceptorRoute.
OLD_KEDA_HTTP=0.13.0
KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.0}"
PROXY=http://keda-add-ons-http-interceptor-proxy.keda:8080
NEW_IMAGE=ghcr.io/altikva/elpio:candidate
SLEEPERS="nap1 nap2 nap3 nap4 nap5 nap6"
# At rest from the start: one to time a wake-up on the old version, one for later.
SERVICES="steady busy first later $SLEEPERS"

service() { # <name> <minScale>
  cat <<EOF
---
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: $1 }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  port: 8080
  env: [{ name: TARGET, value: $1 }]
  scaling: { minScale: $2, maxScale: 5, target: 100, metric: concurrency }
EOF
}
# With a cpu metric: no part of it asks for a newer KEDA.
cpu_service() { # <name>
  cat <<EOF
---
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: $1 }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  port: 8080
  resources: { requests: { cpu: 50m } }
  scaling: { minScale: 1, maxScale: 3, target: 80, metric: cpu }
EOF
}
install_keda() { # <version>
  # KEDA writes its certificate in objects of this file.
  kubectl apply --server-side --force-conflicts \
    -f "https://github.com/kedacore/keda/releases/download/v$1/keda-$1.yaml" >/dev/null
  local deploy
  for deploy in $(kubectl get deploy -n keda -o name); do
    kubectl rollout status "$deploy" -n keda --timeout=5m
  done
}
install_http() { # <version>
  helm upgrade --install keda-add-ons-http keda-add-ons-http --repo https://kedacore.github.io/charts \
    --version "$1" -n keda --wait --timeout 5m >"$WORK/helm" || { cat "$WORK/helm"; fail "HTTP add-on $1"; }
}
operator_logs() { kubectl logs -n elpio-system deploy/elpio-operator --tail="${1:-40}"; }
applied() { is "elpioservice/$1" '{.status.conditions[?(@.type=="SpecApplied")].status}' True; }
trigger() { field "scaledobject/$1" "{.spec.triggers[0].metadata.$2}"; }
owner() { field "scaledobject/$1" '{.metadata.ownerReferences[*].kind}'; }
is_new() {
  [ "$(trigger "$1" interceptorRoute)" = "$1" ] && [ "$(owner "$1")" = ElpioService ] &&
    [ -z "$(field "httpscaledobject/$1" '{.metadata.name}')" ] && is "scaledobject/$1" "$READY" True &&
    is "scaledobject/$1" '{.status.externalMetricNames[*]}' "s0-http_$1_concurrency" &&
    is "elpioservice/$1" '{.status.ready}' true
}
is_old() {
  [ "$(trigger "$1" httpScaledObject)" = "$1" ] && [ "$(owner "$1")" = HTTPScaledObject ] &&
    is "httpscaledobject/$1" "$READY" True && is "scaledobject/$1" "$READY" True
}
READY='{.status.conditions[?(@.type=="Ready")].status}'
all_are() { local name; for name in $SERVICES; do "$1" "$name" || return 1; done; }
one_autoscaler() {
  local name count
  for name in $SERVICES; do
    count=$(kubectl get hpa -n "$NS" -o jsonpath='{range .items[*]}{.spec.scaleTargetRef.name}{"\n"}{end}' | grep -cx "$name" || true)
    [ "$count" = 1 ] || fail "$1: $count autoscalers for $name"
  done
  echo "ok: $1: one autoscaler for each service"
}
replicas() { field "deploy/$1" '{.spec.replicas}'; }
at_rest() { [ "$(replicas "$1")" = 0 ] && [ -z "$(field "deploy/$1" '{.status.replicas}')" ]; }

# One request through the interceptor: "<status code> <seconds>".
wake() { ask -o /dev/null -m 120 -w '%{http_code} %{time_total}' -H "Host: ${2:-$1.$NS}" "$PROXY" || true; }
wakes() { # <name> <when>
  local got
  got=$(wake "$1")
  note "$2: $1 woken from zero: $got s"
  [ "${got%% *}" = 200 ] || fail "$2: $1 did not wake up"
}

# Requests all the time to the two services that run, and their pods twice a second.
start_traffic() {
  kubectl exec -n "$NS" client -- sh -c "rm -f /tmp/stop /tmp/to-*
    for name in steady busy; do
      (while [ ! -f /tmp/stop ]; do
        curl -s -o /dev/null -m 60 -w '%{http_code} %{time_total}\n' -H \"Host: \$name.$NS\" $PROXY >>/tmp/to-\$name; sleep 0.1
      done; touch /tmp/to-\$name.over) >/dev/null 2>&1 &
    done"
  : >"$WORK/pods"
  (while :; do
    # A read that fails says nothing about the pods.
    kubectl get deploy steady busy -n "$NS" \
      -o jsonpath='{range .items[*]}{.metadata.name} {.spec.replicas} {.status.readyReplicas}{"\n"}{end}' \
      >>"$WORK/pods" 2>/dev/null || echo failed >>"$WORK/pods"
    sleep 0.5
  done) &
  SAMPLER=$!
}
# "told": an interruption is written, not judged. It is not one of Elpio.
stop_traffic() { # <when> [told]
  local judge=fail name floor least codes slowest reads
  [ "${2:-}" != told ] || judge=note
  kubectl exec -n "$NS" client -- touch /tmp/stop
  # The last request too: one that hangs is written down only when it gives up.
  until_ok 90 "the last requests are over" kubectl exec -n "$NS" client -- \
    test -f /tmp/to-steady.over -a -f /tmp/to-busy.over
  sleep 2
  kill "$SAMPLER"; wait "$SAMPLER" 2>/dev/null || true
  reads=$(grep -c '^steady' "$WORK/pods" || true)
  [ "$reads" -gt 20 ] || fail "$1: the pods were read $reads times only"
  for name in steady busy; do
    codes=$(kubectl exec -n "$NS" client -- cut -d' ' -f1 "/tmp/to-$name" | sort | uniq -c | awk '{print $1 " x " $2}' | paste -sd, -)
    slowest=$(kubectl exec -n "$NS" client -- cut -d' ' -f2 "/tmp/to-$name" | sort -n | tail -1)
    floor=1; [ "$name" = busy ] || floor=2
    least=$(awk -v n="$name" '$1 == n { v = ($3 == "" ? 0 : $3); if ($2 < v) v = $2; if (m == "" || v < m) m = v } END { print m }' "$WORK/pods")
    note "$1: $name: requests $codes, slowest $slowest s, fewest ready pods $least in $reads reads"
    [[ "$codes" =~ ^[0-9]+\ x\ 200$ ]] || "$judge" "$1: $name lost requests"
    [ "$least" -ge "$floor" ] || "$judge" "$1: $name went down to $least pods"
  done
}

# Requests need a pod of busy: it goes to rest when no traffic comes. Wake it from zero when it
# had no traffic for some minutes: KEDA counts the five minutes of rest from the last load it saw,
# a single short request can escape it, and the pod would then go in the middle of the step.
wake_busy() {
  wake busy >/dev/null
  until_ok 60 "busy runs" is deploy/busy '{.status.readyReplicas}' 1
}

step "Cluster, KEDA $OLD_KEDA and its HTTP add-on $OLD_KEDA_HTTP"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_keda "$OLD_KEDA"
install_http "$OLD_KEDA_HTTP"
docker build -q -t "$NEW_IMAGE" -f "$PRODUCT_DIR/Dockerfile" "$PRODUCT_DIR"
kind load docker-image "$NEW_IMAGE" --name "$CLUSTER"

step "Elpio $OLD, as published, with ten services"
mkdir "$WORK/old"
git -C "$PRODUCT_DIR" archive "v$OLD" deploy | tar -x -C "$WORK/old"
helm install elpio "$WORK/old/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set engine=keda --set webhook.enabled=false --wait --timeout 5m >/dev/null
start_client
{ service steady 2; for name in ${SERVICES#steady }; do service "$name" 0; done; } | kubectl apply -n "$NS" -f -
until_ok 180 "every service has the objects of $OLD" all_are is_old
kubectl rollout status deploy/steady -n "$NS" --timeout=3m
for name in later first $SLEEPERS; do until_ok 60 "$name rests at zero" at_rest "$name"; done
wakes first "on $OLD"

told() { [ "$(field elpioservice/later '{.status.conditions[?(@.type=="SpecApplied")].reason}')" = "$1" ]; }
# What a write would change: a wake-up does not.
of_the_old() {
  kubectl get httpscaledobject,scaledobject -n "$NS" -o jsonpath='{range .items[*]}{.kind}/{.metadata.name} {.metadata.uid} {.metadata.generation} {.metadata.ownerReferences[*].uid} {.metadata.annotations}{"\n"}{end}'
}
untouched() { # <reason> <what of_the_old gave before>
  until_ok 90 "the service tells $1" told "$1"
  field elpioservice/later '{.status.conditions[?(@.type=="SpecApplied")].message}'; echo
  [ "$(of_the_old)" = "$2" ] || { of_the_old; echo "before: $2"; fail "something was touched"; }
  # KEDA can say Unknown for a moment after a wake-up.
  until_ok 60 "the objects of $OLD are ready" all_are is_old
  [ -z "$(kubectl get interceptorroute -n "$NS" -o name 2>/dev/null)" ] || fail "a route was made"
}

step "The code under test on KEDA $OLD_KEDA: a request metric is refused, a cpu metric is served"
kubectl apply -f "$PRODUCT_DIR/deploy/crds" >/dev/null
upgrade() {
  helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --set engine=keda \
    --set webhook.enabled=false --set image.tag=candidate "$@" --wait --timeout 3m >/dev/null
}
before=$(of_the_old)
upgrade
untouched KedaVersion "$before"
cpu_service steadycpu | kubectl apply -n "$NS" -f -
until_ok 120 "a service with a cpu metric is ready on KEDA $OLD_KEDA" is elpioservice/steadycpu '{.status.ready}' true
applied steadycpu || fail "steadycpu is not applied"
wakes later "on the objects of $OLD, with an operator that refuses them"
kubectl delete elpioservice steadycpu -n "$NS" --timeout=60s
helm rollback elpio 1 -n elpio-system --wait --timeout 3m >/dev/null

step "KEDA $KEDA_VERSION, then the HTTP add-on $KEDA_HTTP_VERSION, under Elpio $OLD"
wake_busy
start_traffic
install_keda "$KEDA_VERSION"
until_ok 180 "the objects of $OLD are ready on KEDA $KEDA_VERSION" all_are is_old
sleep 20
stop_traffic "KEDA $OLD_KEDA to $KEDA_VERSION" told
wake_busy
start_traffic
install_http "$KEDA_HTTP_VERSION"
until_ok 180 "the objects of $OLD are ready on the HTTP add-on $KEDA_HTTP_VERSION" all_are is_old
sleep 20
stop_traffic "HTTP add-on $OLD_KEDA_HTTP to $KEDA_HTTP_VERSION" told
one_autoscaler "on $OLD, after KEDA and the add-on"
for name in busy later first $SLEEPERS; do until_ok 480 "$name rests at zero" at_rest "$name"; done
wakes first "on $OLD, after KEDA and the add-on"

step "The code under test refuses another address of the scaler, and touches nothing"
before=$(of_the_old)
upgrade --set keda.httpScaler=elsewhere.keda:9090
untouched ScalerAddress "$before"

step "The take-over, with requests all along"
wake_busy
start_traffic
sleep 5
# Wake each of these a little later after the add-on is asked to let go of it.
for name in $SLEEPERS; do
  (
    until [ "$(field "httpscaledobject/$name" '{.metadata.annotations.httpscaledobject\.keda\.sh/orphan-scaledobject}')" = true ] ||
      [ -n "$(trigger "$name" interceptorRoute)" ]; do sleep 0.1; done
    sleep "0.$((${name#nap} * 15 - 10))"
    wake "$name" >"$WORK/$name"
  ) &
  echo $! >>"$WORK/waking"
done
upgrade
until_ok 180 "every service has the new objects" all_are is_new
while read -r pid; do wait "$pid"; done <"$WORK/waking"
sleep 20
stop_traffic "take-over"
for name in $SLEEPERS; do
  note "take-over: $name woken meanwhile: $(cat "$WORK/$name") s"
  [ "$(cut -d' ' -f1 "$WORK/$name")" = 200 ] || fail "$name lost the request that woke it"
done
all_are applied || fail "SpecApplied is not True everywhere"
one_autoscaler "after the take-over"
at_rest later || fail "the service at rest did not stay so"
wakes later "after the take-over"

step "Back to zero, then a wake-up"
until_ok 480 "first is back at zero" at_rest first
until_ok 240 "later is back at zero" at_rest later
wakes first "after a rest on the new objects"

step "Back to $OLD"
until_ok 480 "busy rests at zero" at_rest busy
wake_busy
start_traffic
helm rollback elpio 1 -n elpio-system --wait --timeout 3m >/dev/null
until_ok 180 "every service has the objects of $OLD again" all_are is_old
# By hand, as the changelog says: this version does not know them, and they come first.
kubectl delete interceptorroute -n "$NS" -l app.kubernetes.io/managed-by=elpio
sleep 20
stop_traffic "back to $OLD"
one_autoscaler "back to $OLD"
wakes later "back to $OLD"
kubectl patch elpioservice steady -n "$NS" --type=merge -p '{"spec":{"ingress":{"host":"moved.example.com"}}}'
moved() { [[ "$(wake steady moved.example.com)" == 200* ]]; }
until_ok 90 "a host changed on $OLD is served" moved

step "Forward again, then without the kind that the add-on 1.0 removes"
upgrade
until_ok 180 "every service has the new objects again" all_are is_new
kubectl delete crd httpscaledobjects.http.keda.sh
kubectl rollout restart deploy/elpio-operator -n elpio-system
kubectl rollout status deploy/elpio-operator -n elpio-system --timeout=2m
service fresh 0 | kubectl apply -n "$NS" -f -
until_ok 90 "a new service is applied without the previous kind" applied fresh
until_ok 90 "the new service is ready" is_new fresh
wakes fresh "without the previous kind"
wakes nap1 "without the previous kind"
kubectl patch elpioservice nap2 -n "$NS" --type=merge -p '{"spec":{"scaling":{"target":50}}}'
changed() {
  is interceptorroute/nap2 '{.spec.scalingMetric.concurrency.targetValue}' 50 &&
    is hpa/keda-hpa-nap2 '{.spec.metrics[0].external.target.averageValue}' 50
}
until_ok 90 "a change is applied without the previous kind" changed
kubectl delete elpioservice fresh -n "$NS" --timeout=60s
gone() {
  local kind
  for kind in deploy scaledobject interceptorroute; do [ -z "$(field "$kind/fresh" '{.metadata.name}')" ] || return 1; done
}
until_ok 90 "a deleted service leaves nothing" gone

kind delete cluster --name "$CLUSTER"
note "KEDA $KEDA_VERSION, HTTP add-on $KEDA_HTTP_VERSION: taken over, rolled back, and run without the previous kind"
