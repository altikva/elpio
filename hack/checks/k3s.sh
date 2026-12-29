#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A published Elpio on k3s, with small nodes: a front end and an
#              API over HTTPS, what the platform takes at rest, what a node
#              downloads, and what happens when one node of three stops.
#
#   PRODUCT_DIR=../v0.3.0 ENGINE=knative NODES=1 hack/checks/k3s.sh
#   PRODUCT_DIR=../v0.3.0 ENGINE=keda NODES=3 SPREAD=yes hack/checks/k3s.sh
#
# A node is a container with the limits of a small machine. The nodes share the kernel, the
# disk and the processors of the host, and the network between them is that of the host: this
# measures memory, downloads and recovery, not the speed of real machines.
#
# Needs a Linux host with cgroup v2, docker, k3d, kubectl, helm, python3.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=hack/checks/lib.sh
. "$HERE/lib.sh"

ENGINE="${ENGINE:-knative}"
NODES="${NODES:-1}"
# yes: two copies or more of what carries the requests, on different nodes.
SPREAD="${SPREAD:-no}"
K3S_VERSION="${K3S_VERSION:-v1.35.12+k3s1}"
K3S_OTHER="${K3S_OTHER:-v1.36.8+k3s1}"
KNATIVE_VERSION="${KNATIVE_VERSION:-v1.24.0}"
KNATIVE_BEFORE="${KNATIVE_BEFORE:-v1.23.0}"
KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
KEDA_BEFORE="${KEDA_BEFORE:-2.20.2}"
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.0}"
KEDA_HTTP_BEFORE="${KEDA_HTTP_BEFORE:-0.15.0}"
CERT_MANAGER_BEFORE="${CERT_MANAGER_BEFORE:-v1.21.4}"
ELPIO_BEFORE="${ELPIO_BEFORE:-0.2.0}"
NODE_CPUS=2
NODE_MEMORY=4g
MBPS="${MBPS:-2}"
FRONT=app.example.test
WALLED=walled.example.test
API=api.example.test
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"

case "$ENGINE" in knative | keda) ;; *) fail "ENGINE is knative or keda" ;; esac
case "$NODES" in 1 | 3) ;; *) fail "NODES is 1 or 3" ;; esac

# --- reports -----------------------------------------------------------------------------

# table <title>: a Markdown table from the input, in the log, the summary and a notice.
table() {
  local text
  text=$(cat)
  printf '\n%s\n\n%s\n\n' "$1" "$text"
  printf '\n### %s\n\n%s\n' "$1" "$text" >>"$SUMMARY"
  # A notice holds one line: its line breaks are written %0A.
  note "$1%0A$(awk '{ gsub(/%/, "%25"); printf "%s%%0A", $0 }' <<<"$text")"
}

# --- nodes -------------------------------------------------------------------------------

node_names() { local i; for ((i = 0; i < NODES; i++)); do echo "k3d-$CLUSTER-server-$i"; done; }
node_ip() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1"; }
# The control group of a node as the host sees it: all that runs in it, k3s and pods.
group_of() {
  local id group
  id=$(docker inspect -f '{{.Id}}' "$1")
  group=$(find /sys/fs/cgroup -maxdepth 4 -type d -name "*$id*" -print -quit 2>/dev/null || true)
  [ -f "$group/memory.current" ] || fail "no control group for $1: this needs cgroup v2" >&2
  echo "$group"
}
stat_of() { awk -v key="$2" '$1 == key { print $2 }' "$1"; }
received_by() { docker exec "$1" cat /sys/class/net/eth0/statistics/rx_bytes; }

