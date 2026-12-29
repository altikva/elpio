# GUESS: the README does not say where the DNS record of the host has to point (l.131 'point the DNS of the new host to the cluster'); again the Service kourier, port 443
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
kubectl -n kourier-system port-forward svc/kourier 18443:443 > pf.log 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 4
set -x
kubectl get svc -n kourier-system
for i in 1 2 3 4 5 6; do
  curl -fsS -i --max-time 60 --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/ && break
  sleep 10
done
openssl s_client -connect 127.0.0.1:18443 -servername hello.example.test </dev/null 2>/dev/null | openssl x509 -noout -subject -issuer -ext subjectAltName
