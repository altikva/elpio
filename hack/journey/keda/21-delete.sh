# DOC: README l.259, copied literally; l.141 for the Secret, with the name it announces; the checks, and the deletion of my own Ingress, are mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl get elpioservice hello -n default -o jsonpath='finalizers: {.metadata.finalizers}{"\n"}'
elpio delete hello
sleep 45
elpio services
kubectl get elpioservices,scaledobject,interceptorroute,deployment,svc,pods,hpa,secret,certificate -n default
kubectl delete secret hello-tls -n default
kubectl delete -f hello-ingress.yaml
sleep 5
kubectl delete secret hello-example-test-tls -n keda
