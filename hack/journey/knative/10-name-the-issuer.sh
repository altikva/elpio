# DOC: README l.104 'Without Helm, set ELPIO_CLUSTER_ISSUER in the environment of the operator' and l.77-78 'set autocreate-cluster-domain-claims: "true" in the config-network ConfigMap'; neither gives the command: the names of the Deployment and of the namespaces are mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_CLUSTER_ISSUER=company-ca
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
kubectl patch configmap/config-network -n knative-serving --type merge \
  --patch '{"data":{"autocreate-cluster-domain-claims":"true"}}'
kubectl get configmap config-network -n knative-serving -o jsonpath='{.data.autocreate-cluster-domain-claims}{"\n"}'
