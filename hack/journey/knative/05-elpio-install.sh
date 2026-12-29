# DOC: README l.252 (Quickstart), copied literally; the checks that follow it are mine, the README gives none
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
bash snap.sh | sort > snap-before-elpio.txt
set -x
elpio install                      # applies the CRDs + operator
kubectl get ns
kubectl get all -n elpio-system
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
kubectl -n elpio-system logs deployment/elpio-operator --tail=30
set +x
bash snap.sh | sort > snap-elpio-installed.txt
echo "--- what 'elpio install' added:"; diff snap-before-elpio.txt snap-elpio-installed.txt
