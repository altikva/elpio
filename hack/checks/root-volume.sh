#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A function build on real ext4 volumes that belong to root and are
#              bound to one node, on a kind cluster with three workers.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
. "$(dirname "$0")/volume.sh"

WORKERS=3
DISKS=2

step "One ext4 file system per disk, $DISKS disks per node"
config="$WORK/kind.yaml"
printf 'kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnodes:\n  - role: control-plane\n' >"$config"
for w in $(seq "$WORKERS"); do
  printf '  - role: worker\n    extraMounts:\n' >>"$config"
  for d in $(seq "$DISKS"); do
    truncate -s 2G "$WORK/disk-$w-$d.img"
    mkfs.ext4 -q "$WORK/disk-$w-$d.img"
    sudo mkdir -p "/mnt/elpio/$w-$d"
    sudo mount -o loop "$WORK/disk-$w-$d.img" "/mnt/elpio/$w-$d"
    printf '      - { hostPath: /mnt/elpio/%s-%s, containerPath: /disks/%s }\n' "$w" "$d" "$d" >>"$config"
  done
done
ls -ldn /mnt/elpio/*
create_cluster "$config"

kubectl delete storageclass standard
kubectl apply -f - <<'EOF'
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: disks
  annotations: { storageclass.kubernetes.io/is-default-class: "true" }
provisioner: kubernetes.io/no-provisioner
volumeBindingMode: WaitForFirstConsumer
EOF
for node in $(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' -o jsonpath='{.items[*].metadata.name}'); do
  for d in $(seq "$DISKS"); do
    kubectl apply -f - <<EOF
apiVersion: v1
kind: PersistentVolume
metadata: { name: $node-$d }
spec:
  capacity: { storage: 2Gi }
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: disks
  local: { path: /disks/$d }
  nodeAffinity:
    required:
      nodeSelectorTerms:
        - matchExpressions: [{ key: kubernetes.io/hostname, operator: In, values: [$node] }]
EOF
  done
done

install_tekton
kubectl apply -n "$NS" -f "$PRODUCT_DIR/deploy/tekton"
check_control
start_registry

step "Two function builds"
build 1 no
build 2 no
kubectl get pv -o wide
echo "Builds on root-owned volumes went as expected."
