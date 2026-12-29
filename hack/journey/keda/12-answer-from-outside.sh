# GUESS: README l.151 only gives addresses 'for clients in the cluster'; for a request from outside I used a port-forward to the interceptor
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
URL=$(kubectl get elpioservice hello -n default -o jsonpath='{.status.url}')
echo "URL shown by Elpio: '$URL'"
set -x
curl -sS -i --max-time 60 --connect-to "::127.0.0.1:18080" "$URL"
curl -sS -i --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/
kubectl get pods -n default