create_k3s() {
  local reserved try node
  # The kubelet sees all the processors of the host: what exceeds the limit is set aside.
  reserved=$(($(nproc) - NODE_CPUS))
  [ "$reserved" -ge 0 ] || fail "the host has fewer than $NODE_CPUS processors"
  local options=(--image "rancher/k3s:${K3S_VERSION/+/-}" --servers "$NODES"
    --servers-memory "$NODE_MEMORY" --kubeconfig-update-default=false --wait --timeout 6m)
  [ "$reserved" = 0 ] ||
    options+=(--k3s-arg "--kubelet-arg=system-reserved=cpu=$reserved@server:*")
  # Knative brings its own gateway, which wants the same ports.
  [ "$ENGINE" = keda ] || options+=(--k3s-arg "--disable=traefik@server:*")
  for try in 1 2 3; do
    if k3d cluster create "$CLUSTER" "${options[@]}"; then break; fi
    k3d cluster delete "$CLUSTER" || true
    [ "$try" -lt 3 ] || fail "k3s did not come up"
    sleep 20
  done
  for node in $(node_names); do
    # Without swap, as Kubernetes wants it.
    docker update --cpus "$NODE_CPUS" --memory "$NODE_MEMORY" --memory-swap "$NODE_MEMORY" "$node" >/dev/null
  done
  k3d kubeconfig get "$CLUSTER" >"$KUBECONFIG"
  kubectl wait node --all --for=condition=Ready --timeout=3m
  until_ok 240 "k3s has its own services" kubectl rollout status deploy/coredns deploy/metrics-server \
    deploy/local-path-provisioner -n kube-system --timeout=5s
  if [ "$ENGINE" = keda ]; then
    until_ok 300 "k3s has its gateway" kubectl rollout status deploy/traefik -n kube-system --timeout=5s
  fi
  kubectl create namespace "$NS"
  [ $((NODES * NODE_CPUS)) -le "$(nproc)" ] ||
    note "the $NODES nodes share the $(nproc) processors of the host: read their processor figures with care"
  kubectl get nodes -o wide
  kubectl get nodes -o custom-columns='NODE:.metadata.name,CPU:.status.allocatable.cpu,MEMORY:.status.allocatable.memory'
}

# at_rest <stage> [seconds]: memory and processor of each node with no request, and what the
# node received from the network since the last call.
at_rest() {
  local stage=$1 window=${2:-60} node group got start mb
  declare -A cpu_before
  sleep 45
  start=$(date +%s%N)
  for node in $(node_names); do
    cpu_before[$node]=$(stat_of "$(group_of "$node")/cpu.stat" usage_usec)
  done
  sleep "$window"
  for node in $(node_names); do
    group=$(group_of "$node")
    got=$(received_by "$node")
    mb=$(((got - ${RECEIVED[$node]:-0}) / 1000000))
    RECEIVED[$node]=$got
    # Of three nodes, each also receives what the others send: this is no download.
    [ "$NODES" = 1 ] || mb="-"
    awk -v stage="$stage" -v node="${node##*-}" -v mb="$mb" \
      -v now="$(cat "$group/memory.current")" -v cache="$(stat_of "$group/memory.stat" inactive_file)" \
      -v anon="$(stat_of "$group/memory.stat" anon)" \
      -v peak="$(cat "$group/memory.peak" 2>/dev/null || echo 0)" \
      -v cpu="$(($(stat_of "$group/cpu.stat" usage_usec) - cpu_before[$node]))" \
      -v ns="$(($(date +%s%N) - start))" 'BEGIN {
        printf "| %s | %s | %.0f MiB | %.0f MiB | %.0f MiB | %.2f | %s |\n",
          stage, node, (now - cache) / 1048576, anon / 1048576, peak / 1048576, cpu * 1000 / ns, mb }' \
      | tee -a "$WORK/rest"
  done
}
declare -A RECEIVED

rest_table() {
  {
    echo "| Stage | Node | Memory in use | of which programs | Peak, cache included | Processors | Received, MB |"
    echo "|---|---|---|---|---|---|---|"
    cat "$WORK/rest"
  } | table "At rest, $NODES node(s) of $NODE_CPUS processors and $NODE_MEMORY, $ENGINE"
}

