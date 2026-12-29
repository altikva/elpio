# GUESS: the README only has the 'helm upgrade elpio deploy/helm/elpio -n elpio-system' of l.101, never the install; 'engine' comes from deploy/helm/elpio/values.yaml, the clone from the CHANGELOG
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
cd elpio-clone || exit 1
helm install elpio deploy/helm/elpio -n elpio-system --create-namespace --set engine=keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
kubectl -n elpio-system rollout status deployment/elpio-webhook --timeout=180s
kubectl get pods -n elpio-system
kubectl -n elpio-system get deployment elpio-operator -o jsonpath='{range .spec.template.spec.containers[*].env[*]}{.name}={.value}{"\n"}{end}'
kubectl -n elpio-system logs deployment/elpio-operator --tail=30
