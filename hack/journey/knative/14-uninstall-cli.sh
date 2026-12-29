# MEASURE: the order of guides/uninstall.md with the command line: the CRDs, then the operator
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
elpio install
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
time timeout 120 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
timeout 120 kubectl delete -f elpio-clone/deploy/operator; echo "exit $?"
kubectl get crd,ns,clusterrole,clusterrolebinding -o name | grep elpio || echo "nothing of Elpio is left"
sleep 5; kubectl get ksvc -n default
