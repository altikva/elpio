# DOC: README l.43-49 for hello.yaml and l.253-257 for the commands, copied literally; what comes after 'elpio logs' is mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'EOF'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
EOF
set -x
elpio deploy -f hello.yaml         # the ElpioService shown above
elpio services                     # list ElpioServices
elpio status hello                 # readiness, conditions, URL
elpio logs hello                   # logs of its running pods: none before it is
                                   # reconciled, or once scaled to zero
# It was not finished yet, probably: wait, then look again.
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=240s
elpio services
elpio status hello
elpio logs hello
kubectl get elpioservice hello -n default -o yaml
kubectl get pods -n default
kubectl get scaledobject,interceptorroute,deployment,svc -n default
