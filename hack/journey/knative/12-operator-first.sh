# MEASURE: does removing the operator before the services block the deletion of the CRDs?
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
git clone -q --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
kubectl delete -f elpio-clone/deploy/operator
time timeout 60 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
kubectl get crd | grep elpio
kubectl get elpioservice hello -n default -o jsonpath='{.metadata.deletionTimestamp} {.metadata.finalizers}{"\n"}'
kubectl get ksvc,pods -n default
