#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The source volume of a function build on the default storage class
#              of the current cluster: who may write, and which nodes are used.
# shellcheck shell=bash
# Needs lib.sh and uv. The build is the PipelineRun the operator would create; its
# image goes to a registry inside the cluster and is not served.

writer() {
  # writer <pod> <security context>
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: v1
kind: Pod
metadata: { name: $1 }
spec:
  restartPolicy: Never
  securityContext: $2
  containers:
    - name: main
      image: busybox:1.37
      command: [sh, -c, "id; ls -ldn /v; ls -An /v; df -T /v; touch /v/written"]
      volumeMounts: [{ name: v, mountPath: /v }]
  volumes: [{ name: v, persistentVolumeClaim: { claimName: control } }]
EOF
}
ended() { case "$(field "pod/$1" '{.status.phase}')" in Succeeded | Failed) ;; *) return 1 ;; esac; }

check_control() {
  step "Who may write to a fresh volume"
  kubectl apply -n "$NS" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: control }
spec: { accessModes: [ReadWriteOnce], resources: { requests: { storage: 1Gi } } }
EOF
  writer without '{ runAsUser: 65532, runAsGroup: 65532, runAsNonRoot: true }'
  until_ok 300 "the writer without the group ended" ended without
  kubectl logs -n "$NS" without
  [ "$(field pod/without '{.status.phase}')" = "Failed" ] \
    || fail "the control wrote without the group: this volume proves nothing"
  kubectl delete pod without -n "$NS"
  writer with '{ runAsUser: 65532, runAsGroup: 65532, runAsNonRoot: true, fsGroup: 65532 }'
  until_ok 300 "the writer with the group ended" ended with
  kubectl logs -n "$NS" with
  [ "$(field pod/with '{.status.phase}')" = "Succeeded" ] || fail "the group does not make the volume writable"
  kubectl delete pod with -n "$NS"
  kubectl get pvc -n "$NS" -o wide
  kubectl get pv -o wide
  kubectl delete pvc control -n "$NS"
}

start_registry() {
  kubectl run registry -n "$NS" --image=registry:3 --port=5000
  kubectl wait pod/registry -n "$NS" --for=condition=Ready --timeout=3m
  # The address of the pod is private, which the build needs to accept plain HTTP.
  POD_REGISTRY="$(field pod/registry '{.status.podIP}'):5000"
}

render_run() {
  APP_IMAGE="$POD_REGISTRY/disk:$1" GENERATION=$1 NAMESPACE=$NS \
    uv run -q --project "$PRODUCT_DIR" --locked python - <<'EOF'
import json, os
from elpio.function import render_pipeline_run
from elpio.models.function import FunctionSpec
spec = FunctionSpec.from_cr({
    "runtime": "nodejs",
    "image": os.environ["APP_IMAGE"],
    "source": {"git": {
        "url": "https://github.com/paketo-buildpacks/samples",
        "revision": "fd643ee9d410f4aa702166b12272a067486e3e7e",
        "subPath": "nodejs/npm",
    }},
})
print(json.dumps(render_pipeline_run("disk", os.environ["NAMESPACE"], spec, generation=int(os.environ["GENERATION"]))))
EOF
}

# build <generation> <apart: yes to push the two steps onto different nodes>
build() {
  local run="disk-build-$1" apart=$2 fetch="" node="" cordoned="" result=""
  render_run "$1" >"$WORK/run.json"
  kubectl create -f "$WORK/run.json"
  for _ in $(seq 400); do
    fetch=$(field "pod/$run-fetch-git-pod" '{.spec.nodeName}')
    if [ "$apart" = "yes" ] && [ -z "$cordoned" ] && [ -n "$fetch" ]; then
      cordoned=$fetch
      kubectl cordon "$cordoned"
    fi
    result=$(field "pipelinerun/$run" '{.status.conditions[?(@.type=="Succeeded")].status}')
    case "$result" in True | False) break ;; esac
    sleep 3
  done
  [ -z "$cordoned" ] || kubectl uncordon "$cordoned"
  [ "$result" = "True" ] || fail "$run did not succeed: $(field "pipelinerun/$run" '{.status.conditions[0].message}')"
  [ "$(field "pod/$run-fetch-git-pod" '{.spec.securityContext.fsGroup}')" = "65532" ] || fail "$run: the clone pod has no group"
  node=$(field "pod/$run-build-pod" '{.spec.nodeName}')
  note "$run succeeded, digest $(field "pipelinerun/$run" '{.status.results[?(@.name=="IMAGE_DIGEST")].value}'), clone on $fetch, build on $node"
  if [ "$apart" = "yes" ]; then
    [ "$fetch" != "$node" ] || fail "$run: both steps ran on $fetch, the volume never moved"
  else
    [ "$fetch" = "$node" ] || fail "$run: the two steps ran on different nodes with Tekton's defaults"
  fi
}
