# MEASURE: what happens to a KEDA service that runs when the operator goes to Knative, with both installed, and back
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 >pf.log 2>&1 & A=$!
kubectl -n kourier-system port-forward svc/kourier 18081:80 >pf2.log 2>&1 & B=$!
trap "kill $A $B" EXIT; sleep 4
look() {
  echo "--- $1"
  echo "by the interceptor: $(curl -sS -m 20 -H 'Host: hello.default' http://127.0.0.1:18080/ 2>&1 | head -c 100)"
  echo "by Knative: $(curl -sS -m 20 -H 'Host: hello.default.example.test' http://127.0.0.1:18081/ 2>&1 | head -c 100)"
  elpio status hello 2>/dev/null
  kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
  kubectl get ksvc,deployment,scaledobject,interceptorroute,service -n default
}
set +x
look "on KEDA"
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=knative
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
sleep 45; look "45 s after the change to Knative"
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
sleep 45; look "45 s after the return to KEDA"
kubectl -n elpio-system logs deployment/elpio-operator --tail=20