# The part of each component: the memory that Kubernetes counts for its pods. What k3s runs
# outside of pods, its own server included, is not in it.
by_component() {
  until_ok 180 "the memory of the pods is known" kubectl top pods -A
  kubectl top pods -A --containers
  kubectl top pods -A --no-headers | awk '
    { sub(/Mi$/, "", $4); memory[$1] += $4; sub(/m$/, "", $3); cpu[$1] += $3; pods[$1]++ }
    END { for (name in memory) printf "| %s | %d | %d MiB | %d m |\n", name, pods[name], memory[name], cpu[name] }' |
    sort >"$WORK/components"
  { echo "| Namespace | Pods | Memory | Processors |"; echo "|---|---|---|---|"; cat "$WORK/components"; } |
    table "Pods at rest by component, $ENGINE, $NODES node(s)"
}

# Whether the size of the nodes is enough: nothing refused for lack of room, nothing killed.
room_left() {
  local node group waiting killed total=0
  kubectl describe nodes | grep -A8 '^Allocated resources' || true
  waiting=$(kubectl get pods -A --field-selector=status.phase=Pending --no-headers 2>/dev/null | wc -l)
  kubectl get pods -A --field-selector=status.phase=Pending
  for node in $(node_names); do
    group=$(group_of "$node")
    killed=$(stat_of "$group/memory.events" oom_kill)
    total=$((total + killed))
  done
  note "room: $((waiting)) pod(s) waiting for a place, $total program(s) killed for lack of memory"
}

# --- the platform ------------------------------------------------------------------------

apply_url() { kubectl apply --server-side --force-conflicts -f "$1" >/dev/null; }
all_available() { kubectl wait --for=condition=Available deployment --all -n "$1" --timeout=8m; }

install_knative() {
  local serving="https://github.com/knative/serving/releases/download/knative-$KNATIVE_VERSION"
  apply_url "$serving/serving-crds.yaml"
  kubectl wait --for=condition=Established crd --all --timeout=2m >/dev/null
  apply_url "$serving/serving-core.yaml"
  apply_url "https://github.com/knative/net-kourier/releases/download/knative-$KNATIVE_VERSION/kourier.yaml"
  kubectl patch configmap/config-network -n knative-serving --type merge -p '{"data":{
    "ingress-class":"kourier.ingress.networking.knative.dev",
    "autocreate-cluster-domain-claims":"true"}}'
  all_available knative-serving
  all_available kourier-system
}

install_keda() {
  apply_url "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml"
  all_available keda
  # The chart starts three interceptors and three scalers, which ask for 250m of processor
  # each. On one small node, no room is left for the operator of Elpio, and three copies on
  # the same machine protect from nothing.
  local copies=()
  [ "$NODES" = 3 ] || copies=(--set scaler.replicas=1 --set interceptor.replicas.min=1)
  helm upgrade --install keda-add-ons-http keda-add-ons-http --repo https://kedacore.github.io/charts \
    --version "$KEDA_HTTP_VERSION" -n keda ${copies[@]+"${copies[@]}"} --wait --timeout 8m >/dev/null
  if [ "$NODES" = 1 ]; then
    until_ok 180 "the HTTP add-on runs one copy of each part" single_http_add_on
  fi
}
# A setting that the chart does not know is ignored without a word: look at the result.
single_http_add_on() {
  [ "$(kubectl get deploy keda-add-ons-http-interceptor keda-add-ons-http-external-scaler -n keda \
    -o jsonpath='{.items[*].spec.replicas}')" = "1 1" ]
}

# A local authority under the name that Elpio asks for: no public one can check these domains.
local_authority() {
  kubectl apply -f - <<'EOF'
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: bootstrap }
spec: { selfSigned: {} }
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: { name: local-ca, namespace: cert-manager }
spec:
  isCA: true
  commonName: local-ca
  secretName: local-ca
  issuerRef: { name: bootstrap, kind: ClusterIssuer }
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: letsencrypt }
spec: { ca: { secretName: local-ca } }
EOF
  kubectl wait clusterissuer/letsencrypt --for=condition=Ready --timeout=2m
  field secret/local-ca '{.data.tls\.crt}' cert-manager | base64 -d >"$WORK/ca.crt"
}

