# MEASURE: the operator deleted first, then the CRDs: the way out by hand, then a new install that works
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./lib.sh; cli
timeout 120 kubectl delete -f elpio-clone/deploy/operator; echo "exit $?"
timeout 40 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
unmark
kubectl wait --for=delete crd/elpioservices.elpio.io --timeout=60s; echo "exit $?"
sleep 40; left
