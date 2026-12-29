# DOC: README l.258 and l.274, copied literally (the requests between them are mine)
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n kourier-system port-forward svc/kourier 18443:443 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
set -x
elpio rollback hello               # back to the previous revision (Knative engine)
curl -sS --max-time 90 --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/
elpio rollback hello --to-latest   # follow the latest version again
curl -sS --max-time 90 --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/
