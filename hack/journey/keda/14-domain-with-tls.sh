# DOC: README l.68 'Each ElpioService also supports' and l.74 'set ingress.host (and ingress.tls: true)'; the paragraph speaks of a Knative DomainMapping and does not say what happens with KEDA
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'Y'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
  ingress: { host: hello.example.test, tls: true }
Y
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
set -x
elpio deploy -f hello.yaml
kubectl wait --for=condition=DomainReady elpioservice/hello -n default --timeout=60s
elpio status hello
kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason} {.message}{"\n"}{end}'
kubectl get certificate,ingress,secret -A | grep -iE 'hello|NAME'
kubectl get interceptorroute -n default -o yaml
# Does the domain answer over HTTP, and does the former Host still do?
curl -sS -i --max-time 60 -H "Host: hello.example.test" http://127.0.0.1:18080/
curl -sS -i --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/
