#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tasks on real Redis, RabbitMQ and NATS servers: open, with a
#              password, over TLS, at zero and at one replica, and misconfigured.
set -euo pipefail

# The oldest and the newest KEDA that the README names: a missing queue is not told the same way.
if [ -z "${KEDA_VERSION:-}" ]; then
  for version in 2.15.1 2.21.2; do KEDA_VERSION=$version bash "$0"; done
  exit 0
fi
. "$(dirname "$0")/lib.sh"

KINDS="redis rabbitmq nats"
MODES="open auth tls"
# Made up for this run. The odd one cannot go in a URL.
PASSWORD="pw-$(openssl rand -hex 12)"
ODD="odd/@#$(openssl rand -hex 12)"
WRONG="wrong-$(openssl rand -hex 12)"

port() { case "$1-$2" in redis-*) echo 6379 ;; rabbitmq-tls) echo 5671 ;; rabbitmq-*) echo 5672 ;; *) echo 4222 ;; esac; }
queues() { from_tools "$WORK/queues.py" "$@"; }
delivered() { [ "$(ask "http://counter.$NS.svc.cluster.local/$1" | cut -d' ' -f1)" = 1 ]; }
reason() { field "elpiotask/$1" '{.status.conditions[?(@.type=="Ready")].reason}'; }
says() { [ "$(reason "$1")" = "$2" ]; }
at_rest() { [ "$(field "deploy/$1" '{.spec.replicas}')" = 0 ]; }

secret() { # <name> <password>
  kubectl create secret generic "$1" -n "$NS" --from-literal=BROKER_USER=app --from-literal=BROKER_PASSWORD="$2" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
}
task() { # <name> <kind> <mode> <replicas at rest> [secret] [CA secret] [skip verification]
  local auth="" tls=""
  [ "$3" = open ] || auth="auth: { secretName: ${5:-broker}, usernameEnv: BROKER_USER, passwordEnv: BROKER_PASSWORD }"
  [ "$3" != tls ] || tls="tls: { enabled: true, caSecretName: ${6:-broker-ca}, insecureSkipVerify: ${7:-false} }"
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: $1 }
spec:
  broker:
    type: $2
    address: $2-$3.$NS:$(port "$2" "$3")
    $auth
    $tls
  queue: $1
  handlerService: counter
  minReplicas: $4
  dispatcherImage: ghcr.io/altikva/elpio-dispatcher:$VERSION
EOF
}

cat >"$WORK/queues.py" <<'E2'
"""queues.py <kind> <mode> <queue> [setup]: put one message, or only create the queue."""
import asyncio, json, os, ssl, sys

kind, mode, queue, *only = sys.argv[1:]
host, body = f"{kind}-{mode}", json.dumps({"id": queue})
user, password = ("app", os.environ["BROKER_PASSWORD"]) if mode != "open" else (None, None)
context = ssl.create_default_context(cafile="/ca/ca.crt") if mode == "tls" else None


def redis():
    import redis as client

    tls = {"ssl": True, "ssl_ca_certs": "/ca/ca.crt"} if context else {}
    if not only:
        client.Redis(host=host, username=user, password=password, **tls).rpush(queue, body)


def rabbitmq():
    import pika

    options = {"host": host, "port": 5671 if context else 5672}
    if user:
        options["credentials"] = pika.PlainCredentials(user, password)
    if context:
        options["ssl_options"] = pika.SSLOptions(context, server_hostname=host)
    channel = pika.BlockingConnection(pika.ConnectionParameters(**options)).channel()
    channel.queue_declare(queue=queue, durable=True)
    if not only:
        channel.basic_publish(exchange="", routing_key=queue, body=body)


async def nats():
    import nats as client

    login = {"user": user, "password": password} if user else {}
    tls = {"tls": context} if context else {}
    connection = await client.connect(f"{'tls' if context else 'nats'}://{host}:4222", **login, **tls)
    stream = connection.jetstream()
    if only:
        await stream.add_stream(name=queue, subjects=[queue, queue + ".dead"])
    else:
        await stream.publish(queue, body.encode())
    await connection.close()


asyncio.run(nats()) if kind == "nats" else {"redis": redis, "rabbitmq": rabbitmq}[kind]()
E2

step "Cluster and KEDA $KEDA_VERSION"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
kubectl apply --server-side -f \
  "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml" >/dev/null
load_product_images
# No service here, so neither serving engine nor admission webhook.
helm install elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set webhook.enabled=false --wait --timeout 5m
kubectl wait --for=condition=Available deployment --all -n keda --timeout=5m

step "Certificates and Secrets"
for ca in ca other; do
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=$ca" \
    -addext "basicConstraints=critical,CA:TRUE" -keyout "$WORK/$ca.key" -out "$WORK/$ca.crt" 2>/dev/null
done
openssl req -newkey rsa:2048 -nodes -subj "/CN=brokers" -keyout "$WORK/tls.key" -out "$WORK/tls.csr" 2>/dev/null
names=""
for kind in $KINDS; do names="$names,DNS:$kind-tls,DNS:$kind-tls.$NS"; done
openssl x509 -req -days 2 -in "$WORK/tls.csr" -CA "$WORK/ca.crt" -CAkey "$WORK/ca.key" -CAcreateserial \
  -extfile <(echo "subjectAltName=${names#,}") -out "$WORK/tls.crt" 2>/dev/null
kubectl create secret generic server -n "$NS" --from-file="$WORK/tls.crt" --from-file="$WORK/tls.key" --from-file="$WORK/ca.crt"
kubectl create secret generic broker-ca -n "$NS" --from-file="$WORK/ca.crt"
kubectl create secret generic other-ca -n "$NS" --from-file=ca.crt="$WORK/other.crt"
secret broker "$PASSWORD"
secret odd "$ODD"
secret wrong "$WRONG"

step "Nine brokers, the handler and the client"
start_counter
start_client
kubectl create configmap rabbitmq-tls -n "$NS" --from-literal=20-tls.conf="listeners.ssl.default = 5671
ssl_options.cacertfile = /tls/ca.crt
ssl_options.certfile = /tls/tls.crt
ssl_options.keyfile = /tls/tls.key
ssl_options.verify = verify_none"
broker() { # <kind> <mode> <image> <args as a JSON list>
  local command="" extra="" mounts="" volumes=""
  [ "$4" = "[]" ] || command="args: $4"
  if [ "$2" = tls ]; then
    mounts="{ name: tls, mountPath: /tls }"
    volumes="{ name: tls, secret: { secretName: server, defaultMode: 0444 } }"
    if [ "$1" = rabbitmq ]; then
      mounts="$mounts, { name: conf, mountPath: /etc/rabbitmq/conf.d/20-tls.conf, subPath: 20-tls.conf }"
      volumes="$volumes, { name: conf, configMap: { name: rabbitmq-tls } }"
    fi
  fi
  if [ "$1" = rabbitmq ] && [ "$2" != open ]; then
    extra="{ name: RABBITMQ_DEFAULT_USER, value: app }, { name: RABBITMQ_DEFAULT_PASS, valueFrom: { secretKeyRef: { name: broker, key: BROKER_PASSWORD } } }"
  fi
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: { name: $1-$2 }
spec:
  selector: { matchLabels: { app: $1-$2 } }
  template:
    metadata: { labels: { app: $1-$2 } }
    spec:
      enableServiceLinks: false
      containers:
        - name: broker
          image: $3
          $command
          env: [{ name: PASSWORD, valueFrom: { secretKeyRef: { name: broker, key: BROKER_PASSWORD } } }${extra:+, $extra}]
          readinessProbe: { tcpSocket: { port: $(port "$1" "$2") }, periodSeconds: 3 }
          volumeMounts: [$mounts]
      volumes: [$volumes]
---
apiVersion: v1
kind: Service
metadata: { name: $1-$2 }
spec:
  selector: { app: $1-$2 }
  ports: [{ name: client, port: $(port "$1" "$2") }, { name: monitor, port: 8222 }]
EOF
}
redis_user='--user, default, "off", --user, app, "on", "~*", "&*", "+@all", ">$(PASSWORD)"'
broker redis open redis:7-alpine '[]'
broker redis auth redis:7-alpine "[redis-server, $redis_user]"
broker redis tls redis:7-alpine "[redis-server, $redis_user, --port, \"0\", --tls-port, \"6379\", --tls-cert-file, /tls/tls.crt, --tls-key-file, /tls/tls.key, --tls-ca-cert-file, /tls/ca.crt, --tls-auth-clients, \"no\"]"
for mode in $MODES; do broker rabbitmq "$mode" rabbitmq:3.13-alpine '[]'; done
broker nats open nats:2.10-alpine '[-js, -m, "8222"]'
broker nats auth nats:2.10-alpine '[-js, -m, "8222", --user, app, --pass, $(PASSWORD)]'
broker nats tls nats:2.10-alpine '[-js, -m, "8222", --user, app, --pass, $(PASSWORD), --tls, --tlscert, /tls/tls.crt, --tlskey, /tls/tls.key]'
kubectl apply -n "$NS" -f - <<EOF
apiVersion: v1
kind: Pod
metadata: { name: tools }
spec:
  containers:
    - name: tools
      image: ghcr.io/altikva/elpio-dispatcher:$VERSION
      command: [sleep, infinity]
      env: [{ name: BROKER_PASSWORD, valueFrom: { secretKeyRef: { name: broker, key: BROKER_PASSWORD } } }]
      volumeMounts: [{ name: ca, mountPath: /ca }]
  volumes: [{ name: ca, secret: { secretName: broker-ca } }]
EOF
kubectl wait deploy --all -n "$NS" --for=condition=Available --timeout=6m
kubectl wait pod/tools -n "$NS" --for=condition=Ready --timeout=2m
kubectl exec -n "$NS" deploy/rabbitmq-auth -- rabbitmqctl add_user odd-user "$ODD" >/dev/null
kubectl exec -n "$NS" deploy/rabbitmq-auth -- rabbitmqctl set_permissions odd-user '.*' '.*' '.*' >/dev/null
kubectl patch secret odd -n "$NS" --type merge -p '{"stringData":{"BROKER_USER":"odd-user"}}' >/dev/null

step "At zero, the default: a message starts the dispatcher"
for kind in $KINDS; do
  for mode in $MODES; do
    queues "$kind" "$mode" "zero-$kind-$mode" setup
    task "zero-$kind-$mode" "$kind" "$mode" 0
  done
done
for kind in $KINDS; do
  for mode in $MODES; do
    # On NATS a first dispatcher creates the consumer, then KEDA stops it.
    until_ok 240 "$kind $mode: ready at zero" says "zero-$kind-$mode" Reconciled
    until_ok 180 "$kind $mode: no dispatcher before a message" at_rest "zero-$kind-$mode"
    queues "$kind" "$mode" "zero-$kind-$mode"
  done
done
for kind in $KINDS; do
  for mode in $MODES; do until_ok 180 "$kind $mode: the message was handled" delivered "zero-$kind-$mode"; done
done
note "KEDA $KEDA_VERSION: at zero, a message is handled on Redis, RabbitMQ and NATS, open, with a password and over TLS"

step "At one replica"
for kind in $KINDS; do
  for mode in $MODES; do
    queues "$kind" "$mode" "one-$kind-$mode" setup
    task "one-$kind-$mode" "$kind" "$mode" 1
    queues "$kind" "$mode" "one-$kind-$mode"
  done
done
queues rabbitmq auth one-odd setup
task one-odd rabbitmq auth 1 odd
queues rabbitmq auth one-odd
for name in one-odd $(for kind in $KINDS; do for mode in $MODES; do echo "one-$kind-$mode"; done; done); do
  until_ok 180 "$name: the message was handled" delivered "$name"
  until_ok 60 "$name: ready" says "$name" Reconciled
done
note "KEDA $KEDA_VERSION: at one replica, the same, and a RabbitMQ password that cannot go in a URL"

step "What the state says of a mistake"
for kind in $KINDS; do
  queues "$kind" auth "bad-$kind" setup
  task "bad-$kind" "$kind" auth 1 wrong
  queues "$kind" tls "ca-$kind" setup
  task "ca-$kind" "$kind" tls 1 broker other-ca
done
queues rabbitmq auth zero-odd setup
task zero-odd rabbitmq auth 0 odd
queues redis auth late setup
task late redis auth 0 late
until_ok 60 "a password that cannot go in a URL is told, at zero" says zero-odd UnsupportedCredentials
until_ok 60 "a missing Secret is told" says late SecretNotFound
kubectl create secret generic late -n "$NS" --from-literal=BROKER_USER=app
until_ok 60 "a missing key is told" says late SecretKeyMissing
for kind in $KINDS; do
  until_ok 180 "$kind: a wrong password is told" says "bad-$kind" DispatcherNotRunning
  until_ok 180 "$kind: a certificate of another CA is refused" says "ca-$kind" DispatcherNotRunning
done
secret late "$PASSWORD"
until_ok 180 "the task is ready once its Secret is complete" says late Reconciled
queues redis auth late
until_ok 180 "and its message is handled" delivered late
for kind in redis rabbitmq; do
  task "bad-$kind" "$kind" auth 0 wrong
  until_ok 180 "$kind: at zero, a wrong password is told" says "bad-$kind" QueueNotWatched
done
note "KEDA $KEDA_VERSION: a missing Secret or key, a wrong password and a wrong CA are told in the state of the task"

step "A broker that is not verified, and an address that is not one"
for kind in $KINDS; do
  queues "$kind" tls "loose-$kind" setup
  task "loose-$kind" "$kind" tls 0 broker other-ca true
done
for kind in $KINDS; do
  until_ok 60 "$kind: the task says that its broker is not verified" is "elpiotask/loose-$kind" '{.status.conditions[?(@.type=="BrokerVerified")].reason}' InsecureSkipVerify
  until_ok 120 "$kind: ready without verification" says "loose-$kind" Reconciled
  queues "$kind" tls "loose-$kind"
  until_ok 180 "$kind: the message was handled without verification" delivered "loose-$kind"
done
# <task> <kind> <what follows the host>: change the address of a task that is ready.
readdress() {
  queues "$2" open "$1" setup
  task "$1" "$2" open 0
  until_ok 120 "$1: a task with a good address is ready" says "$1" Reconciled
  kubectl patch elpiotask "$1" -n "$NS" --type merge -p "{\"spec\":{\"broker\":{\"address\":\"$2-open.$NS$3\"}}}"
}
runs_on() { is "deploy/$1" '{.spec.template.spec.containers[0].env[?(@.name=="ELPIO_BROKER_ADDRESS")].value}' "$2"; }
told_kept() { [[ "$(field "elpiotask/$1" '{.status.conditions[?(@.type=="Ready")].message}')" == *"no change to this task is applied"*"still reads the queue at its previous address"* ]]; }
for kind in $KINDS; do
  readdress "path-$kind" "$kind" ":$(port "$kind" open)/other"
  readdress "portless-$kind" "$kind" ""
done
# Refused, and the dispatcher that was there goes on with the address it had.
for kind in redis rabbitmq; do
  for name in "path-$kind" "portless-$kind"; do
    until_ok 60 "$name: the address is refused" says "$name" InvalidAddress
    until_ok 30 "$name: the task says that its dispatcher goes on" told_kept "$name"
    runs_on "$name" "$kind-open.$NS:$(port "$kind" open)" || fail "$name: the dispatcher changed address"
    queues "$kind" open "$name"
    until_ok 180 "$name: a message at the previous address is handled" delivered "$name"
    says "$name" InvalidAddress || fail "$name: the task no longer says that its address is refused"
  done
done
until_ok 60 "nats: the address with a path is applied" runs_on path-nats "nats-open.$NS:4222/other"
until_ok 60 "nats: the address without a port is applied" runs_on portless-nats "nats-open.$NS"
for name in path-nats portless-nats; do
  queues nats open "$name"
  until_ok 180 "$name: the message was handled" delivered "$name"
done
note "KEDA $KEDA_VERSION: without verification a message is handled, at zero too, and the task says so"
note "KEDA $KEDA_VERSION: an address with a path or without a port is served on NATS, and refused on Redis and RabbitMQ, where the dispatcher goes on with the address it had and the task says so"

step "A Deployment that has the name of a task"
kubectl create deployment taken -n "$NS" --image=registry.k8s.io/pause:3.10 >/dev/null
mine=$(field deploy/taken '{.metadata.uid} {.metadata.generation}')
queues redis open taken setup
task taken redis open 1
until_ok 60 "the task says that its name is taken" says taken NameTaken
field elpiotask/taken '{.status.conditions[?(@.type=="Ready")].message}' | grep "Deployment taken"
# Longer than the timers of the operator and its next try.
sleep 45
says taken NameTaken || fail "the task no longer says that its name is taken"
[ "$(field deploy/taken '{.metadata.uid} {.metadata.generation}')" = "$mine" ] || fail "the Deployment was changed"
if kubectl get scaledobject/taken -n "$NS" 2>/dev/null; then fail "a refused task made an object"; fi
kubectl delete deploy/taken -n "$NS" >/dev/null
queues redis open taken
until_ok 180 "the task starts once the name is free" delivered taken
until_ok 60 "and it is ready" says taken Reconciled
note "a Deployment with the name of a task is left alone, the task names it, and starts once the name is free"

step "No password outside the Secrets"
{
  kubectl get elpiotasks,scaledobject,triggerauthentication,deploy,pods,events -A -o yaml
  kubectl logs -n elpio-system deploy/elpio-operator --tail=-1
  kubectl logs -n "$NS" -l elpio.io/task --all-containers --tail=-1
  kubectl logs -n keda deploy/keda-operator --tail=-1
} >"$WORK/everything"
for value in "$PASSWORD" "$ODD" "$WRONG"; do
  if grep -cF -- "$value" "$WORK/everything"; then fail "a password shows outside the Secrets"; fi
done
note "KEDA $KEDA_VERSION: no password in the objects, the events and the logs"
