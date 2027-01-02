#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-27
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tasks that name no dispatcher image, on Redis, RabbitMQ and NATS:
#              an upgrade of the operator from the published 0.2.0 moves their
#              dispatcher to its own version, with a message in hand.
set -euo pipefail

OLD=0.2.0
KINDS="redis rabbit nats"
IMAGE=ghcr.io/altikva/elpio-dispatcher

# Between two releases the code still has the version of the last one, and nothing would
# change: try a copy of it with a version of its own.
product=$(cd "${PRODUCT_DIR:?set PRODUCT_DIR to the checkout of the code under test}" && pwd)
if grep -q "^version = \"$OLD\"" "$product/pyproject.toml"; then
  copy=$(mktemp -d)
  git -C "$product" archive HEAD | tar -x -C "$copy"
  sed -i.bak "s/^version = \"$OLD\"/version = \"0.2.99\"/" "$copy/pyproject.toml"
  sed -i.bak "s/\"$OLD\"/\"0.2.99\"/" "$copy/src/elpio/version.py"
  sed -i.bak -E "s/^(version|appVersion): \"?$OLD\"?/\1: \"0.2.99\"/" "$copy/deploy/helm/elpio/Chart.yaml"
  export PRODUCT_DIR="$copy"
fi
. "$(dirname "$0")/lib.sh"
[ "$VERSION" != "$OLD" ] || fail "the code under test still says $OLD"

image_of() { field "deploy/$1" '{.spec.template.spec.containers[0].image}'; }
queues() { from_tools "$WORK/queues.py" "$@"; }
# What the handler finished under a prefix, "<distinct> <total>", and who brought what
# it began, "<message>:<address of the pod> ...".
handler() { ask "http://slow.$NS.svc.cluster.local/$1/$2"; }
finished() { [ "$(handler finished "$1")" = "$2" ]; }

cat >"$WORK/queues.py" <<'E2'
import asyncio, json, sys

action, kind, *ids = sys.argv[1:]
bodies = [json.dumps({"id": i}) for i in ids]


def redis():
    import redis as client

    for body in bodies:
        client.Redis(host="redis-server").rpush("jobs", body)


def rabbit():
    import pika

    channel = pika.BlockingConnection(pika.ConnectionParameters(host="rabbitmq")).channel()
    for name in ("jobs", "jobs.dead"):
        channel.queue_declare(queue=name, durable=True)
    for body in bodies:
        channel.basic_publish(exchange="", routing_key="jobs", body=body)


async def nats():
    import nats as client

    connection = await client.connect("nats://nats-server:4222")
    stream = connection.jetstream()
    if action == "setup":
        await stream.add_stream(name="jobs", subjects=["jobs", "jobs.dead"])
    for body in bodies:
        await stream.publish("jobs", body.encode())
    await connection.close()


{"redis": redis, "rabbit": rabbit, "nats": lambda: asyncio.run(nats())}[kind]()
E2

step "Cluster, KEDA, and Elpio $OLD as published"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
install_cert_manager
load_product_images
mkdir "$WORK/old"
git -C "$product" archive "v$OLD" deploy | tar -x -C "$WORK/old"
helm install elpio "$WORK/old/deploy/helm/elpio" -n elpio-system --create-namespace --wait --timeout 5m

step "The brokers, a slow handler and the clients"
start_client
kubectl run tools -n "$NS" --image="$IMAGE:$OLD" --restart=Never --command -- sleep infinity
server() { # <name> <image> <port> [args]
  cat <<EOF
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: $1 }
spec:
  selector: { matchLabels: { app: $1 } }
  template:
    metadata: { labels: { app: $1 } }
    spec:
      enableServiceLinks: false
      containers:
        - name: server
          image: $2
          args: [${4:-}]
          readinessProbe: { tcpSocket: { port: $3 }, periodSeconds: 3 }
---
apiVersion: v1
kind: Service
metadata: { name: $1 }
spec:
  selector: { app: $1 }
  ports: [{ name: client, port: $3 }, { name: monitor, port: 8222 }]
