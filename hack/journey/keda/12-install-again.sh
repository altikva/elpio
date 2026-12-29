# MEASURE: what a second 'elpio install' does to a KEDA service that runs
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'Y'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "two" }]
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
Y
ask() { curl -sS -o /dev/null -w "%{http_code} in %{time_total}s\n" --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/; }
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 >pf.log 2>&1 & PF=$!
trap "kill $PF" EXIT; sleep 4
objects() { kubectl get deployment,scaledobject,interceptorroute,svc -n default; }
env() { kubectl -n elpio-system get deployment elpio-operator -o jsonpath='{range .spec.template.spec.containers[*].env[*]}{.name}={.value}{"\n"}{end}'; }
objects; ask
elpio install | tail -1
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
echo "--- the settings of the operator after it:"; env
for i in $(seq 1 9); do echo "$(date +%T) $(ask)"; sleep 10; done
objects; elpio status hello
kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
echo "--- an update of the service, with this operator:"
elpio deploy -f hello.yaml; sleep 45
elpio status hello
kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
curl -sS --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/
kubectl -n elpio-system logs deployment/elpio-operator --tail=15
