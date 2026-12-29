# DOC: README l.101, copied literally (from the root of the clone, which the README does not say)
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
cd elpio-clone || exit 1
helm upgrade elpio deploy/helm/elpio -n elpio-system --reuse-values --set certificates.clusterIssuer=company-ca
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
helm get values elpio -n elpio-system
