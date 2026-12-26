#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The published 0.1.0 on the KEDA engine, with two services, a
#              RabbitMQ task and a NATS task, upgraded then rolled back.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

OLD=0.1.0
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.0}"
PROXY=http://keda-add-ons-http-interceptor-proxy.keda:8080

# queues <publish|dead|setup> <rabbit|nats> <queue> [id...]
queues() { kubectl exec -i -n "$NS" tools -- python - "$@" <"$WORK/queues.py"; }
# What the handler received under a prefix: "<distinct> <total>".
received() { ask "http://counter.$NS.svc.cluster.local/$1"; }
got() { [ "$(received "$1" | cut -d' ' -f1)" = "$2" ]; }
dispatchers() {
  local kind image="ghcr.io/altikva/elpio-dispatcher:$1"
  for kind in rabbit nats; do
    kubectl patch elpiotask "$kind" -n "$NS" --type merge -p "{\"spec\":{\"dispatcherImage\":\"$image\"}}"
    until_ok 90 "the $kind dispatcher is set to $1" is "deploy/$kind" '{.spec.template.spec.containers[0].image}' "$image"
    kubectl rollout status "deploy/$kind" -n "$NS" --timeout=4m
  done
}
expect() {
  local kind
  for kind in rabbit nats; do
    until_ok 180 "$2: the handler received the $1 $kind messages" got "$kind-" "$1"
    echo "ok: $2: $kind: distinct and total deliveries: $(received "$kind-")"
  done
}
# Whether KEDA starts a dispatcher that rests at zero, told and not judged.
from_zero() {
  local kind told=""
  sleep 60
  for kind in rabbit nats; do
    told="$told; $kind delivered $(received "zero-$kind" | cut -d' ' -f1) of 1, ScaledObject ready: $(field "scaledobject/zero-$kind" '{.status.conditions[?(@.type=="Ready")].status} {.status.conditions[?(@.type=="Ready")].message}')"
  done
  note "$1: tasks that rest at zero$told"
}
via_proxy() { ask -H "Host: hello.$NS" "$PROXY" | grep -q "$1"; }
UIDS='{range .items[*]}{.kind}/{.metadata.name} {.metadata.uid}{"\n"}{end}'
identities() {
  kubectl get esvc,elpiotasks,scaledobject,httpscaledobject -n "$NS" -o jsonpath="$UIDS"
  kubectl get deploy,svc -n "$NS" -l app.kubernetes.io/managed-by=elpio -o jsonpath="$UIDS"
}
kept() {
  identities | sort >"$WORK/now"
  comm -23 "$WORK/before" "$WORK/now" >"$WORK/lost"
  [ ! -s "$WORK/lost" ] || fail "$1: lost or recreated: $(tr '\n' ' ' <"$WORK/lost")"
  echo "ok: $1: nothing lost, nothing recreated"
}
start_probe() {
  kubectl exec -n "$NS" client -- sh -c "rm -f /tmp/stop /tmp/codes-*
    (while [ ! -f /tmp/stop ]; do curl -s -o /dev/null -m 60 -w '%{http_code}\n' -H 'Host: hello.$NS' $PROXY >>/tmp/codes-hello; sleep 1; done) >/dev/null 2>&1 &
    (while [ ! -f /tmp/stop ]; do curl -s -o /dev/null -m 60 -w '%{http_code}\n' http://steady.$NS:8080 >>/tmp/codes-steady; sleep 1; done) >/dev/null 2>&1 &"
}
stop_probe() {
  local name codes told=""
  kubectl exec -n "$NS" client -- touch /tmp/stop
  sleep 3
  for name in hello steady; do
    codes=$(kubectl exec -n "$NS" client -- sort /tmp/codes-$name | uniq -c | awk '{print $1 " x " $2}' | paste -sd, -)
    told="$told; $name: ${codes:-none}"
    case "$codes" in *" x 200") ;; *) broken="${broken:-} $1/$name" ;; esac
    case "$codes" in *,*) broken="${broken:-} $1/$name" ;; esac
  done
  note "$1: status codes of the requests$told"
}

cat >"$WORK/queues.py" <<'E2'
import asyncio, json, sys

