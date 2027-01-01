#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The published 0.1.0 with a service, a task, a tenant and a
#              function, upgraded by the steps of the changelog, then rolled back.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

OLD=0.1.0
SAMPLES=https://github.com/paketo-buildpacks/samples
SAMPLES_REV=fd643ee9d410f4aa702166b12272a067486e3e7e
[ "$VERSION" != "$OLD" ] || fail "the code under test still says $OLD: give the release branch"

redis() { kubectl exec -n "$NS" deploy/redis -- redis-cli "$@"; }
push() { local n; for n in $(seq "$1"); do redis RPUSH jobs "{\"n\": $n}" >/dev/null; done; }
queue_empty() { [ "$(redis LLEN jobs)" = "0" ]; }
no_dispatcher() { [ -z "$(kubectl get pods -n "$NS" -l app=worker -o name)" ]; }
pause_task() {
  kubectl annotate scaledobject/worker -n "$NS" --overwrite autoscaling.keda.sh/paused-replicas=0
  until_ok 120 "the dispatcher is stopped" no_dispatcher
}
resume_task() { kubectl annotate scaledobject/worker -n "$NS" autoscaling.keda.sh/paused-replicas-; }
dispatcher() {
  kubectl patch elpiotask worker -n "$NS" --type merge \
    -p "{\"spec\":{\"dispatcherImage\":\"ghcr.io/altikva/elpio-dispatcher:$1\"}}"
  until_ok 90 "the dispatcher is set to $1" \
    is deploy/worker '{.spec.template.spec.containers[0].image}' "ghcr.io/altikva/elpio-dispatcher:$1"
}
drained() {
  until_ok 240 "$1: every message left the queue" queue_empty
  sleep 5
  [ "$(redis LLEN jobs)" = "0" ] || fail "$1: a message came back to the queue"
  [ "$(redis LLEN jobs:dead)" = "0" ] || fail "$1: a message was dead-lettered"
}
# What the handler received, counted by the program that receives it.
expect_received() {
  local count
  count=$(redis GET received | tr -dc '0-9')
  [ "$count" = "$1" ] || fail "$2: the handler received ${count:-0} messages, expected $1"
  echo "ok: $2: $1 messages received in all"
}
# The task without a port has a queue and a count of its own.
portless_received() { [ "$(redis GET received-portless | tr -dc '0-9')" = "$1" ]; }
one_portless() { [ "$(kubectl get pods -n "$NS" -l app=portless -o jsonpath='{.items[*].spec.containers[0].image}')" = "ghcr.io/altikva/elpio-dispatcher:$VERSION" ]; }
portless_state() { field elpiotask/portless "{.status.conditions[?(@.type==\"Ready\")].$1}"; }
portless_is() { [ "$(portless_state reason)" = "$1" ]; }
portless_told() { [[ "$(portless_state message)" == *"host:port"*"no change to this task is applied"*"still reads the queue at its previous address"* ]]; }
UIDS='{range .items[*]}{.metadata.namespace}/{.kind}/{.metadata.name} {.metadata.uid}{"\n"}{end}'
identities() {
  kubectl get elpiotenants -o jsonpath="$UIDS"
  kubectl get esvc,efn,elpiotasks,ksvc,scaledobject -n "$NS" -o jsonpath="$UIDS"
  kubectl get deploy -n "$NS" -l elpio.io/task -o jsonpath="$UIDS"
  kubectl get ns --field-selector metadata.name=team -o jsonpath="$UIDS"
  kubectl get sa,role,rolebinding,resourcequota,limitrange,networkpolicy -n team -o jsonpath="$UIDS"
}
# Every object of the first list is still there, with the same identity.
kept() {
  identities | sort >"$WORK/now"
  comm -23 "$WORK/before" "$WORK/now" >"$WORK/lost"
  [ ! -s "$WORK/lost" ] || fail "$1: lost or recreated: $(tr '\n' ' ' <"$WORK/lost")"
  echo "ok: $1: nothing lost, nothing recreated; new objects:"
  comm -13 "$WORK/before" "$WORK/now"
}
# Ask the service every second until told to stop.
start_probe() {
  kubectl exec -n "$NS" client -- sh -c "rm -f /tmp/stop /tmp/codes; (while [ ! -f /tmp/stop ]; do
    curl -s -o /dev/null -m 30 -w '%{http_code}\n' http://hello.$NS.svc.cluster.local >>/tmp/codes; sleep 1; done) >/dev/null 2>&1 &"
}
stop_probe() {
  local all bad
  kubectl exec -n "$NS" client -- touch /tmp/stop
  all=$(kubectl exec -n "$NS" client -- sh -c 'wc -l </tmp/codes' | tr -d ' ')
  bad=$(kubectl exec -n "$NS" client -- sh -c 'grep -vc "^200$" /tmp/codes || true' | tr -d ' ')
  [ "$all" -gt 0 ] || fail "$1: the service was never asked"
  note "$1: $all requests to the service, $bad without a 200"
  [ "$bad" = "0" ] || fail "$1: the service stopped answering during the switch"
}