EOF
}
{
  server redis-server redis:7-alpine 6379
  server rabbitmq rabbitmq:3.13-alpine 5672
  server nats-server nats:2.10-alpine 4222 '-js, -m, "8222"'
  cat <<'EOF'
---
# Takes 25 seconds over the messages that start with "slow", under the 30 a dispatcher waits.
apiVersion: v1
kind: ConfigMap
metadata: { name: slow }
data:
  slow.py: |
    import collections, http.server, json, time
    finished, began = collections.Counter(), []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            name = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["id"]
            began.append((name, self.client_address[0]))
            if name.startswith("slow"): time.sleep(25)
            finished[name] += 1
            self.send_response(200); self.end_headers()
        def do_GET(self):
            _, when, prefix = self.path.split("/")
            hits = [n for i, n in finished.items() if i.startswith(prefix)]
            told = {"finished": f"{len(hits)} {sum(hits)}",
                    "began": " ".join(f"{i}:{pod}" for i, pod in began if i.startswith(prefix))}
            self.send_response(200); self.end_headers()
            self.wfile.write(told[when].encode())
        def log_message(self, *args): pass
    http.server.ThreadingHTTPServer(("", 8080), Handler).serve_forever()
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: slow }
spec:
  selector: { matchLabels: { app: slow } }
  template:
    metadata: { labels: { app: slow } }
    spec:
      containers:
        - name: slow
          image: python:3.12-alpine
          command: [python, /src/slow.py]
          readinessProbe: { tcpSocket: { port: 8080 }, periodSeconds: 3 }
          volumeMounts: [{ name: src, mountPath: /src }]
      volumes: [{ name: src, configMap: { name: slow } }]
---
apiVersion: v1
kind: Service
metadata: { name: slow }
spec: { selector: { app: slow }, ports: [{ port: 80, targetPort: 8080 }] }
EOF
} | kubectl apply -n "$NS" -f -
kubectl wait deploy/redis-server deploy/rabbitmq deploy/nats-server deploy/slow -n "$NS" --for=condition=Available --timeout=4m
kubectl wait pod/tools -n "$NS" --for=condition=Ready --timeout=3m
queues setup rabbit
queues setup nats

step "Tasks on $OLD, without an image, and one that names its own"
task() { # <name> <type> <server> <port> <queue> [more of the spec]
  cat <<EOF
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: $1 }
spec:
  broker: { type: $2, address: "$3.$NS.svc.cluster.local:$4" }
  queue: $5
  handlerService: slow
  minReplicas: ${FLOOR:-1}
  ${6:-}
EOF
}
{
  task redis redis redis-server 6379 jobs
  task rabbit rabbitmq rabbitmq 5672 jobs
  task nats nats nats-server 4222 jobs
  task pinned redis redis-server 6379 other "dispatcherImage: $IMAGE:$OLD"
} | kubectl apply -n "$NS" -f -
for kind in $KINDS pinned; do
  until_ok 120 "the $kind task has a dispatcher" kubectl get "deploy/$kind" -n "$NS"
  kubectl wait "deploy/$kind" -n "$NS" --for=condition=Available --timeout=4m
done
for kind in $KINDS; do
  [ "$(image_of "$kind")" = "$IMAGE:latest" ] || fail "$OLD runs $(image_of "$kind") for $kind: this check is out of date"
  is "elpiotask/$kind" '{.spec.dispatcherImage}' "$IMAGE:latest" || fail "$OLD wrote no image in the $kind task: this check is out of date"
  queues publish "$kind" "before-$kind"
  until_ok 60 "$OLD delivers on $kind" finished "before-$kind" "1 1"
done

