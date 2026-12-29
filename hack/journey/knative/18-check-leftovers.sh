# GUESS: the README has no list of what Elpio adds to a cluster; I compare with what the cluster held before
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
bash snap.sh | sort > snap-elpio-removed.txt
echo "--- by name:"; grep -iE 'elpio|hello' snap-elpio-removed.txt || echo "nothing named elpio or hello"
echo "--- difference with the cluster before Elpio (cert-manager, installed in between, left out):"
diff snap-before-elpio.txt snap-elpio-removed.txt | grep -v cert-manager
set -x
kubectl get crd,clusterrole,clusterrolebinding,ns,mutatingwebhookconfiguration,validatingwebhookconfiguration | grep -i elpio
kubectl get all,secret,configmap,role,rolebinding,lease -A -l app.kubernetes.io/managed-by=elpio
kubectl get clusterdomainclaim
kubectl get configmap config-network -n knative-serving -o jsonpath='{.data.autocreate-cluster-domain-claims}{"\n"}'