step "The KEDA engine, RabbitMQ and NATS, on a cluster of their own"
CLUSTER=elpio-checks-queues bash "$(dirname "$0")/upgrade-queues.sh"
kind delete cluster --name elpio-checks-queues

step "Cluster, Knative, KEDA, Tekton, cert-manager"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
local_registry
install_serving
install_tekton
install_cert_manager

step "Elpio $OLD, as published"
mkdir "$WORK/old"
git -C "$PRODUCT_DIR" archive "v$OLD" deploy | tar -x -C "$WORK/old"
helm install elpio "$WORK/old/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set functions.enabled=true --wait --timeout 5m
kubectl get pods -n elpio-system \
  -o jsonpath='{range .items[*]}{.spec.containers[0].image} {.status.containerStatuses[0].imageID}{"\n"}{end}'
# The function runs in the namespace of its pipeline.
kubectl apply -n "$NS" -f "$WORK/old/deploy/tekton"

step "A service, a task, a tenant and a function on $OLD"
start_client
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
# Counts the messages it receives, so that a lost or doubled one shows.
apiVersion: v1
kind: ConfigMap
metadata: { name: counter }
data:
  counter.py: |
    import http.server, socket
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            key = b"received-portless" if b"portless" in body else b"received"
            with socket.create_connection(("redis", 6379)) as s:
                s.sendall(b"INCR " + key + b"\r\n"); s.recv(64)
            self.send_response(200); self.end_headers()
    http.server.ThreadingHTTPServer(("", 8080), Handler).serve_forever()
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: counter }
spec:
  selector: { matchLabels: { app: counter } }
  template:
    metadata: { labels: { app: counter } }
    spec:
      containers:
        - name: counter
          image: python:3.12-alpine
          command: [python, /src/counter.py]
          volumeMounts: [{ name: src, mountPath: /src }]
      volumes: [{ name: src, configMap: { name: counter } }]
---
apiVersion: v1
kind: Service
metadata: { name: counter }
spec: { selector: { app: counter }, ports: [{ port: 80, targetPort: 8080 }] }
---
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: hello }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "$OLD" }]
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: worker }
spec:
  broker: { type: redis, address: "redis.$NS.svc.cluster.local:6379" }
  queue: jobs
  handlerService: counter
  dispatcherImage: ghcr.io/altikva/elpio-dispatcher:$OLD
---
# Without a port: $OLD ran it at one replica, $VERSION refuses it.
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: portless }
spec:
  broker: { type: redis, address: "redis.$NS.svc.cluster.local" }
  queue: portless
  handlerService: counter
  minReplicas: 1
  dispatcherImage: ghcr.io/altikva/elpio-dispatcher:$OLD
---
apiVersion: elpio.io/v1alpha1
kind: ElpioFunction
metadata: { name: fn }
spec:
  runtime: python
  image: $REG/fn:check
  source: { git: { url: "$SAMPLES", revision: $SAMPLES_REV, subPath: python/pip } }
EOF
kubectl apply -f - <<'EOF'
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: team }
spec:
  rbac: { role: edit, groups: [devs] }
  resourceQuota: { cpu: "2", memory: 2Gi, pods: 10 }
  limits: {}
EOF
kubectl wait deploy/redis deploy/counter -n "$NS" --for=condition=Available --timeout=3m
until_ok 300 "the service answers on $OLD" answers hello / "Hello $OLD"
until_ok 60 "the tenant is there" kubectl get rolebinding,resourcequota,limitrange -n team
until_ok 60 "the task is reconciled" kubectl get scaledobject/worker -n "$NS"
push 3
drained "$OLD"
expect_received 3 "$OLD"
redis RPUSH portless '{"portless": 1}' >/dev/null
until_ok 180 "a task without a port works on $OLD" portless_received 1
for _ in $(seq 100); do
  phase=$(field efn/fn '{.status.phase}')
  case "$phase" in BuildFailed | Ready) break ;; esac
  sleep 5
done
note "the function on $OLD ends in phase ${phase:-none}"
identities | sort >"$WORK/before"
cat "$WORK/before"
revision=$(field ksvc/hello '{.status.latestReadyRevisionName}')

step "Upgrade to $VERSION, by the changelog"
load_product_images
pause_task
push 4
start_probe
kubectl apply -f "$PRODUCT_DIR/deploy/crds"
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system \
  --reuse-values --wait --timeout 5m
kubectl apply -n "$NS" -f "$PRODUCT_DIR/deploy/tekton"
operator=$(field deploy/elpio-operator '{.spec.template.spec.containers[0].image}' elpio-system)
[ "$operator" = "ghcr.io/altikva/elpio:$VERSION" ] || fail "the operator runs $operator"
dispatcher "$VERSION"
sleep 45
stop_probe "upgrade"

