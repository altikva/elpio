# MEASURE: is a service whose image does not exist shown as ready?
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'Y'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: broken
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: no-such-tag }
  env: [{ name: TARGET, value: "one" }]
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
Y
elpio deploy -f hello.yaml
sleep 40; elpio status broken
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 >pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
curl -sS -i --max-time 40 -H "Host: broken.default" http://127.0.0.1:18080/
sleep 20; elpio status broken; kubectl get pods -n default
kubectl get elpioservice broken -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
elpio delete broken
