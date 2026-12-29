# DOC: README l.248 (Quickstart), copied literally
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
pip install elpio                  # the elpio CLI
elpio version
