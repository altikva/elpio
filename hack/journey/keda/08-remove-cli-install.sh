# GUESS: the engine does not look like a setting of 'elpio install', so I go for the Helm chart; how to remove the first install is nowhere, so I delete the manifests of a clone at the tag
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
git clone --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
timeout 120 kubectl delete -f elpio-clone/deploy/crds
timeout 180 kubectl delete -f elpio-clone/deploy/operator
set +x
bash snap.sh | sort > snap-cli-removed.txt
echo "--- left by 'elpio install':"; diff snap-before-elpio.txt snap-cli-removed.txt && echo "nothing"
