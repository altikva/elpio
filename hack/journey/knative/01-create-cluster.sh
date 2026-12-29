# GUESS: README l.250 only says 'point kubectl at any cluster (kind, minikube, GKE, EKS, ...)'; no Kubernetes version and no size of the nodes are given
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kind create cluster --name elpio-knative --wait 180s
kubectl version
kubectl get nodes -o wide
set +x
# My own helper, no part of the product: a list of what the cluster holds, to compare before and after.
cat > snap.sh <<'EOF'
kubectl get crd,ns,clusterrole,clusterrolebinding,mutatingwebhookconfiguration,validatingwebhookconfiguration,apiservice,ingressclass,priorityclass,pv -o name 2>/dev/null
for r in $(kubectl api-resources --verbs=list --namespaced -o name 2>/dev/null | grep -vE '^(events|pods|endpoints|endpointslices|controllerrevisions|replicasets)'); do
  kubectl get "$r" -A --ignore-not-found --no-headers -o custom-columns=NS:.metadata.namespace,N:.metadata.name 2>/dev/null | awk -v r="$r" '{print $1"/"r"/"$2}'
done
EOF
bash snap.sh | sort > snap-empty.txt; wc -l snap-empty.txt
