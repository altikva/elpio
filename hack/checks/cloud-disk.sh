#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The same build on the disks of a cloud provider, on a cluster that
#              already exists, with the two steps on one node, then on two.
# Usage: PRODUCT_DIR=<checkout> bash hack/checks/cloud-disk.sh <kube-context>
# It creates no cluster. It installs Tekton, changes one of its settings, and
# cordons a node for a while: use a cluster made for this check and nothing else.
# If it stops half-way, delete the demo namespace before the cluster: disks
# outlive the cluster that asked for them.
set -euo pipefail
CONTEXT="${1:?give the kube-context of the throwaway cluster}"
. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/volume.sh"

# Its own kubeconfig, so the current context of the caller is neither used nor changed.
(umask 077 && kubectl config view --raw --minify --flatten --context "$CONTEXT" >"$WORK/kubeconfig")
export KUBECONFIG="$WORK/kubeconfig"

step "Cluster $CONTEXT"
kubectl version
kubectl get nodes -L topology.kubernetes.io/zone
kubectl get storageclass
for ns in "$NS" tekton-pipelines elpio-system; do
  [ -z "$(kubectl get namespace "$ns" --ignore-not-found -o name)" ] || fail "namespace $ns exists: this is not a fresh cluster"
done
[ -z "$(kubectl get pv -o name)" ] || fail "the cluster already has volumes: this is not a fresh cluster"
[ "$(kubectl get nodes --no-headers | wc -l | tr -d ' ')" -ge 2 ] || fail "two nodes are needed"
zones=$(kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.labels.topology\.kubernetes\.io/zone}{"\n"}{end}' | sort -u | wc -l | tr -d ' ')
[ "$zones" = 1 ] || fail "the nodes must be in one zone"

kubectl create namespace "$NS"
install_tekton
kubectl apply -n "$NS" -f "$PRODUCT_DIR/deploy/tekton"
check_control
start_registry

step "Tekton as installed: one node"
build 1 no

step "Tekton without its node affinity: the disk moves to another node"
kubectl patch configmap feature-flags -n tekton-pipelines --type merge -p '{"data":{"coschedule":"disabled"}}'
kubectl rollout restart deploy/tekton-pipelines-controller -n tekton-pipelines
kubectl rollout status deploy/tekton-pipelines-controller -n tekton-pipelines --timeout=3m
build 2 yes

step "Giving the disks back"
kubectl delete pipelinerun --all -n "$NS"
kubectl delete namespace "$NS" --timeout=5m
no_disk() { [ -z "$(kubectl get pv -o name)" ]; }
until_ok 300 "no disk is left" no_disk
echo "Builds on cloud disks went as expected. The cluster itself is still there: delete it."
