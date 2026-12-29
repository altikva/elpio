# MEASURE: the deletion that waits ends once the operator is back, as guides/uninstall.md says
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
elpio install
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
time kubectl wait --for=delete crd/elpioservices.elpio.io --timeout=120s; echo "exit $?"
kubectl get crd | grep elpio
kubectl get ksvc,pods,secret -n default
kubectl -n elpio-system logs deployment/elpio-operator --tail=20
