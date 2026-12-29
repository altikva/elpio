# GUESS: the README says neither how long a service takes to rest nor how to see it; the default cooldown of KEDA is 300 s
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
S=$SECONDS
while [ $((SECONDS-S)) -lt 430 ]; do
  N=$(kubectl get pods -n default --no-headers 2>/dev/null | wc -l)
  echo "$((SECONDS-S))s: $N pod(s)"; [ "$N" -eq 0 ] && break; sleep 10
done
set -x
kubectl get pods,scaledobject -n default
