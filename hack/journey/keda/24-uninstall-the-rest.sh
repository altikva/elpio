# GUESS: out of the README; uninstall pages of the HTTP add-on, KEDA and cert-manager, then the namespaces
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
timeout 40 helm uninstall traefik -n traefik
timeout 40 kubectl delete ns traefik
kubectl get crd -o name | grep -E 'traefik\.io|gateway\.networking\.k8s\.io|hub\.traefik' | xargs -r timeout 40 kubectl delete
timeout 40 helm uninstall http-add-on --namespace keda
timeout 30 kubectl delete crd httpscaledobjects.http.keda.sh interceptorroutes.http.keda.sh
timeout 40 helm uninstall keda --namespace keda
timeout 60 kubectl delete ns keda
timeout 20 kubectl delete clusterissuer company-ca selfsigned-bootstrap
timeout 20 kubectl delete certificate company-ca -n cert-manager
timeout 40 helm uninstall cert-manager -n cert-manager
timeout 40 kubectl delete crd \
  issuers.cert-manager.io \
  clusterissuers.cert-manager.io \
  certificates.cert-manager.io \
  certificaterequests.cert-manager.io \
  orders.acme.cert-manager.io \
  challenges.acme.cert-manager.io
timeout 40 kubectl delete ns cert-manager
set +x
bash snap.sh | sort > snap-end.txt
echo "--- difference with the empty cluster:"; diff snap-empty.txt snap-end.txt && echo "none"
