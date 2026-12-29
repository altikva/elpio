# MEASURE: the CRDs deleted at once while the operator runs, from a clean state; then the way out if it waits
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./lib.sh; cli
time timeout 60 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
kubectl get crd | grep elpio
kubectl -n elpio-system logs deployment/elpio-operator --tail=15
unmark
kubectl wait --for=delete crd/elpioservices.elpio.io --timeout=60s; echo "exit $?"
timeout 120 kubectl delete -f elpio-clone/deploy/operator; echo "exit $?"
sleep 40; left
