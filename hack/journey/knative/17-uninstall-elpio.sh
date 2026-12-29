# GUESS: the README says nothing about removing Elpio and the CLI has no 'uninstall'; I took the manifests of a clone at the tag, and the order (CRDs while the operator still runs, then the operator) is mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl get elpioservices,elpiofunctions,elpiotasks,elpiotenants -A
git clone --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
timeout 120 kubectl delete -f elpio-clone/deploy/crds
timeout 180 kubectl delete -f elpio-clone/deploy/operator
