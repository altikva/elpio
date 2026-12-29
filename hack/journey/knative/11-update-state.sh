# MEASURE: how long is the service shown as not ready after an update that works, and why?
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'Y'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "version two" }]
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
Y
elpio deploy -f hello.yaml
for i in $(seq 1 40); do
  echo "$(date +%T) ready=$(kubectl get elpioservice hello -n default -o jsonpath='{.status.ready}') knative=$(kubectl get ksvc hello -n default -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')"
  sleep 1
done
kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
