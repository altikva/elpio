# MEASURE: the same with Helm, then a Knative service left alone and how to find it
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./lib.sh; set +x
helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version v1.22.0 --namespace cert-manager --create-namespace --set crds.enabled=true >/dev/null
kubectl -n cert-manager rollout status deployment/cert-manager-webhook --timeout=120s
must helm install elpio elpio-clone/deploy/helm/elpio -n elpio-system --create-namespace --wait --timeout 3m
ready
echo "--- a second service whose object is left alone on purpose"
sed 's/name: hello/name: alone/' hello.yaml > alone.yaml; elpio deploy -f alone.yaml
must kubectl wait --for=condition=Ready elpioservice/alone -n default --timeout=120s
must kubectl delete elpioservice alone -n default --cascade=orphan; sleep 5
remove
must timeout 120 kubectl delete crd elpioservices.elpio.io elpiofunctions.elpio.io elpiotasks.elpio.io elpiotenants.elpio.io
must helm uninstall elpio -n elpio-system
must timeout 120 kubectl delete namespace elpio-system
echo "--- find it by its label, then delete it"
[ "$(kubectl get ksvc -A -l app.kubernetes.io/managed-by=elpio -o name | wc -l)" = 1 ] || echo "::error::the label does not find the service left alone"
kubectl get ksvc -A -l app.kubernetes.io/managed-by=elpio
must kubectl delete ksvc -A -l app.kubernetes.io/managed-by=elpio
sleep 5; left "helm"
