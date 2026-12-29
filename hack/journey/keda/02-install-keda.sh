# GUESS: README l.192-193 names KEDA and its HTTP add-on with versions, no command nor link; commands of keda.sh, pinned to the versions of that table, in the namespace keda that README l.179 expects
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
helm repo add kedacore https://kedacore.github.io/charts
helm repo update
helm install keda kedacore/keda --namespace keda --create-namespace --version 2.21.0
kubectl wait --for=condition=Available deployment --all -n keda --timeout=200s
helm install http-add-on kedacore/keda-add-ons-http --namespace keda --version 0.16.0
kubectl wait --for=condition=Available deployment --all -n keda --timeout=200s
helm list -n keda
kubectl get pods,svc -n keda
