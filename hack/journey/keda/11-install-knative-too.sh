# GUESS: README l.250-251 wants 'a serving engine installed', with no command nor link; commands of knative.dev/docs (install with YAML), choice of Kourier (only named at README l.314) and of the 'No DNS' option are mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl apply -f https://github.com/knative/serving/releases/download/knative-v1.24.2/serving-crds.yaml
kubectl wait --for=condition=Established crd --all --timeout=60s
kubectl apply -f https://github.com/knative/serving/releases/download/knative-v1.24.2/serving-core.yaml
kubectl apply -f https://github.com/knative-extensions/net-kourier/releases/download/knative-v1.24.2/kourier.yaml
kubectl patch configmap/config-network \
  --namespace knative-serving \
  --type merge \
  --patch '{"data":{"ingress-class":"kourier.ingress.networking.knative.dev"}}'
kubectl patch configmap/config-domain \
  --namespace knative-serving \
  --type merge \
  --patch '{"data":{"example.test":""}}'
kubectl wait --for=condition=Available deployment --all -n knative-serving --timeout=240s
kubectl wait --for=condition=Available deployment --all -n kourier-system --timeout=60s
kubectl get pods -n knative-serving
kubectl --namespace kourier-system get service kourier
