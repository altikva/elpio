# MEASURE: the engine changed from Knative to KEDA while a service runs
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./look.sh; set +x
kubectl delete elpioservice hello -n default --cascade=foreground
engine knative
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
served_by knative; until_200 knative; look "on Knative"
engine keda
sleep 60; served_by keda; look "60 s after the change to KEDA"
echo "--- the way out: remove it, then deploy it again"
kubectl delete elpioservice hello -n default --cascade=foreground
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
served_by keda; until_200 keda; look "deployed again on KEDA"