action, kind, queue, *ids = sys.argv[1:]


def rabbit():
    import pika

    channel = pika.BlockingConnection(pika.ConnectionParameters(host="rabbitmq")).channel()
    for name in (queue, queue + ".dead"):
        channel.queue_declare(queue=name, durable=True)
    for i in ids:
        channel.basic_publish(exchange="", routing_key=queue, body=json.dumps({"id": i}))
    if action == "dead":
        print(channel.queue_declare(queue=queue + ".dead", passive=True).method.message_count)


async def nats():
    import nats as client

    connection = await client.connect("nats://nats:4222")
    stream = connection.jetstream()
    if action == "setup":
        await stream.add_stream(name=queue, subjects=[queue, queue + ".dead"])
    for i in ids:
        await stream.publish(queue, json.dumps({"id": i}).encode())
    if action == "dead":
        info = await stream.stream_info(queue, subjects_filter=queue + ".dead")
        print((info.state.subjects or {}).get(queue + ".dead", 0))
    await connection.close()


rabbit() if kind == "rabbit" else asyncio.run(nats())
E2

step "Cluster, KEDA and its HTTP add-on, cert-manager"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
helm upgrade --install keda-add-ons-http keda-add-ons-http --repo https://kedacore.github.io/charts \
  --version "$KEDA_HTTP_VERSION" -n keda --wait --timeout 5m >/dev/null
install_cert_manager
load_product_images

step "Elpio $OLD, as published, on the KEDA engine"
mkdir "$WORK/old"
git -C "$PRODUCT_DIR" archive "v$OLD" deploy | tar -x -C "$WORK/old"
helm install elpio "$WORK/old/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set engine=keda --wait --timeout 5m

step "The brokers, the handler and the clients"
start_client
kubectl run tools -n "$NS" --image="ghcr.io/altikva/elpio-dispatcher:$VERSION" --restart=Never --command -- sleep infinity
kubectl apply -n "$NS" -f - <<'EOF'
apiVersion: apps/v1
kind: Deployment
metadata: { name: rabbitmq }
spec:
  selector: { matchLabels: { app: rabbitmq } }
  template:
    metadata: { labels: { app: rabbitmq } }
    spec:
      # A service named rabbitmq would set RABBITMQ_* variables the server reads.
      enableServiceLinks: false
      containers:
        - name: rabbitmq
          image: rabbitmq:3.13-alpine
          readinessProbe: { tcpSocket: { port: 5672 }, periodSeconds: 3 }
---
apiVersion: v1
kind: Service
metadata: { name: rabbitmq }
spec: { selector: { app: rabbitmq }, ports: [{ port: 5672 }] }
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: nats }
spec:
  selector: { matchLabels: { app: nats } }
  template:
    metadata: { labels: { app: nats } }
    spec:
      containers:
        - name: nats
          image: nats:2.10-alpine
          args: [-js, -m, "8222"]
          readinessProbe: { tcpSocket: { port: 4222 }, periodSeconds: 3 }
---
apiVersion: v1
kind: Service
metadata: { name: nats }
spec:
  selector: { app: nats }
  ports: [{ name: client, port: 4222 }, { name: monitor, port: 8222 }]
---
# Remembers each message id. Those that start with "bad" are always refused.
apiVersion: v1
kind: ConfigMap
metadata: { name: counter }
data:
  counter.py: |
    import collections, http.server, json
    seen = collections.Counter()
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            seen[body["id"]] += 1
            self.send_response(500 if body["id"].startswith("bad") else 200); self.end_headers()
        def do_GET(self):
            hits = [n for i, n in seen.items() if i.startswith(self.path[1:])]
            self.send_response(200); self.end_headers()
            self.wfile.write(f"{len(hits)} {sum(hits)}".encode())
        def log_message(self, *args): pass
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
          readinessProbe: { tcpSocket: { port: 8080 }, periodSeconds: 3 }
          volumeMounts: [{ name: src, mountPath: /src }]
      volumes: [{ name: src, configMap: { name: counter } }]