step "After the upgrade"
kept "upgrade"
now=$(field ksvc/hello '{.status.latestReadyRevisionName}')
note "revision of the service: $revision before, $now after"
answers hello / "Hello $OLD" || fail "the service does not answer after the upgrade"
until_ok 60 "the service is Ready" is esvc/hello '{.status.ready}' true
expect_received 3 "while the dispatcher is stopped"
resume_task
drained "$VERSION"
expect_received 7 "$VERSION"
kubectl patch esvc hello -n "$NS" --type merge -p "{\"spec\":{\"env\":[{\"name\":\"TARGET\",\"value\":\"$VERSION\"}]}}"
until_ok 180 "a change to the service goes through" answers hello / "Hello $VERSION"

step "The task without a port, after the upgrade"
until_ok 60 "it is refused" portless_is InvalidAddress
until_ok 30 "its state says what to write, that changes wait, and that its dispatcher goes on" portless_told
redis RPUSH portless '{"portless": 2}' >/dev/null
until_ok 180 "its dispatcher still handles a message" portless_received 2
image='{.spec.template.spec.containers[0].image}'
kubectl patch elpiotask portless -n "$NS" --type merge \
  -p "{\"spec\":{\"dispatcherImage\":\"ghcr.io/altikva/elpio-dispatcher:$VERSION\"}}"
sleep 30
is deploy/portless "$image" "ghcr.io/altikva/elpio-dispatcher:$OLD" || fail "a refused task was changed"
kubectl patch elpiotask portless -n "$NS" --type merge \
  -p "{\"spec\":{\"broker\":{\"address\":\"redis.$NS.svc.cluster.local:6379\"}}}"
until_ok 60 "with its port, the change goes through" is deploy/portless "$image" "ghcr.io/altikva/elpio-dispatcher:$VERSION"
until_ok 120 "and it is ready" portless_is Reconciled
# A dispatcher of $OLD that is stopping could take the message with it.
until_ok 120 "and only the new dispatcher is left" one_portless
redis RPUSH portless '{"portless": 3}' >/dev/null
until_ok 180 "and it handles a message" portless_received 3
note "a Redis task without a port runs on $OLD; on $VERSION it is refused, says what to write, and its dispatcher goes on until the port is there"
# It has nothing to show in the way back.
kubectl delete elpiotask portless -n "$NS" --wait
sed -i '/\/portless /d' "$WORK/before"

step "The function that $OLD could not run"
kubectl patch efn fn -n "$NS" --type merge -p '{"spec":{"source":{"git":{"subPath":"nodejs/npm"}}}}'
generation=$(field efn/fn '{.metadata.generation}')
until_ok 1200 "the function is built and published" is efn/fn '{.status.publishedGeneration}' "$generation"
until_ok 300 "the function answers" answers fn /actuator/health '"status":"UP"'

step "Back to $OLD"
pause_task
push 2
start_probe
# Helm 4 cannot go back from two webhooks in one object, as 0.3.3 to 0.3.6 have them: the
# known way around. The rollback makes the object again.
kubectl delete mutatingwebhookconfiguration elpio-service-defaults
helm rollback elpio 1 -n elpio-system --wait --timeout 5m
dispatcher "$OLD"
sleep 45
stop_probe "rollback"
kept "rollback"
answers hello / "Hello $VERSION" || fail "the service does not answer after the rollback"
resume_task
drained "back on $OLD"
expect_received 9 "back on $OLD"
kubectl patch esvc hello -n "$NS" --type merge -p '{"spec":{"env":[{"name":"TARGET","value":"back"}]}}'
until_ok 180 "a change to the service goes through on $OLD" answers hello / "Hello back"
answers fn /actuator/health '"status":"UP"' || fail "the function built by $VERSION no longer answers"
# The command above also takes away the check of the services: see that it is back, and that it answers.
webhook_back() {
  [ "$(kubectl get mutatingwebhookconfiguration elpio-service-defaults -o jsonpath='{.webhooks[*].name}')" = services.elpio.io ] &&
    [ -n "$(kubectl get mutatingwebhookconfiguration elpio-service-defaults -o jsonpath='{.webhooks[0].clientConfig.caBundle}')" ]
}
until_ok 60 "back on $OLD: elpio-service-defaults is there again, with its authority" webhook_back
printf '{"apiVersion":"elpio.io/v1alpha1","kind":"ElpioService","metadata":{"name":"after-rollback"},"spec":{"image":{"repository":"ghcr.io/knative/helloworld-go","tag":"latest"}}}' |
  kubectl create -n "$NS" -f -
until_ok 180 "back on $OLD: a new service is accepted and ready" is elpioservice/after-rollback '{.status.ready}' true
kubectl delete elpioservice after-rollback -n "$NS" --timeout=60s
note "after the rollback the function still answers; its phase is $(field efn/fn '{.status.phase}')"
echo "Upgrade and rollback went as expected."

step "The same upgrade with the command line, on a cluster of its own"
kind delete cluster --name "$CLUSTER"
CLUSTER=elpio-checks-cli bash "$(dirname "$0")/upgrade-cli.sh"
