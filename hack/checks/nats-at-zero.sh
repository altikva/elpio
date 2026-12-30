#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: NATS tasks that rest at zero, from the last published version to
#              the code under test: never woken, new, without a server at first,
#              and with a consumer that was deleted.
set -euo pipefail

# KEDA reads a consumer that only a dispatcher creates: each version tells its absence
# in its own way.
if [ -z "${KEDA_VERSION:-}" ]; then
  for version in 2.20.2 2.21.2; do KEDA_VERSION=$version bash "$0"; done
  exit 0
fi

# shellcheck source=hack/checks/previous.sh
. "$(dirname "$0")/previous.sh"

queues() { from_tools "$WORK/queues.py" "$@"; }
received() { ask "http://counter.$NS.svc.cluster.local/$1" | cut -d' ' -f1; }
delivered() { [ "$(received "$1")" = 1 ]; }
replicas() { is "deploy/$1" '{.spec.replicas}' "$2"; }
says() { is "elpiotask/$1" '{.status.conditions[?(@.type=="Ready")].reason}' "$2"; }

cat >"$WORK/queues.py" <<'E2'
"""queues.py <setup|publish|forget> <server> <queue>: forget deletes the consumer."""
import asyncio, json, sys

import nats

action, server, queue = sys.argv[1:]


async def main():
    connection = await nats.connect(f"nats://{server}:4222")
    stream = connection.jetstream()
    if action == "setup":
        await stream.add_stream(name=queue, subjects=[queue, queue + ".dead"])
    elif action == "forget":
        await stream.delete_consumer(queue, queue + "-workers")
    else:
        await stream.publish(queue, json.dumps({"id": queue}).encode())
    await connection.close()


asyncio.run(main())
E2

# No dispatcherImage: each version of the operator runs its own dispatcher.
task() { # <name> <server> <replicas at rest>
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: $1 }
spec:
  broker: { type: nats, address: "$2.$NS:4222" }
  queue: $1
  handlerService: counter
  minReplicas: $3
EOF
}
server() { # <name> <replicas>
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: { name: $1 }
spec:
  replicas: $2
  selector: { matchLabels: { app: $1 } }
  template:
    metadata: { labels: { app: $1 } }
    spec:
      containers:
        - name: nats
          image: nats:2.10-alpine
          args: [-js, -m, "8222"]
          readinessProbe: { tcpSocket: { port: 4222 }, periodSeconds: 3 }
---
apiVersion: v1
kind: Service
metadata: { name: $1 }
spec:
  selector: { app: $1 }
  ports: [{ name: client, port: 4222 }, { name: monitor, port: 8222 }]
EOF
}

step "Cluster, KEDA $KEDA_VERSION, and Elpio $OLD as published"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
kubectl apply --server-side -f \
  "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml" >/dev/null
load_product_images
# No service here, so neither serving engine nor admission webhook.
install_old --set webhook.enabled=false
kubectl wait --for=condition=Available deployment --all -n keda --timeout=5m
start_counter
start_client
kubectl run tools -n "$NS" --image="ghcr.io/altikva/elpio-dispatcher:$VERSION" --restart=Never --command -- sleep infinity
server nats-server 1
server nats-late 0
kubectl wait deploy/nats-server deploy/counter -n "$NS" --for=condition=Available --timeout=4m
kubectl wait pod/tools -n "$NS" --for=condition=Ready --timeout=2m
for queue in never helped fresh quiet; do queues setup nats-server "$queue"; done

step "On $OLD: a task at zero, and the way out, one replica then zero"
# Its message is there before the task.
queues publish nats-server never
task never nats-server 0
task helped nats-server 1
kubectl wait elpiotask/helped -n "$NS" --for=jsonpath='{.status.ready}'=true --timeout=4m
task helped nats-server 0
until_ok 420 "the task put back at zero rests" replicas helped 0
queues publish nats-server helped
until_ok 180 "the task put back at zero handles its message" delivered helped
note "KEDA $KEDA_VERSION, $OLD: minReplicas 1 then 0 wakes a NATS task; without it, delivered $(received never) of 1"

step "Upgrade to $VERSION"
kubectl apply -f "$PRODUCT_DIR/deploy/crds"
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --set webhook.enabled=false --wait --timeout 5m
queues publish nats-server fresh
task fresh nats-server 0
task quiet nats-server 0
task absent nats-late 0
until_ok 240 "a task of $OLD that never started handles the message that waited" delivered never
until_ok 240 "a new task handles the message that was there before it" delivered fresh

step "A server that comes after the task"
until_ok 120 "without a server, the task is not ready" says absent QueueNotWatched
until_ok 120 "without a server, a dispatcher tries" replicas absent 1
kubectl scale deploy/nats-late -n "$NS" --replicas=1
kubectl rollout status deploy/nats-late -n "$NS" --timeout=3m
queues setup nats-late absent
queues publish nats-late absent
# Kubernetes waits up to five minutes between two starts.
until_ok 420 "the message is handled once the server is there" delivered absent
until_ok 120 "and the task is ready" says absent Reconciled

step "A consumer deleted while the task rests"
until_ok 180 "a task without a message is ready" says quiet Reconciled
until_ok 420 "and goes back to zero" replicas quiet 0
# Any change of size changes the generation. Longer than several looks of KEDA and of the operator.
rested=$(field deploy/quiet '{.metadata.generation}')
sleep 120
is deploy/quiet '{.metadata.generation} {.spec.replicas}' "$rested 0" || fail "a task without a message does not stay at zero"
says quiet Reconciled || fail "a task that rests is no longer ready"
echo "ok: a task without a message stays at zero"
queues forget nats-server quiet
queues publish nats-server quiet
until_ok 240 "the task creates its consumer again and handles the message" delivered quiet
note "KEDA $KEDA_VERSION, $VERSION: NATS tasks at zero start when never woken, new, before their server, and without their consumer"
