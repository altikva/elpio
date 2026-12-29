# GUESS: the README has no 'update' step; I ran 'elpio deploy -f' again on the changed file (its --help says 'Create/update'), and took the literal env value from examples/hello.yaml since the README only shows valueFrom
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'Y'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env:
    - name: TARGET
      value: "version two"
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
  ingress: { host: hello.example.test, tls: true }
Y
kubectl -n kourier-system port-forward svc/kourier 18443:443 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
set -x
elpio deploy -f hello.yaml
elpio status hello
for i in $(seq 1 18); do
  A=$(curl -sS --max-time 15 --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/); echo "$A"
  case "$A" in *"version two"*) break;; esac; sleep 5
done
elpio status hello
kubectl get revisions -n default
