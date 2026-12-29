# MEASURE: does the service still sleep and wake once the operator went to the other engine?
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
for i in $(seq 1 30); do n=$(kubectl get pods -n default --no-headers 2>/dev/null | wc -l); [ "$n" = 0 ] && break; sleep 10; done
echo "$n pod(s) after $((i * 10))s"
ask() { curl -sS -o /dev/null -w "%{http_code} in %{time_total}s\n" --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/; }
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 >pf.log 2>&1 & PF=$!
trap "kill $PF" EXIT; sleep 4
ask; kubectl get pods -n default
echo "--- put back to KEDA by hand:"
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
sleep 70
kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
curl -sS --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/