# The KEDA engine of Elpio does not serve HTTPS: by hand, the gateway of k3s does, in front of
# the interceptor that wakes the services.
gateway_for_keda() {
  kubectl apply -n keda -f - <<EOF
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: { name: web }
spec:
  secretName: web-tls
  dnsNames: [$FRONT, $API]
  issuerRef: { name: letsencrypt, kind: ClusterIssuer }
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata: { name: web }
spec:
  ingressClassName: traefik
  tls: [{ hosts: [$FRONT, $API], secretName: web-tls }]
  rules:
    - host: $FRONT
      http: &to
        paths:
          - path: /
            pathType: Prefix
            backend: { service: { name: keda-add-ons-http-interceptor-proxy, port: { number: 8080 } } }
    - host: $API
      http: *to
    - host: $WALLED
      http: *to
EOF
  kubectl wait certificate/web -n keda --for=condition=Ready --timeout=2m
}

# Two copies or more, on different nodes, of every deployment of a namespace.
spread_namespace() {
  local ns=$1 name labels hpa copies
  for name in $(kubectl get deploy -n "$ns" -o jsonpath='{.items[*].metadata.name}'); do
    labels=$(kubectl get deploy "$name" -n "$ns" -o jsonpath='{.spec.selector.matchLabels}')
    kubectl patch deploy "$name" -n "$ns" -p '{"spec":{"template":{"spec":{"topologySpreadConstraints":[{
      "maxSkew":1,"topologyKey":"kubernetes.io/hostname","whenUnsatisfiable":"DoNotSchedule",
      "matchLabelKeys":["pod-template-hash"],"labelSelector":{"matchLabels":'"$labels"'}}]}}}}' >/dev/null
    hpa=$(kubectl get hpa -n "$ns" -o jsonpath='{range .items[?(@.spec.scaleTargetRef.name=="'"$name"'")]}{.metadata.name}{end}')
    copies=$(kubectl get deploy "$name" -n "$ns" -o jsonpath='{.spec.replicas}')
    if [ "$copies" -ge 2 ]; then
      echo "$ns/$name already has $copies"
    elif [ -n "$hpa" ]; then
      kubectl patch hpa "$hpa" -n "$ns" --type merge -p '{"spec":{"minReplicas":2}}'
    else
      kubectl scale deploy "$name" -n "$ns" --replicas=2
    fi
  done
  for name in $(kubectl get deploy -n "$ns" -o name); do
    until_ok 60 "$ns/$name has two copies or more" two_copies "$ns" "$name"
    kubectl rollout status "$name" -n "$ns" --timeout=5m
  done
}
two_copies() { [ "$(kubectl get "$2" -n "$1" -o jsonpath='{.spec.replicas}')" -ge 2 ]; }

spread_platform() {
  local ns
  for ns in "$@"; do spread_namespace "$ns"; done
  kubectl scale deploy/coredns -n kube-system --replicas=2
  kubectl rollout status deploy/coredns -n kube-system --timeout=5m
  if [ "$ENGINE" = keda ]; then
    kubectl scale deploy/traefik -n kube-system --replicas=2
    kubectl rollout status deploy/traefik -n kube-system --timeout=5m
  fi
}

# --- the application ---------------------------------------------------------------------

# One small image for both: a front end with a page, whose /api asks the other service.
build_application() {
  mkdir "$WORK/app"
  cat >"$WORK/app/app.py" <<'EOF'
import http.server, json, os, socket, urllib.request

API, API_HOST = os.environ.get("API_URL"), os.environ.get("API_HOST", "")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        code, kind, me = 200, "application/json", socket.gethostname()
        if not API:
            body = json.dumps({"answer": "from the api", "pod": me})
        elif self.path == "/api":
            try:
                request = urllib.request.Request(API, headers={"Host": API_HOST})
                body = urllib.request.urlopen(request, timeout=60).read().decode()
            except OSError as error:
                code, body = 502, json.dumps({"error": str(error)})
        else:
            kind, body = "text/html", f"<h1>the front end</h1><p>{me}</p>"
        body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


http.server.ThreadingHTTPServer(("", 8080), Handler).serve_forever()
EOF
  cat >"$WORK/app/Dockerfile" <<'EOF'
FROM python:3.12-alpine
COPY app.py /app.py
USER 65534
CMD ["python", "/app.py"]
EOF
  # Knative does not look for the digest of a "dev.local" image in a registry.
  docker build -q -t dev.local/app:1 "$WORK/app"
  k3d image import dev.local/app:1 -c "$CLUSTER"
}

