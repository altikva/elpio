# DOC: README l.74-80 and l.89 (ingress: { host: ..., tls: true }), added to the hello.yaml of l.43-49; the wait and the checks are mine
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
set -x
elpio deploy -f hello.yaml
elpio status hello
kubectl wait --for=condition=DomainReady elpioservice/hello -n default --timeout=180s
elpio status hello
kubectl get elpioservice hello -n default -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason} {.message}{"\n"}{end}'
kubectl get domainmapping,certificate,secret -n default
kubectl get clusterdomainclaim
kubectl describe certificaterequests -n default | tail -30
