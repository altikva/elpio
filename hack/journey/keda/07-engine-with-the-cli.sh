# GUESS: README l.65 'ELPIO_ENGINE=knative|keda' does not say where to set it; the first idea is in front of the documented 'elpio install' (l.252)
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
bash snap.sh | sort > snap-before-elpio.txt
engine() { kubectl -n elpio-system get deployment elpio-operator -o jsonpath='{range .spec.template.spec.containers[*].env[*]}{.name}={.value}{"\n"}{end}'; }
set -x
ELPIO_ENGINE=keda elpio install
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=150s
engine
kubectl -n elpio-system logs deployment/elpio-operator --tail=20
# If it still says knative: change it on the operator itself.
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
engine
# The CHANGELOG upgrades by running 'elpio install' again: is the engine kept?
elpio install
engine
