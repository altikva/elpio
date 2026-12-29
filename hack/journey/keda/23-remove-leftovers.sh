# GUESS: nothing says that Helm keeps the CRDs and the namespace, nor that they have to go by hand; names taken from the previous step
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
timeout 120 kubectl delete crd elpioservices.elpio.io elpiofunctions.elpio.io elpiotasks.elpio.io elpiotenants.elpio.io
timeout 120 kubectl delete ns elpio-system
set +x
bash snap.sh | sort > snap-elpio-removed.txt
echo "--- by name:"; grep -iE 'elpio|hello' snap-elpio-removed.txt || echo "nothing named elpio or hello"
echo "--- difference with the cluster before Elpio (Traefik, installed in between, left out):"
diff snap-before-elpio.txt snap-elpio-removed.txt | grep -v traefik