# Tells the nodes that hold the copies. Different nodes are a preference of Knative and of
# Kubernetes, not a promise: this never fails the trial.
where_copies_are() {
  local name nodes label=serving.knative.dev/service
  [ "$ENGINE" = knative ] || label=elpio.io/service
  for name in api front; do
    nodes=$(kubectl get pods -n "$NS" -l "$label=$name" \
      -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort | uniq -c | awk '{printf "%s%s x%s", sep, $2, $1; sep=", "}') || true
    note "$ENGINE, copies of $name by node: ${nodes:-not read}"
  done
}
declare_application() { # <minScale>
  local inside="http://api.$NS.svc.cluster.local" inside_host="api.$NS.svc.cluster.local"
  if [ "$ENGINE" = keda ]; then
    inside=http://keda-add-ons-http-interceptor-proxy.keda.svc.cluster.local:8080 inside_host=$API
  fi
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: api }
spec:
  image: { repository: dev.local/app, tag: "1" }
  readinessProbe: { path: /healthz }
  resources: { requests: { cpu: 50m, memory: 64Mi } }
  scaling: { minScale: $1, maxScale: 4 }
  ingress: { host: $API, tls: true }
---
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: front }
spec:
  image: { repository: dev.local/app, tag: "1" }
  readinessProbe: { path: /healthz }
  resources: { requests: { cpu: 50m, memory: 64Mi } }
  scaling: { minScale: $1, maxScale: 4 }
  ingress: { host: $FRONT, tls: true }
  env:
    - { name: API_URL, value: "$inside" }
    - { name: API_HOST, value: "$inside_host" }
EOF
  local name
  for name in api front; do
    until_ok 300 "$name is Ready" is "elpioservice/$name" '{.status.ready}' true
  done
}

# https <node ip> <host> <path> [seconds]: from outside the cluster, checked against the authority.
https() {
  curl -sS -f -m "${4:-90}" --cacert "$WORK/ca.crt" --resolve "$2:443:$1" "https://$2$3"
}
serves() { [[ $(https "$1" "$2" "$3" 2>/dev/null) == *"$4"* ]]; }
serves_all() { # <node ip>
  serves "$1" "$FRONT" / "the front end" && serves "$1" "$FRONT" /api "from the api" &&
    serves "$1" "$API" / "from the api"
}
# Only the application lives in this namespace. No answer from the cluster is not "asleep".
asleep() { local pods; pods=$(kubectl get pods -n "$NS" -o name) && [ -z "$pods" ]; }

check_https() {
  local node
  for node in $(node_names); do
    until_ok 240 "HTTPS through ${node##*-}: the front end, its API, and the API itself" \
      serves_all "$(node_ip "$node")"
  done
  if curl -sS -m 20 --resolve "$FRONT:443:$(node_ip "k3d-$CLUSTER-server-0")" "https://$FRONT/" >/dev/null 2>&1; then
    fail "the certificate is accepted without the authority: the check proves nothing"
  fi
  note "$ENGINE on k3s: a front end and an API answer over HTTPS on each of the $NODES node(s)"
}

# --- a service of an isolated tenant -------------------------------------------------------

walled_answers() {
  [[ $(curl -sS -m 20 -H "Host: $WALLED" "http://$(node_ip "k3d-$CLUSTER-server-0")/" 2>/dev/null) == *"from the api"* ]]
}
# answers_within <seconds>
answers_within() {
  local end=$((SECONDS + $1))
  until walled_answers; do
    [ "$SECONDS" -lt "$end" ] || return 1
    sleep 3
  done
}

