# GUESS: the README promises scale-to-zero (l.10, l.49) but says neither how long it takes nor how to see it; knative.dev says 60 s without a request, then up to 30 s
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n kourier-system port-forward svc/kourier 18443:443 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
S=$SECONDS
while [ $((SECONDS-S)) -lt 330 ]; do
  N=$(kubectl get pods -n default --no-headers 2>/dev/null | wc -l)
  echo "$((SECONDS-S))s: $N pod(s)"; [ "$N" -eq 0 ] && break; sleep 10
done
set -x
kubectl get pods -n default
elpio services
elpio status hello
elpio logs hello
curl -sS -i --max-time 90 -w '\ntotal: %{time_total}s\n' --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/
kubectl get pods -n default
