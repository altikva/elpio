# GUESS: out of the README; uninstall pages of cert-manager and Knative
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
timeout 30 kubectl delete clusterissuer company-ca selfsigned-bootstrap
timeout 30 kubectl delete certificate company-ca -n cert-manager
timeout 60 helm uninstall cert-manager -n cert-manager
timeout 40 kubectl delete crd \
  issuers.cert-manager.io \
  clusterissuers.cert-manager.io \
  certificates.cert-manager.io \
  certificaterequests.cert-manager.io \
  orders.acme.cert-manager.io \
  challenges.acme.cert-manager.io
timeout 60 kubectl delete ns cert-manager
timeout 60 kubectl delete -f https://github.com/knative-extensions/net-kourier/releases/download/knative-v1.24.2/kourier.yaml
timeout 80 kubectl delete -f https://github.com/knative/serving/releases/download/knative-v1.24.2/serving-core.yaml
timeout 40 kubectl delete --ignore-not-found -f https://github.com/knative/serving/releases/download/knative-v1.24.2/serving-crds.yaml
set +x
bash snap.sh | sort > snap-end.txt
echo "--- difference with the empty cluster:"; diff snap-empty.txt snap-end.txt && echo "none"
