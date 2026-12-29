# DOC: README l.259, copied literally, then l.141 for the Secret that stays; the checks are mine
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl get elpioservice hello -n default -o jsonpath='finalizers: {.metadata.finalizers}{"\n"}'
elpio delete hello
sleep 30
elpio services
kubectl get elpioservices,ksvc,domainmapping,certificate,certificaterequest,secret,pods,svc -n default
kubectl get clusterdomainclaim
kubectl delete secret hello-tls -n default
kubectl get secret -n default
