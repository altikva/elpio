# GUESS: README l.76 and l.233 want cert-manager but give neither a command nor a link; command of cert-manager.io/docs/installation/helm, version of the table (README l.195)
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
helm install   cert-manager oci://quay.io/jetstack/charts/cert-manager   --version v1.22.0   --namespace cert-manager   --create-namespace   --set crds.enabled=true
for d in cert-manager cert-manager-cainjector cert-manager-webhook; do
  kubectl -n cert-manager rollout status deployment/$d --timeout=120s
done
kubectl get pods -n cert-manager