---
apiVersion: v1
kind: Service
metadata: { name: counter }
spec: { selector: { app: counter }, ports: [{ port: 80, targetPort: 8080 }] }
EOF
kubectl wait deploy/rabbitmq deploy/nats deploy/counter -n "$NS" --for=condition=Available --timeout=4m
kubectl wait pod/tools -n "$NS" --for=condition=Ready --timeout=2m
for queue in jobs zero; do
  queues setup rabbit "$queue"
  queues setup nats "$queue"
done

step "Two services and the tasks on $OLD"
task() { # <name> <rabbitmq|nats> <port> <queue> <replicas at rest>
  cat <<EOF
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: $1 }
spec:
  broker: { type: $2, address: "$2.$NS.svc.cluster.local:$3" }
  queue: $4
  handlerService: counter
  minReplicas: $5
  dispatcherImage: ghcr.io/altikva/elpio-dispatcher:$OLD
EOF
}
{
  cat <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: hello }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "$OLD" }]
---
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: steady }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "$OLD" }]
  scaling: { minScale: 1, metric: cpu, target: 80 }
  resources: { requests: { cpu: 50m, memory: 32Mi } }
EOF
  task rabbit rabbitmq 5672 jobs 1
  task nats nats 4222 jobs 1
  task zero-rabbit rabbitmq 5672 zero 0
  task zero-nats nats 4222 zero 0
} | kubectl apply -n "$NS" -f -
until_ok 240 "the service woken by a request answers on $OLD" via_proxy "Hello $OLD"
until_ok 120 "the service scaled on CPU answers on $OLD" eval "ask http://steady.$NS:8080 | grep -q 'Hello $OLD'"
for kind in rabbit nats; do
  until_ok 120 "the $kind task is reconciled" kubectl get "scaledobject/$kind" "scaledobject/zero-$kind" -n "$NS"
  kubectl wait "deploy/$kind" -n "$NS" --for=condition=Available --timeout=4m
  queues publish "$kind" jobs "$kind-1" "$kind-2" "$kind-3"
  queues publish "$kind" zero "zero-$kind"
done
expect 3 "$OLD"
from_zero "$OLD"
identities | sort >"$WORK/before"
cat "$WORK/before"

step "Upgrade to $VERSION, with messages in the queues"
# A message the handler always refuses: $OLD tries it for ever, $VERSION sets it aside.
for kind in rabbit nats; do queues publish "$kind" jobs "bad-$kind"; done
sleep 3
start_probe
for kind in rabbit nats; do queues publish "$kind" jobs "$kind-4" "$kind-5"; done
kubectl apply -f "$PRODUCT_DIR/deploy/crds"
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values --wait --timeout 5m
[ "$(field deploy/elpio-operator '{.spec.template.spec.containers[0].image}' elpio-system)" = "ghcr.io/altikva/elpio:$VERSION" ] ||
  fail "the operator does not run $VERSION"
dispatchers "$VERSION"
for kind in rabbit nats; do queues publish "$kind" jobs "$kind-6" "$kind-7"; done
expect 7 "upgrade"
sleep 30
stop_probe "upgrade"
kept "upgrade"
for kind in rabbit nats; do
  until_ok 120 "the refused $kind message is set aside" eval "[ \"\$(queues dead $kind jobs)\" = 1 ]"
done
from_zero "$VERSION"
for name in hello steady; do
  kubectl patch esvc "$name" -n "$NS" --type merge -p "{\"spec\":{\"env\":[{\"name\":\"TARGET\",\"value\":\"$VERSION\"}]}}"
done
until_ok 180 "a change to the service woken by requests goes through" via_proxy "Hello $VERSION"
until_ok 180 "a change to the service scaled on CPU goes through" eval "ask http://steady.$NS:8080 | grep -q 'Hello $VERSION'"

step "Back to $OLD"
start_probe
helm rollback elpio 1 -n elpio-system --wait --timeout 5m
dispatchers "$OLD"
for kind in rabbit nats; do queues publish "$kind" jobs "$kind-8" "$kind-9"; done
expect 9 "rollback"
sleep 30
stop_probe "rollback"
kept "rollback"
[ -z "${broken:-}" ] || fail "requests without a 200:$broken"
note "KEDA engine, RabbitMQ and NATS: $OLD to $VERSION and back, no message lost"
