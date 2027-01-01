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
TENANTS="earlier together made"
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.0}"
PROXY=http://keda-add-ons-http-interceptor-proxy.keda:8080

# queues <publish|dead|setup> <rabbit|nats> <queue> [id...]
queues() { from_tools "$WORK/queues.py" "$@"; }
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
via_proxy() { ask -H "Host: ${2:-hello}.$NS" "$PROXY" | grep -q "$1"; }
set_target() {
  kubectl patch esvc "$1" -n "$NS" --type merge -p "{\"spec\":{\"env\":[{\"name\":\"TARGET\",\"value\":\"$2\"}]}}"
}
# Change a service woken by requests while it is asked, told and not judged.
change_told() { # <version> <service> <value>
  local start=$SECONDS after="not within 180s" sizes=""
  start_probe "$2"
  sleep 10
  sizes=$(field "deploy/$2" '{.spec.replicas}')
  set_target "$2" "$3"
  for _ in $(seq 60); do
    sizes="$sizes $(field "deploy/$2" '{.spec.replicas}')"
    if via_proxy "Hello $3" "$2"; then after="after $((SECONDS - start - 10))s"; break; fi
    [ $((SECONDS - start)) -lt 190 ] || break
    sleep 3
  done
  stop_probe "$1, a change to $2: new value $after; pods asked for:$(echo " $sizes" | tr -s ' ' | cut -c1-60)"
}
UIDS='{range .items[*]}{.kind}/{.metadata.name} {.metadata.uid}{"\n"}{end}'
identities() {
  kubectl get esvc,elpiotasks,scaledobject -n "$NS" -o jsonpath="$UIDS"
  kubectl get deploy,svc -n "$NS" -l app.kubernetes.io/managed-by=elpio -o jsonpath="$UIDS"
}
kept() {
  identities | sort >"$WORK/now"
  comm -23 "$WORK/before" "$WORK/now" >"$WORK/lost"
  [ ! -s "$WORK/lost" ] || fail "$1: lost or recreated: $(tr '\n' ' ' <"$WORK/lost")"
  echo "ok: $1: nothing lost, nothing recreated"
}
start_probe() { # [service woken by requests]
  kubectl exec -n "$NS" client -- sh -c "rm -f /tmp/stop /tmp/codes-*
    (while [ ! -f /tmp/stop ]; do curl -s -o /dev/null -m 60 -w '%{http_code}\n' -H 'Host: ${1:-hello}.$NS' $PROXY >>/tmp/codes-hello; sleep 1; done) >/dev/null 2>&1 &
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

    connection = await client.connect("nats://nats-server:4222")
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
# No server is named like a task: a task has a Deployment of its own name.
start_counter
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
metadata: { name: nats-server }
spec:
  selector: { matchLabels: { app: nats-server } }
  template:
    metadata: { labels: { app: nats-server } }
    spec:
      containers:
        - name: nats
          image: nats:2.10-alpine
          args: [-js, -m, "8222"]
          readinessProbe: { tcpSocket: { port: 4222 }, periodSeconds: 3 }
---
apiVersion: v1
kind: Service
metadata: { name: nats-server }
spec:
  selector: { app: nats-server }
  ports: [{ name: client, port: 4222 }, { name: monitor, port: 8222 }]
EOF
kubectl wait deploy/rabbitmq deploy/nats-server deploy/counter -n "$NS" --for=condition=Available --timeout=4m
kubectl wait pod/tools -n "$NS" --for=condition=Ready --timeout=2m
for queue in jobs zero; do
  queues setup rabbit "$queue"
  queues setup nats "$queue"
done

step "Two services and the tasks on $OLD"
task() { # <name> <rabbitmq|nats> <server:port> <queue> <replicas at rest>
  cat <<EOF
---
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: $1 }
spec:
  broker: { type: $2, address: "${3%:*}.$NS.svc.cluster.local:${3#*:}" }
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
metadata: { name: tuned }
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
  task rabbit rabbitmq rabbitmq:5672 jobs 1
  task nats nats nats-server:4222 jobs 1
  task zero-rabbit rabbitmq rabbitmq:5672 zero 0
  task zero-nats nats nats-server:4222 zero 0
} | kubectl apply -n "$NS" -f -
until_ok 240 "the service woken by a request answers on $OLD" via_proxy "Hello $OLD"
until_ok 120 "the service scaled on CPU answers on $OLD" eval "ask http://steady.$NS:8080 | grep -q 'Hello $OLD'"
until_ok 240 "the service to change answers on $OLD" via_proxy "Hello $OLD" tuned
change_told "$OLD" tuned changed
broken=""
for kind in rabbit nats; do
  until_ok 120 "the $kind task is reconciled" kubectl get "scaledobject/$kind" "scaledobject/zero-$kind" -n "$NS"
  kubectl wait "deploy/$kind" -n "$NS" --for=condition=Available --timeout=4m
  queues publish "$kind" jobs "$kind-1" "$kind-2" "$kind-3"
  queues publish "$kind" zero "zero-$kind"
done
expect 3 "$OLD"
from_zero "$OLD"

