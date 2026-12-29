# MEASURE: the engine changed from Knative to KEDA while a service runs
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./look.sh; set +x
elpio delete hello; kubectl wait --for=delete elpioservice/hello -n default --timeout=60s; sleep 20
elpio install --engine knative
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
look "on Knative"
elpio install --engine keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
sleep 60; look "60 s after the change to KEDA"
echo "--- the way out: remove it, then deploy it again"
elpio delete hello; kubectl wait --for=delete elpioservice/hello -n default --timeout=60s; sleep 20
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
look "deployed again on KEDA"
