# GUESS: out of the README; the end of the trial
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
kind delete cluster --name elpio-knative
# The CLI: the one of the documented command, when it worked, then mine.
python3 -m pip uninstall -y elpio
rm -rf venv
