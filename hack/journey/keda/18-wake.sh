# GUESS: README l.147 'the interceptor of the HTTP add-on, which wakes a service at zero'; the request is mine, through the ingress
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n traefik port-forward svc/traefik 18443:443 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
S=$SECONDS   # in case it was not at rest yet at the end of the previous step
while [ $((SECONDS-S)) -lt 240 ]; do
  N=$(kubectl get pods -n default --no-headers 2>/dev/null | wc -l)
  echo "$((SECONDS-S))s: $N pod(s)"; [ "$N" -eq 0 ] && break; sleep 10
done
set -x
elpio services
elpio status hello
elpio logs hello
curl -sS -i --max-time 90 -w '\ntotal: %{time_total}s\n' --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/
kubectl get pods -n default
