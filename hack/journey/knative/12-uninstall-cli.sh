# MEASURE: the services with their objects, then the CRDs, then the operator: three times, each on new CRDs
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
git clone -q --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
cat > lib.sh <<'Y'
must() { "$@" || echo "::error::failed: $*"; }
left() {
  kubectl get crd,ns,clusterrole,clusterrolebinding,mutatingwebhookconfiguration -o name | grep elpio && echo "::error::$1: something of Elpio is left"
  [ -z "$(kubectl get ksvc -A -o name)" ] || echo "::error::$1: a Knative service is left"
  kubectl get ksvc,pods -A | grep -E "NAME|hello"
}
ready() { until elpio deploy -f hello.yaml; do sleep 3; done; must kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s; }
remove() { time must timeout 120 kubectl delete elpiofunctions,elpioservices,elpiotasks,elpiotenants --all -A --cascade=foreground; kubectl get ksvc -A; }
Y
. ./lib.sh; set +x
for round in 1 2 3; do
  echo "--- round $round"
  [ $round = 1 ] || { elpio install >/dev/null; kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s; ready; }
  remove
  must timeout 120 kubectl delete -f elpio-clone/deploy/crds
  must timeout 120 kubectl delete -f elpio-clone/deploy/operator
  sleep 5; left "round $round"
done
