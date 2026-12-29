# GUESS: the README never sends a request; it stops at 'elpio status' and its URL (l.255). I had to know that the request goes to the Service kourier, and that kind gives it no address, hence a port-forward
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n kourier-system port-forward svc/kourier 18080:80 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
URL=$(kubectl get elpioservice hello -n default -o jsonpath='{.status.url}')
echo "URL shown by Elpio: '$URL'"
set -x
kubectl get ksvc -n default
curl -sS -i --max-time 60 --connect-to "::127.0.0.1:18080" "$URL"
curl -sS -i --max-time 60 -H "Host: hello.default.example.test" http://127.0.0.1:18080
kubectl get pods -n default
