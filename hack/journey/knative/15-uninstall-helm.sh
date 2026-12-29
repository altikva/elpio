# MEASURE: the order of guides/uninstall.md with Helm, then the way out when the operator went first
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version v1.22.0 --namespace cert-manager --create-namespace --set crds.enabled=true
kubectl -n cert-manager rollout status deployment/cert-manager-webhook --timeout=120s
chart=elpio-clone/deploy/helm/elpio
helm install elpio $chart -n elpio-system --create-namespace --wait --timeout 3m
until elpio deploy -f hello.yaml; do sleep 3; done
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
time timeout 120 kubectl delete crd elpioservices.elpio.io elpiofunctions.elpio.io elpiotasks.elpio.io elpiotenants.elpio.io; echo "exit $?"
helm uninstall elpio -n elpio-system
kubectl get all,secret -n elpio-system
timeout 120 kubectl delete namespace elpio-system; echo "exit $?"
kubectl get crd,ns,clusterrole,clusterrolebinding,mutatingwebhookconfiguration -o name | grep elpio || echo "nothing of Elpio is left"
