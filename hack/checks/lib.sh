#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Shared by the release checks: throwaway kind cluster, add-ons,
#              Elpio images of the checked-out product, requests from a pod.
# shellcheck shell=bash
set -euo pipefail

: "${PRODUCT_DIR:?set PRODUCT_DIR to the checkout of the code under test}"
PRODUCT_DIR=$(cd "$PRODUCT_DIR" && pwd)
CLUSTER="${CLUSTER:-elpio-checks}"
TEKTON_VERSION="${TEKTON_VERSION:-v1.18.2}"
CERT_MANAGER_VERSION="${CERT_MANAGER_VERSION:-v1.22.0}"
NS=demo
WORK=$(mktemp -d)
# A kubeconfig of its own: a trial never uses nor changes the current context of the
# caller, even when it stops before its cluster exists.
# shellcheck disable=SC2034
CALLER_KUBECONFIG="${KUBECONFIG:-}"
export KUBECONFIG="$WORK/kubeconfig"
VERSION=$(sed -n 's/^version = "\(.*\)"/\1/p' "$PRODUCT_DIR/pyproject.toml" | head -1)

step() { echo; echo "=== $*"; }
note() { echo "::notice::$*"; }
fail() { echo "::error::$*"; exit 1; }

# until_ok <seconds> <what> <command...>
until_ok() {
  local limit=$1 what=$2 end
  shift 2
  end=$((SECONDS + limit))
  until "$@" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$end" ] || fail "$what: not within ${limit}s"
    sleep 3
  done
  echo "ok: $what"
}

# field <kind/name> <jsonpath> [namespace]
field() { kubectl get "$1" -n "${3:-$NS}" -o jsonpath="$2" 2>/dev/null || true; }
is() { [ "$(field "$1" "$2")" = "$3" ]; }

create_cluster() {
  local config=$1 try
  for try in 1 2 3; do
    kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
    if kind create cluster --name "$CLUSTER" --config "$config" --wait 180s; then
      kubectl create namespace "$NS"
      return 0
    fi
    echo "cluster attempt $try failed"
    sleep 20
  done
  fail "the kind cluster did not come up"
}

# A registry over plain HTTP that both the pods and the nodes reach.
local_registry() {
  docker rm -f checks-registry >/dev/null 2>&1 || true
  docker run -d --name checks-registry --network kind registry:3 >/dev/null
  REG="$(docker inspect -f '{{.NetworkSettings.Networks.kind.IPAddress}}' checks-registry):5000"
  local node
  for node in $(kind get nodes --name "$CLUSTER"); do
    docker exec "$node" mkdir -p "/etc/containerd/certs.d/$REG"
    echo "[host.\"http://$REG\"]" | docker exec -i "$node" cp /dev/stdin "/etc/containerd/certs.d/$REG/hosts.toml"
  done
}

install_serving() {
  bash "$PRODUCT_DIR/hack/install-knative.sh"
  kubectl wait --for=condition=Available deployment --all -n keda --timeout=5m
}

install_tekton() {
  kubectl apply -f "https://github.com/tektoncd/pipeline/releases/download/$TEKTON_VERSION/release.yaml" >/dev/null
  kubectl wait --for=condition=Available deployment --all -n tekton-pipelines --timeout=5m
  kubectl wait --for=condition=Available deployment --all -n tekton-pipelines-resolvers --timeout=5m
}

install_cert_manager() {
  helm upgrade --install cert-manager cert-manager --repo https://charts.jetstack.io \
    --version "$CERT_MANAGER_VERSION" -n cert-manager --create-namespace \
    --set crds.enabled=true --wait --timeout 5m >/dev/null
}

# The images carry the name and tag of the release, so the chart under test
# runs with its own defaults and nothing is pulled in their place.
load_product_images() {
  local suffix file
  for suffix in "" "-dispatcher"; do
    file="$PRODUCT_DIR/Dockerfile${suffix/-/.}"
    docker build -q -t "ghcr.io/altikva/elpio$suffix:$VERSION" -f "$file" "$PRODUCT_DIR"
    if grep -q 'uv sync --frozen' "$file"; then
      docker run --rm -i --entrypoint python "ghcr.io/altikva/elpio$suffix:$VERSION" \
        -c "$(cat "$PRODUCT_DIR/hack/image_versions.py")" kopf < "$PRODUCT_DIR/uv.lock" ||
        fail "elpio$suffix: other packages than those of uv.lock"
    fi
    kind load docker-image "ghcr.io/altikva/elpio$suffix:$VERSION" --name "$CLUSTER"
  done
}

