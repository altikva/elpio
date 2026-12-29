# MEASURE: the services removed, the engine changed, the services deployed again: to Knative, then back to KEDA
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl get pods -A | grep -v Running
kubectl describe pod -n kourier-system | tail -15
# For this small machine only: two engines ask for more than it has.
kubectl set resources deployment --all -n knative-serving --requests=cpu=10m
kubectl set resources deployment --all -n kourier-system --requests=cpu=10m
for ns in knative-serving kourier-system; do kubectl wait --for=condition=Available deployment --all -n $ns --timeout=90s; done
cat > look.sh <<'Y'
look() {
  echo "--- $1"
  kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 >/dev/null 2>&1 & A=$!
  kubectl -n kourier-system port-forward svc/kourier 18081:80 >/dev/null 2>&1 & B=$!
  sleep 4
  echo "by KEDA: $(curl -sS -m 30 -H 'Host: hello.default' http://127.0.0.1:18080/ 2>&1 | head -c 100)"
  echo "by Knative: $(curl -sS -m 30 -H 'Host: hello.default.example.test' http://127.0.0.1:18081/ 2>&1 | head -c 100)"
  kill $A $B
  elpio status hello 2>/dev/null
  kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
  kubectl get ksvc,deployment,scaledobject,interceptorroute,service -n default
}
Y
cat >> look.sh <<'Y'
must() { "$@" || echo "::error::failed: $*"; }
engine() {
  must kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=$1
  must kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
}
served_by() {
  local now; now=$(kubectl get elpioservice hello -n default -o jsonpath='{.status.engine}')
  [ "$now" = "$1" ] || echo "::error::the engine is $now, not $1"
}
until_200() {
  local ns=keda svc=keda-add-ons-http-interceptor-proxy port=8080 host=hello.default pid code
  [ "$1" = keda ] || { ns=kourier-system; svc=kourier; port=80; host=hello.default.example.test; }
  for _ in $(seq 60); do
    kubectl -n $ns port-forward svc/$svc 18090:$port >/dev/null 2>&1 & pid=$!
    sleep 1; code=$(curl -s -o /dev/null -m 20 -w '%{http_code}' -H "Host: $host" http://127.0.0.1:18090/)
    kill $pid; [ "$code" = 200 ] && return 0
  done
  echo "::error::no 200 on $1"; return 1
}
Y
. ./look.sh; set +x
look "on KEDA"
for engine in knative keda; do
  from=$SECONDS
  time must timeout 120 kubectl delete elpioservice hello -n default --cascade=foreground
  kubectl get ksvc,deployment,scaledobject,interceptorroute,service -n default
  engine $engine
  elpio deploy -f hello.yaml
  must kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
  served_by $engine
  until_200 $engine && echo "::notice::to $engine: no answer for $((SECONDS - from)) s, from the deletion to the first 200"
  look "on $engine, deployed again"
done