# k3s applies network policies, which not every cluster does. The one of a tenant only accepts
# the pods of its own namespace: does a request that comes through the gateway get in?
isolated_tenant() {
  local ns=walled
  kubectl apply -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: $ns }
spec: { networkIsolation: true }
EOF
  until_ok 60 "the tenant is isolated" kubectl get networkpolicy elpio-isolation -n "$ns"
  kubectl apply -n "$ns" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: api }
spec:
  image: { repository: dev.local/app, tag: "1" }
  readinessProbe: { path: /healthz }
  resources: { requests: { cpu: 50m, memory: 64Mi } }
  scaling: { minScale: 1, maxScale: 2 }
  ingress: { host: $WALLED }
EOF
  # A first answer can come before the policy reaches the new pod.
  sleep 30
  if [ "$ENGINE" = knative ]; then
    # Nor does an open connection prove anything: it can outlive the policy.
    kubectl rollout restart deploy/activator -n knative-serving
    kubectl rollout restart deploy/3scale-kourier-gateway -n kourier-system
    kubectl rollout status deploy/activator -n knative-serving --timeout=5m
    kubectl rollout status deploy/3scale-kourier-gateway -n kourier-system --timeout=5m
    sleep 30
  fi
  if answers_within 180; then
    note "$ENGINE: a service of an isolated tenant answers through the gateway"
    return 0
  fi
  kubectl get esvc,pods -n "$ns" -o wide
  kubectl describe esvc api -n "$ns" | tail -40
  # The same service without the policy: the only thing that changes.
  kubectl delete networkpolicy elpio-isolation -n "$ns"
  if answers_within 240; then
    echo "::warning::$ENGINE: a service of an isolated tenant does not answer through the gateway; it does once the network policy is removed"
  else
    echo "::warning::$ENGINE: the service of the tenant does not answer, with or without the network policy: nothing is proved"
    kubectl get esvc,pods -n "$ns" -o wide
    kubectl describe esvc api -n "$ns" | tail -40
  fi
}

# --- downloads ---------------------------------------------------------------------------

# The images that a manifest starts, one per line.
images_in() {
  sed -nE 's/^[ -]*(image|queue-sidecar-image): *"?([A-Za-z0-9.-]+[A-Za-z0-9._:@/-]*\/[A-Za-z0-9._:@/-]+)"? *$/\2/p' | sort -u
}
fetch() { curl -fsSL --retry 4 --retry-all-errors "$1"; }
k3s_url() { echo "https://github.com/k3s-io/k3s/releases/download/${1/+/%2B}"; }

