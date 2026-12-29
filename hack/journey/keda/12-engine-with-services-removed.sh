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
. ./look.sh; set +x
look "on KEDA"
for engine in knative keda; do
  elpio delete hello; kubectl wait --for=delete elpioservice/hello -n default --timeout=60s
  sleep 20; kubectl get ksvc,deployment,scaledobject,interceptorroute,service -n default
  elpio install --engine $engine
  kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
  elpio deploy -f hello.yaml
  kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
  look "on $engine, deployed again"
done