step "The operator goes to $VERSION, with a message in hand"
kubectl apply -f "$PRODUCT_DIR/deploy/crds"
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values --wait --timeout 5m &
upgrade=$!
handled() { [ "$(handler finished "$1" | cut -d' ' -f1)" = 1 ]; }
# held_by <prefix> <address>: the message that the pod at this address brought.
held_by() {
  local pair
  for pair in $(handler began "$1"); do
    if [ "${pair##*:}" = "$2" ]; then echo "${pair%:*}"; return 0; fi
  done
  return 1
}
# One watch per task: the dispatchers change within seconds of each other.
switch() {
  local kind=$1 old address hand end
  read -r old address <<<"$(kubectl get pods -n "$NS" -l "elpio.io/task=$kind" -o jsonpath='{.items[0].metadata.name} {.items[0].status.podIP}')"
  until_ok 240 "the $kind dispatcher goes to $VERSION" is "deploy/$kind" '{.spec.template.spec.containers[0].image}' "$IMAGE:$VERSION"
  # The new one reads the queue as soon as it runs, ten seconds before the old one is
  # told to stop. Each holds one message at a time: with two, the old one has one.
  queues publish "$kind" "slow-$kind-1" "slow-$kind-2"
  until_ok 20 "the old $kind dispatcher has a message" held_by "slow-$kind-" "$address"
  hand=$(held_by "slow-$kind-" "$address")
  until_ok 60 "the old $kind dispatcher is told to stop" eval "! kubectl get pod $old -n $NS || [ -n \"\$(kubectl get pod $old -n $NS -o jsonpath='{.metadata.deletionTimestamp}')\" ]"
  finished "$hand" "0 0" || fail "$kind: $hand was done before the old dispatcher had to stop, so this proves nothing"
  # It has to stay until the message is done. One that dies before leaves no other trace:
  # the handler goes on to the end, and the count is right.
  end=$((SECONDS + 60))
  until handled "$hand"; do
    if ! kubectl get pod "$old" -n "$NS" >/dev/null; then
      # It may have finished between the two looks.
      handled "$hand" || fail "$kind: the old dispatcher is gone before $hand was done"
      break
    fi
    [ "$SECONDS" -lt "$end" ] || fail "$kind: $hand is not done 60s after the order to stop"
    sleep 2
  done
  note "$kind: the old dispatcher ($address) was told to stop with $hand in hand, and stayed until it was done"
}
settled() {
  local kind=$1
  kubectl rollout status "deploy/$kind" -n "$NS" --timeout=4m
  until_ok 90 "the slow $kind messages are handled" eval "[ \"\$(handler finished slow-$kind- | cut -d' ' -f1)\" = 2 ]"
  queues publish "$kind" "after-$kind"
  until_ok 60 "$VERSION delivers on $kind" finished "after-$kind" "1 1"
  until_ok 60 "the state of the $kind task names $VERSION" is "elpiotask/$kind" '{.status.dispatcherImage}' "$IMAGE:$VERSION"
}
# A step that fails does not end the check: the messages are counted in all cases.
bad=0
each() { # <step>: for the three tasks at once
  local kind pid pids=""
  for kind in $KINDS; do "$1" "$kind" & pids="$pids $!"; done
  for pid in $pids; do wait "$pid" || bad=1; done
}
each switch
wait "$upgrade" || { echo "::error::helm upgrade to $VERSION fails"; bad=1; }
each settled
# Long enough for a message given back by a broker to come again.
sleep 45
for kind in $KINDS; do
  count=$(handler finished "slow-$kind-") || count="unknown"
  note "$kind: 2 slow messages sent, handled (distinct, total): $count; brought by $(handler began "slow-$kind-" || echo unknown)"
  [ "$count" = "2 2" ] || { echo "::error::$kind: a message was lost or handled more than once: $count instead of 2 2"; bad=1; }
done
[ "$bad" = 0 ] || fail "a step failed, see above; the messages are counted"
note "from $OLD to $VERSION: each dispatcher follows the operator, the message in hand is handled once on Redis, RabbitMQ and NATS"

[ "$(image_of pinned)" = "$IMAGE:$OLD" ] || fail "the image written in a task was replaced by $(image_of pinned)"
is elpiotask/pinned '{.status.dispatcherImage}' "$IMAGE:$OLD" || fail "the state of the task that names its image does not say it"
task fresh redis redis-server 6379 fresh | kubectl apply -n "$NS" -f -
until_ok 120 "a new task runs $VERSION" is deploy/fresh '{.spec.template.spec.containers[0].image}' "$IMAGE:$VERSION"
[ -z "$(field elpiotask/fresh '{.spec.dispatcherImage}')" ] || fail "the API server still writes an image in a new task"
note "an image written in a task is kept, and nothing is written in a new one"