downloads() {
  local lists="$WORK/lists" v chart bytes sets
  mkdir "$lists"
  # k3s: the program is downloaded again in full. Its images, without the gateway if unused.
  for v in "$K3S_VERSION" "$K3S_OTHER"; do
    fetch "$(k3s_url "$v")/k3s-images.txt" |
      { if [ "$ENGINE" = keda ]; then cat; else grep -v traefik; fi; } >"$lists/k3s-$v"
  done
  bytes=$(curl -fsSIL "$(k3s_url "$K3S_OTHER")/k3s" | tr -d '\r' | awk 'tolower($1) == "content-length:" { n = $2 } END { print n }')
  for v in "$CERT_MANAGER_BEFORE" "$CERT_MANAGER_VERSION"; do
    helm template cm cert-manager --repo https://charts.jetstack.io --version "$v" | images_in >"$lists/cm-$v"
  done
  for v in "$ELPIO_BEFORE" "$VERSION"; do
    printf 'ghcr.io/altikva/elpio:%s\nghcr.io/altikva/elpio-dispatcher:%s\n' "$v" "$v" >"$lists/elpio-$v"
  done
  sets=("k3s ($K3S_VERSION, then $K3S_OTHER)=$lists/k3s-$K3S_VERSION,$lists/k3s-$K3S_OTHER,$bytes"
    "cert-manager ($CERT_MANAGER_BEFORE, then $CERT_MANAGER_VERSION)=$lists/cm-$CERT_MANAGER_BEFORE,$lists/cm-$CERT_MANAGER_VERSION"
    "Elpio, operator and dispatcher ($ELPIO_BEFORE, then $VERSION)=$lists/elpio-$ELPIO_BEFORE,$lists/elpio-$VERSION")
  if [ "$ENGINE" = knative ]; then
    for v in "$KNATIVE_BEFORE" "$KNATIVE_VERSION"; do
      { fetch "https://github.com/knative/serving/releases/download/knative-$v/serving-core.yaml"
        fetch "https://github.com/knative/net-kourier/releases/download/knative-$v/kourier.yaml"; } |
        images_in >"$lists/knative-$v"
    done
    sets+=("Knative and its gateway ($KNATIVE_BEFORE, then $KNATIVE_VERSION)=$lists/knative-$KNATIVE_BEFORE,$lists/knative-$KNATIVE_VERSION")
  else
    for v in "$KEDA_BEFORE/$KEDA_HTTP_BEFORE" "$KEDA_VERSION/$KEDA_HTTP_VERSION"; do
      chart=${v#*/}
      { fetch "https://github.com/kedacore/keda/releases/download/v${v%/*}/keda-${v%/*}.yaml"
        helm template h keda-add-ons-http --repo https://kedacore.github.io/charts --version "$chart"; } |
        images_in >"$lists/keda-${v%/*}"
    done
    sets+=("KEDA and its HTTP add-on ($KEDA_BEFORE, then $KEDA_VERSION)=$lists/keda-$KEDA_BEFORE,$lists/keda-$KEDA_VERSION")
  fi
  tail -n +1 "$lists"/*
  python3 "$HERE/k3s_report.py" sizes "$MBPS" "${sets[@]}" >"$WORK/sizes"
  table "Downloads per node, $ENGINE (times computed for $MBPS Mbps, not measured)" <"$WORK/sizes"
}

# --- one node of three stops -------------------------------------------------------------

probe() { # <file> <node ip> <path> <expected>: one request a second, until $WORK/stop exists
  local start took answer why
  while [ ! -e "$WORK/stop" ]; do
    start=$(date +%s.%N)
    if answer=$(https "$2" "$FRONT" "$3" 4 2>&1) && [[ $answer == *"$4"* ]]; then
      why=ok
    else
      why=$(head -1 <<<"$answer" | cut -c1-150)
    fi
    took=$(awk -v a="$start" -v b="$(date +%s.%N)" 'BEGIN { print b - a }')
    echo "$start $took ${why:-empty answer}" >>"$1"
    sleep 1
  done
}
nodes_ready() { [ "$(kubectl get nodes --no-headers | awk '$2 == "Ready"' | wc -l)" -eq "$1" ]; }

one_node_stops() {
  local gateway_ns=kourier-system gateway=app=3scale-kourier-gateway target node files=() stop end back
  [ "$ENGINE" = knative ] || { gateway_ns=kube-system gateway=app.kubernetes.io/name=traefik; }
  # The worst one for the clients: a node that carries the gateway.
  target=$(kubectl get pods -n "$gateway_ns" -l "$gateway" -o jsonpath='{.items[0].spec.nodeName}')
  [ -n "$target" ] || fail "no gateway pod found in $gateway_ns"
  echo "$target stops. It carries:"
  kubectl get pods -A -o wide --field-selector "spec.nodeName=$target"
  echo "The application:"
  kubectl get pods -n "$NS" -o wide

  rm -f "$WORK/stop"
  for node in $(node_names); do
    [ "$node" != "$target" ] || continue
    files+=("$WORK/page-through-node-${node##*-}.txt" "$WORK/api-through-node-${node##*-}.txt")
    probe "$WORK/page-through-node-${node##*-}.txt" "$(node_ip "$node")" / "the front end" &
    probe "$WORK/api-through-node-${node##*-}.txt" "$(node_ip "$node")" /api "from the api" &
  done
  sleep 20
  python3 "$HERE/k3s_report.py" calm 0 15 "${files[@]}" || fail "the application did not answer before the stop"

  stop=$(date +%s.%N)
  # At once and without a warning, as when the power goes.
  docker kill "$target" >/dev/null
  end=$((SECONDS + 900))
  # Kubernetes moves the pods of a lost node after five minutes: watch past that point.
  sleep 420
  until python3 "$HERE/k3s_report.py" calm "$stop" 60 "${files[@]}"; do
    [ "$SECONDS" -lt "$end" ] || break
    sleep 10
  done
  python3 "$HERE/k3s_report.py" outage "$stop" "${files[@]}" >"$WORK/outage"
  python3 "$HERE/k3s_report.py" calm "$stop" 60 "${files[@]}" && back=yes || back=no
  echo "The cluster without $target:"
  kubectl get nodes || true
  kubectl get pods -A -o wide || true
  echo "First refusals:"
  awk '$3 != "ok"' "${files[@]}" | sort -n | sed -n 1,20p

  local how="as installed"
  [ "$SPREAD" = no ] || how="two copies or more on different nodes"
  table "One node of three stops, $ENGINE, platform $how" <"$WORK/outage"

  step "The node comes back"
  docker start "$target" >/dev/null
  until_ok 300 "three nodes are Ready" nodes_ready 3
  for node in $(node_names); do
    until_ok 300 "HTTPS through ${node##*-} again" serves_all "$(node_ip "$node")"
  done
  touch "$WORK/stop"
  wait
  [ "$back" = yes ] || fail "the application did not answer steadily again within 15 minutes"
  note "$ENGINE, platform $how: the application answers with one node of three stopped"
}

# --- the trial ---------------------------------------------------------------------------

step "k3s $K3S_VERSION, $NODES node(s) of $NODE_CPUS processors and $NODE_MEMORY"
create_k3s
[ "$NODES" = 3 ] || at_rest "k3s"

step "cert-manager $CERT_MANAGER_VERSION"
install_cert_manager
local_authority
[ "$NODES" = 3 ] || at_rest "+ cert-manager"

if [ "$ENGINE" = knative ]; then
  step "Knative $KNATIVE_VERSION"
  install_knative
  [ "$SPREAD" = no ] || spread_platform knative-serving kourier-system
else
  step "KEDA $KEDA_VERSION, HTTP add-on $KEDA_HTTP_VERSION"
  install_keda
  gateway_for_keda
  [ "$SPREAD" = no ] || spread_platform keda
fi
[ "$NODES" = 3 ] || at_rest "+ $ENGINE"

step "Elpio $VERSION, the published images"
helm install elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set "engine=$ENGINE" --wait --timeout 8m
kubectl get deploy -n elpio-system -o wide
note "Elpio $VERSION installs on k3s $K3S_VERSION with $ENGINE"
[ "$NODES" = 3 ] || at_rest "+ Elpio"

step "A front end and an API over HTTPS"
build_application
if [ "$NODES" = 1 ]; then
  declare_application 0
  check_https
  until_ok 480 "the application sleeps" asleep
  at_rest "+ application, asleep" 180
  first=$(date +%s%N)
  until_ok 120 "the application wakes up" serves "$(node_ip "$(node_names)")" "$FRONT" /api "from the api"
  note "$ENGINE: $((($(date +%s%N) - first) / 1000000)) ms for the first answer, with both services asleep"
  declare_application 1
  check_https
  at_rest "+ application, awake" 180
  rest_table
  by_component
  room_left
  step "What a node downloads"
  docker exec "$(node_names)" crictl images
  downloads
  step "A service of an isolated tenant"
  isolated_tenant
else
  declare_application 2
  check_https
  where_copies_are
  at_rest "all, application awake" 120
  rest_table
  by_component
  room_left
  step "One node of three stops"
  one_node_stops
  room_left
fi
echo "The trial went to its end."
