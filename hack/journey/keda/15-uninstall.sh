# MEASURE: the services, then the CRDs, then the operator, with KEDA; and the way out when the operator went first
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
git clone -q --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
left() { kubectl get crd,ns,clusterrole,clusterrolebinding -o name | grep elpio || echo "nothing of Elpio is left"; kubectl get ksvc,deployment,scaledobject,interceptorroute,service,pods -n default; }
time timeout 120 kubectl delete elpiofunctions,elpioservices,elpiotasks,elpiotenants --all -A; echo "exit $?"
time timeout 120 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
time timeout 120 kubectl delete -f elpio-clone/deploy/operator; echo "exit $?"
sleep 40; left
echo "--- the operator first"
elpio install --engine keda; kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
elpio deploy -f hello.yaml; kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
timeout 120 kubectl delete -f elpio-clone/deploy/operator
timeout 40 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
kubectl patch elpioservice.elpio.io hello -n default --type merge -p '{"metadata":{"finalizers":null}}'
kubectl wait --for=delete crd/elpioservices.elpio.io --timeout=60s; echo "exit $?"
sleep 40; left