start_client() {
  kubectl run client -n "$NS" --image=curlimages/curl:8.11.1 --restart=Never --command -- sleep infinity
  kubectl wait pod/client -n "$NS" --for=condition=Ready --timeout=3m
}
ask() { kubectl exec -n "$NS" client -- curl -sS -m 90 "$@"; }
answers() { ask "http://$1.$NS.svc.cluster.local$2" | grep -q "$3"; }

# from_tools <script> <args...>: run a Python script in the tools pod. A server that
# has just started may refuse the first connection, which sends nothing.
from_tools() {
  local script=$1 try
  shift
  for try in 1 2 3 4 5; do
    if kubectl exec -i -n "$NS" tools -- python - "$@" <"$script" 2>"$WORK/tools.err"; then return 0; fi
    echo "try $try: $*: $(grep -v '^ ' "$WORK/tools.err" | tail -3 | tr '\n' ' ')" >&2
    grep -qiE "refused|timed? ?out|NoServers|ConnectionError|AMQPConnection|gaierror" "$WORK/tools.err" || break
    sleep 3
  done
  tail -25 "$WORK/tools.err" >&2
  echo "::error::$(basename "$script") $*: $(grep -v '^ ' "$WORK/tools.err" | tail -2 | tr '\n' ' ' | cut -c1-300)" >&2
  return 1
}

# A handler for the tasks, at http://counter/<prefix> for what it received.
start_counter() {
  kubectl apply -n "$NS" -f - <<'EOF'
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
}

diagnose() {
  local code=$? pod
  [ "$code" -ne 0 ] || return 0
  set +e
  trap - ERR
  echo "::group::objects"
  kubectl get nodes,elpiotenants -o wide
  # Why a pod waits for a place, and what the others have reserved.
  kubectl get events -A --field-selector reason=FailedScheduling | tail -20
  kubectl describe nodes | grep -A6 '^Allocated resources'
  kubectl get esvc,efn,elpiotasks,pvc,deploy,hpa,pods -n "$NS" -o wide
  for pod in ksvc domainmapping certificate externalsecret scaledobject interceptorroute httpscaledobject pipelinerun; do
    kubectl get "$pod" -n "$NS" -o wide
    kubectl describe "$pod" -n "$NS"
  done
  kubectl describe esvc,efn,elpiotasks -n "$NS"
  kubectl get events -n "$NS" --sort-by=.lastTimestamp | tail -60
  echo "::endgroup::"
  echo "::group::Elpio"
  kubectl get pods -n elpio-system -o wide
  kubectl logs -n elpio-system deploy/elpio-operator --tail=300
  kubectl logs -n elpio-system deploy/elpio-webhook --tail=50
  echo "::endgroup::"
  if kubectl get namespace knative-serving >/dev/null 2>&1; then
    echo "::group::Knative and its gateway"
    kubectl get pods -n knative-serving -o wide
    kubectl get pods -n kourier-system -o wide
    kubectl get sks,kpa,king,endpoints -n "$NS" -o wide
    # The addresses the gateway really uses: they may differ from those of the cluster.
    for pod in $(kubectl get pods -n kourier-system -l app=3scale-kourier-gateway -o jsonpath='{.items[*].status.podIP}'); do
      ask -m 10 "http://$pod:9000/clusters" | grep "^$NS/" | grep -E "health_flags|cx_connect_fail|rq_error|rq_total"
    done
    for pod in activator autoscaler controller net-kourier-controller; do
      echo "--- $pod"
      kubectl logs -n knative-serving "deploy/$pod" --tail=200 | cut -c1-600
    done
    echo "--- gateway"
    kubectl logs -n kourier-system deploy/3scale-kourier-gateway --tail=200 | cut -c1-600
    echo "::endgroup::"
  fi
  echo "::group::KEDA"
  kubectl get pods -n keda -o wide
  kubectl logs -n keda deploy/keda-operator --tail=80
  kubectl logs -n keda -l app.kubernetes.io/component=interceptor --all-containers --tail=80
  echo "::endgroup::"
  echo "::group::dispatchers"
  kubectl logs -n "$NS" -l elpio.io/task --all-containers --prefix --tail=40
  echo "::endgroup::"
  echo "::group::build pods"
  for pod in $(kubectl get pods -n "$NS" -l tekton.dev/pipelineRun -o name); do
    echo "--- $pod"
    kubectl logs -n "$NS" "$pod" --all-containers --tail=80
  done
  echo "::endgroup::"
  # What a trial adds for itself.
  if declare -F diagnose_more >/dev/null; then diagnose_more; fi
  return "$code"
}
trap diagnose EXIT
# A command that stops the script without a word of its own is named.
stopped() { echo "::error::$(basename "${BASH_SOURCE[1]}") line $1: ${2%%$'\n'*}"; }
set -E
trap 'stopped "$LINENO" "$BASH_COMMAND"' ERR
