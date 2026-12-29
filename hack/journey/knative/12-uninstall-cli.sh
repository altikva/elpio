# MEASURE: the services, then the CRDs, then the operator, with the command line
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
git clone -q --depth 1 --branch v0.3.5 https://github.com/altikva/elpio elpio-clone
cat > lib.sh <<'Y'
left() { kubectl get crd,ns,clusterrole,clusterrolebinding,mutatingwebhookconfiguration -o name | grep elpio || echo "nothing of Elpio is left"; kubectl get ksvc,pods -n default; }
ready() { until elpio deploy -f hello.yaml; do sleep 3; done; kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=120s; }
cli() { elpio install; kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=120s; ready; }
unmark() {
  for kind in elpioservice elpiofunction elpiotask; do
    kubectl get "$kind.elpio.io" -A --no-headers -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name |
      while read -r ns name; do
        kubectl patch "$kind.elpio.io" "$name" -n "$ns" --type merge -p '{"metadata":{"finalizers":null}}'
      done
  done
}
Y
time timeout 120 kubectl delete elpiofunctions,elpioservices,elpiotasks,elpiotenants --all -A; echo "exit $?"
time timeout 120 kubectl delete -f elpio-clone/deploy/crds; echo "exit $?"
time timeout 120 kubectl delete -f elpio-clone/deploy/operator; echo "exit $?"
sleep 40; . ./lib.sh; left