step "Three tenants on $OLD: two take over a namespace that holds something"
tenant() { printf -- '---\napiVersion: elpio.io/v1alpha1\nkind: ElpioTenant\nmetadata: { name: %s }\nspec: {}\n' "$1"; }
kubectl create namespace earlier
sleep 2
{
  # The usual way to write it: the namespace and its tenant in one file.
  printf 'apiVersion: v1\nkind: Namespace\nmetadata: { name: together }\n'
  tenant together
  tenant earlier
  tenant made
} | kubectl apply -f -
for name in $TENANTS; do
  until_ok 60 "$OLD owns the namespace $name" is "ns/$name" '{.metadata.ownerReferences[0].kind}' ElpioTenant
  kubectl create configmap mine -n "$name" --from-literal=a=b
done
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
taken=$(kubectl get esvc,elpiotasks -n "$NS" -o jsonpath='{range .items[*]}{.kind}/{.metadata.name} {.status.conditions[?(@.type=="Ready")].reason}{"\n"}{end}' | grep NameTaken || true)
[ -z "$taken" ] || fail "$VERSION does not recognise the objects of $OLD: $taken"
echo "ok: upgrade: $VERSION recognises the objects made by $OLD"
# The same collision for a service, on the Deployment of the message server.
mine=$(field deploy/nats-server '{.metadata.uid} {.metadata.generation}')
kubectl apply -n "$NS" -f - <<'EOF'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: nats-server }
spec: { image: { repository: ghcr.io/knative/helloworld-go, tag: latest } }
EOF
until_ok 60 "a service with the name of another Deployment is refused" is esvc/nats-server '{.status.conditions[?(@.type=="Ready")].reason}' NameTaken
kubectl delete esvc/nats-server -n "$NS" --timeout=60s >/dev/null
sleep 10
[ "$(field deploy/nats-server '{.metadata.uid} {.metadata.generation}')" = "$mine" ] || fail "the Deployment of someone else was changed"
for name in $TENANTS; do
  until_ok 60 "the tenant $name is ready" is "elpiotenant/$name" '{.status.conditions[?(@.type=="Ready")].status}' True
done
for name in earlier together; do
  until_ok 90 "the namespace $name is released" is "ns/$name" '{.metadata.ownerReferences}' ""
  field "elpiotenant/$name" '{.status.conditions[?(@.type=="Ready")].message}' | grep "stays when"
done
is ns/made '{.metadata.ownerReferences[0].kind}' ElpioTenant || fail "a tenant lost the namespace it made"
for name in $TENANTS; do kubectl delete "elpiotenant/$name" --timeout=60s >/dev/null; done
until_ok 120 "the namespace the tenant made goes with it" eval '! kubectl get ns/made'
sleep 20
for name in earlier together; do
  is "ns/$name" '{.status.phase}' Active || fail "the namespace $name was deleted with its tenant"
  kubectl get configmap/mine -n "$name" >/dev/null || fail "what the namespace $name held is gone"
done
echo "ok: a namespace that was there before its tenant stays with what it holds"
echo "ok: a service leaves alone a Deployment of the same name, also when it is deleted"
for kind in rabbit nats; do
  until_ok 120 "the refused $kind message is set aside" eval "[ \"\$(queues dead $kind jobs)\" = 1 ]"
done
from_zero "$VERSION"
change_told "$VERSION" hello "$VERSION"
until_ok 60 "a change to the service woken by requests went through" via_proxy "Hello $VERSION"
set_target steady "$VERSION"
until_ok 180 "a change to the service scaled on CPU goes through" eval "ask http://steady.$NS:8080 | grep -q 'Hello $VERSION'"
[ -z "${broken:-}" ] || fail "requests without a 200:$broken"

step "Back to $OLD"
start_probe
# Helm 4 cannot go back from two webhooks in one object, as 0.3.3 to 0.3.6 have them: the
# known way around. The rollback makes the object again.
kubectl delete mutatingwebhookconfiguration elpio-service-defaults
helm rollback elpio 1 -n elpio-system --wait --timeout 5m
dispatchers "$OLD"
for kind in rabbit nats; do queues publish "$kind" jobs "$kind-8" "$kind-9"; done
expect 9 "rollback"
sleep 30
stop_probe "rollback"
kept "rollback"
[ -z "${broken:-}" ] || fail "requests without a 200:$broken"
# The command above also takes away the check of the services: see that it is back, and that it answers.
webhook_back() {
  [ "$(kubectl get mutatingwebhookconfiguration elpio-service-defaults -o jsonpath='{.webhooks[*].name}')" = services.elpio.io ] &&
    [ -n "$(kubectl get mutatingwebhookconfiguration elpio-service-defaults -o jsonpath='{.webhooks[0].clientConfig.caBundle}')" ]
}
until_ok 60 "back on $OLD: elpio-service-defaults is there again, with its authority" webhook_back
printf '{"apiVersion":"elpio.io/v1alpha1","kind":"ElpioService","metadata":{"name":"after-rollback"},"spec":{"image":{"repository":"ghcr.io/knative/helloworld-go","tag":"latest"}}}' |
  kubectl create -n "$NS" -f -
kubectl delete elpioservice after-rollback -n "$NS" --timeout=60s
note "KEDA engine, RabbitMQ and NATS: $OLD to $VERSION and back, no message lost, objects of $OLD recognised, a Deployment of someone else left alone, a namespace older than its tenant kept"