step "An image that does not exist, then back: a task at one replica, and one at rest"
updated='{.status.conditions[?(@.type=="DispatcherUpdated")]'
# runs <task> <version of the image that ran> <reason>
runs() { is "elpiotask/$1" '{.status.dispatcherImage}' "${2:+$IMAGE:$2}" && is "elpiotask/$1" "$updated.reason}" "$3"; }
goes_to() { kubectl patch elpiotask "$1" -n "$NS" --type merge -p "{\"spec\":{\"dispatcherImage\":\"$IMAGE:$2\"}}"; }
to_rest() { kubectl exec -n "$NS" deploy/redis-server -- redis-cli rpush rest "{\"id\":\"$1\"}"; }
tells_why() { # <task>: the message says what is wrong, and its command shows it
  local command shown
  note "$1 is stuck: $(field "elpiotask/$1" "$updated.message}")"
  command=$(field "elpiotask/$1" "$updated.message}" | grep -o "kubectl describe pods -n [^ ]* -l elpio.io/task=[a-z]* --show-events=true")
  shown=$($command 2>&1) || true
  if ! grep "0.0.0-none" <<<"$shown" | grep -i "pull"; then
    echo "$shown"
    fail "the command given does not show the reason: $command"
  fi
}
at_one() {
  until_ok 120 "the state of the new task names $VERSION" runs fresh "$VERSION" Updated
  goes_to fresh 0.0.0-none
  until_ok 30 "the task says that its dispatcher is being replaced" runs fresh "$VERSION" Replacing
  until_ok 260 "then that the new one does not start" runs fresh "$VERSION" ReplacementStuck
  is elpiotask/fresh '{.status.ready}' true || fail "the task is not Ready while its previous dispatcher runs"
  tells_why fresh
  goes_to fresh "$VERSION"
  until_ok 60 "back to the previous one" runs fresh "$VERSION" Updated
}
from_zero() {
  FLOOR=0 task rest redis redis-server 6379 rest | kubectl apply -n "$NS" -f -
  until_ok 60 "a new task at rest does not say that its image ran" runs rest "" Idle
  until_ok 60 "KEDA watches its queue" is elpiotask/rest '{.status.ready}' true
  to_rest first
  until_ok 120 "it wakes and delivers" finished first "1 1"
  until_ok 60 "its state names $VERSION" runs rest "$VERSION" Updated
  # KEDA waits five minutes after the last message.
  until_ok 400 "it is back at rest" runs rest "$VERSION" Idle
  goes_to rest 0.0.0-none
  until_ok 60 "at rest, it does not vouch for the new image" is elpiotask/rest "$updated.status}" Unknown
  runs rest "$VERSION" Idle || fail "at rest, the state says $(field elpiotask/rest "$updated.message}")"
  to_rest second
  until_ok 90 "woken, it says that its dispatcher is being replaced" runs rest "$VERSION" Replacing
  note "Kubernetes about the woken dispatcher: $(field deploy/rest '{.status.conditions[?(@.type=="Progressing")].reason}')"
  until_ok 260 "then that the new one does not start" runs rest "$VERSION" ReplacementStuck
  is elpiotask/rest '{.status.ready}' false || fail "the task is Ready and nothing serves its queue"
  tells_why rest
  goes_to rest "$VERSION"
  until_ok 120 "the message that waited is delivered" finished second "1 1"
  until_ok 60 "the task is back to the previous image" runs rest "$VERSION" Updated
}
# At once, and each goes to its end whatever happens to the other.
at_one & one=$!
from_zero & zero=$!
wait "$one" || bad=1
wait "$zero" || bad=1
[ "$bad" = 0 ] || fail "a step failed, see above"
note "a dispatcher that does not start is reported, at one replica and from zero, and going back works"

# On clusters of its own, once this one is no longer needed.
kind delete cluster --name "$CLUSTER"
PRODUCT_DIR="$product" bash "$(dirname "$0")/nats-at-zero.sh"
