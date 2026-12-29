# MEASURE: the operator on KEDA, with the CLI, and a service that answers
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello.yaml <<'Y'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "one" }]
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
Y
elpio install
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda ELPIO_CLUSTER_ISSUER=company-ca
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s
ask() { curl -sS -o /dev/null -w "%{http_code} in %{time_total}s\n" --max-time 60 -H "Host: hello.default" http://127.0.0.1:18080/; }
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 >pf.log 2>&1 & PF=$!
trap "kill $PF" EXIT; sleep 4
ask
kubectl run inside -n default --image=curlimages/curl:8.10.1 --restart=Never --command -- curl -sS -i --max-time 20 http://hello.default.svc.cluster.local/
sleep 30; echo "--- the URL shown, from inside:"; kubectl logs inside -n default; kubectl delete pod inside -n default --wait=false
