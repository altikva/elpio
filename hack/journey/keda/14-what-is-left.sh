# MEASURE: KEDA to Knative and back with a service that runs: what is left, and how to remove it
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
. ./look.sh; set +x
for engine in knative keda; do
  elpio install --engine $engine
  kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
  sleep 45; look "$engine, 45 s after the change"
done
kubectl get ksvc hello -n default -o jsonpath='{.metadata.ownerReferences}{"\n"}'
kubectl delete ksvc hello -n default --timeout=60s; echo "exit $?"
sleep 10; until_200 keda; look "after the Knative object is removed"
