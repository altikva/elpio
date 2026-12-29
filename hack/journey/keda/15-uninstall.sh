# MEASURE: the services, then the CRDs, then the operator, with KEDA; and the way out when the operator went first
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
git clone -q --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
. ./look.sh
left() { kubectl get crd,ns,clusterrole,clusterrolebinding -o name | grep elpio && echo "::error::something of Elpio is left"; [ -z "$(kubectl get ksvc,deployment,scaledobject,interceptorroute -n default -o name)" ] || echo "::error::objects of a service are left"; kubectl get ksvc,deployment,scaledobject,interceptorroute,service,pods -n default; }
time must timeout 120 kubectl delete elpiofunctions,elpioservices,elpiotasks,elpiotenants --all -A --cascade=foreground
time must timeout 120 kubectl delete -f elpio-clone/deploy/crds
time must timeout 120 kubectl delete -f elpio-clone/deploy/operator
sleep 40; left
echo "--- the operator first"
must elpio install; engine keda
elpio deploy -f hello.yaml; must kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
must timeout 120 kubectl delete -f elpio-clone/deploy/operator
timeout 40 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
must kubectl patch elpioservice.elpio.io hello -n default --type merge -p '{"metadata":{"finalizers":null}}'
must kubectl wait --for=delete crd/elpioservices.elpio.io --timeout=60s
sleep 40; left
