# MEASURE: does the URL that Elpio shows answer from inside the cluster?
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl run inside -n default --image=curlimages/curl:8.10.1 --restart=Never --command -- curl -sS -i --max-time 60 http://hello.default.svc.cluster.local/
kubectl wait pod/inside -n default --for=jsonpath='{.status.phase}'=Succeeded --timeout=90s
kubectl logs inside -n default
