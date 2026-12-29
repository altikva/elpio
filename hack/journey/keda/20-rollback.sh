# DOC: README l.258, copied literally; l.288 says that it changes nothing with the KEDA engine and to 'Deploy the previous file again'
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
set -x
elpio rollback hello               # back to the previous revision (Knative engine)
