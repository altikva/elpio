# DOC: README l.153, address of the interceptor and 'Host: <service>.<namespace>', for clients in the cluster; the pod that runs curl is mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl run curl-hello -n default --image=curlimages/curl:8.10.1 --restart=Never --command -- \
  curl -sS -i --max-time 90 -H "Host: hello.default" http://keda-add-ons-http-interceptor-proxy.keda:8080/
for i in $(seq 1 24); do
  P=$(kubectl get pod curl-hello -n default -o jsonpath='{.status.phase}')
  case "$P" in Succeeded|Failed) break;; esac; sleep 5
done
kubectl logs curl-hello -n default
kubectl delete pod curl-hello -n default
elpio status hello
