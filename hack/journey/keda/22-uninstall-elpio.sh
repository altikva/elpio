# GUESS: the README says nothing about removing Elpio; 'helm uninstall' is the obvious command, then I look at what it leaves
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kubectl get elpioservices,elpiofunctions,elpiotasks,elpiotenants -A
helm uninstall elpio -n elpio-system
sleep 15
kubectl get crd,clusterrole,clusterrolebinding,ns,mutatingwebhookconfiguration,validatingwebhookconfiguration | grep -i elpio
kubectl get all,secret,configmap,certificate,issuer,lease -n elpio-system
set +x
bash snap.sh | sort > snap-helm-removed.txt
echo "--- left by 'helm uninstall':"; diff snap-before-elpio.txt snap-helm-removed.txt | grep -v traefik
