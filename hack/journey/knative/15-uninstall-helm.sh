# MEASURE: the services, then the CRDs, then the release, with Helm
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./lib.sh
helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version v1.22.0 --namespace cert-manager --create-namespace --set crds.enabled=true >/dev/null
kubectl -n cert-manager rollout status deployment/cert-manager-webhook --timeout=120s
helm install elpio elpio-clone/deploy/helm/elpio -n elpio-system --create-namespace --wait --timeout 3m
ready
time timeout 120 kubectl delete elpiofunctions,elpioservices,elpiotasks,elpiotenants --all -A; echo "exit $?"
time timeout 120 kubectl delete crd elpioservices.elpio.io elpiofunctions.elpio.io elpiotasks.elpio.io elpiotenants.elpio.io; echo "exit $?"
helm uninstall elpio -n elpio-system
kubectl get all,secret -n elpio-system
timeout 120 kubectl delete namespace elpio-system; echo "exit $?"
sleep 40; left
