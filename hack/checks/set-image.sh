#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2027-01-01
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2027 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The commands that the notes give for KEDA without Helm, as they are
#              written there, on a cluster that has KEDA and no Knative: from the
#              published version, the image alone changes, the engine stays, a service
#              answers, and a tenant whose role went down loses the rights before.
#
#   PRODUCT_DIR=. hack/checks/set-image.sh
set -euo pipefail

# shellcheck source=hack/checks/previous.sh
. "$(dirname "$0")/previous.sh"
KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
KEDA_HTTP_VERSION="${KEDA_HTTP_VERSION:-0.16.0}"
PROXY=http://keda-add-ons-http-interceptor-proxy.keda:8080
NOTES="$WORK/notes"
awk -v v="## [$VERSION]" 'index($0, "## [") == 1 { on = index($0, v) == 1 } on' "$PRODUCT_DIR/CHANGELOG.md" >"$NOTES"

# The one command of the notes that starts with this, without the quotes of Markdown.
from_notes() {
  local found
  found=$(grep -o "$1[^\`]*" "$NOTES") || fail "the notes do not give: $1"
  [ "$(wc -l <<<"$found" | tr -d ' ')" = 1 ] || fail "the notes give more than one: $1"
  echo "$found"
}
SET_IMAGE=$(from_notes "kubectl set image")
SET_ENGINE=$(from_notes "kubectl set env")
INSTALL=$(from_notes "elpio install --manifests")

operator() { kubectl get deploy elpio-operator -n elpio-system -o jsonpath="{.spec.template.spec.containers[0]$1}"; }
engine() { operator '.env[?(@.name=="ELPIO_ENGINE")].value'; }
one_pod() { [ "$(kubectl get pods -n elpio-system -l app.kubernetes.io/name=elpio-operator -o name | wc -l | tr -d ' ')" = 1 ]; }
operator_is() { # <version> <engine> <when>
  kubectl rollout status deploy/elpio-operator -n elpio-system --timeout=3m
  until_ok 60 "$3: one operator pod" one_pod
  local runs
  runs=$(kubectl exec -n elpio-system deploy/elpio-operator -- elpio version 2>/dev/null)
  [ "$runs" = "$1" ] || fail "$3: the operator is $runs, expected $1"
  # In the pod, and not only in the Deployment.
  runs=$(kubectl exec -n elpio-system deploy/elpio-operator -- printenv ELPIO_ENGINE)
  [ "$runs" = "$2" ] && [ "$(engine)" = "$2" ] || fail "$3: the engine is $runs, expected $2"
  echo "ok: $3: the operator is $1, with $2"
}
serves() { [[ "$(ask -H "Host: web.$NS" "$PROXY" 2>/dev/null)" == *"Hello $1"* ]]; }
ready() { is elpioservice/web '{.status.ready} {.status.engine}' "true keda"; }
says() { # <text>: a change of the service that the operator has to apply.
  kubectl patch elpioservice web -n "$NS" --type merge -p "{\"spec\":{\"env\":[{\"name\":\"TARGET\",\"value\":\"$1\"}]}}"
  until_ok 180 "the service says $1" serves "$1"
}
bindings() { kubectl get rolebinding -n reduced -o name | sed -n 's|.*/elpio-tenant-||p' | sort | tr '\n' ' '; }
bound_to() { [ "$(bindings)" = "$1" ]; }
may() { # <verb> <user>: yes or no, and nothing when the server does not answer.
  local answer
  answer=$(kubectl auth can-i "$1" deployments -n reduced --as="$2" 2>/dev/null || true)
  echo "${answer%% *}"
}
tenant() { # <role> <users, separated by commas>
  kubectl apply -f - <<YAML
apiVersion: elpio.io/v1alpha1
kind: ElpioTenant
metadata: { name: reduced }
spec: { rbac: { role: $1, users: [$2] } }
YAML
}
# The manifests of a version, with the engine that the notes ask to write in them.
manifests() { # <tree> <folder>
  mkdir "$2"
  git -C "$product" archive "$1" deploy | tar -x -C "$2"
  sed -i.bak '/name: ELPIO_ENGINE/{n;s/"knative"/"keda"/;}' "$2/deploy/operator/deployment.yaml"
  rm "$2/deploy/operator/deployment.yaml.bak"
  [[ "$(grep -A1 'name: ELPIO_ENGINE' "$2/deploy/operator/deployment.yaml")" == *'"keda"'* ]] || fail "the engine is not in the manifests"
}

step "The command line of the code under test, from its package"
uv build -q --wheel --out-dir "$WORK/dist" "$PRODUCT_DIR"
export UV_TOOL_DIR="$WORK/tools" UV_TOOL_BIN_DIR="$WORK/bin"
export PATH="$WORK/bin:$PATH"
uv tool install -q "$(echo "$WORK"/dist/elpio-"$VERSION"-*.whl)"
[ "$(elpio version 2>/dev/null)" = "$VERSION" ] || fail "the installed package is not $VERSION"

step "A cluster with KEDA and its HTTP add-on, without Knative"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
kubectl apply --server-side -f \
  "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml" >/dev/null
kubectl wait --for=condition=Available deployment --all -n keda --timeout=5m
helm upgrade --install keda-add-ons-http keda-add-ons-http --repo https://kedacore.github.io/charts \
  --version "$KEDA_HTTP_VERSION" -n keda --wait --timeout 5m >/dev/null
load_product_images
start_client

step "Elpio $OLD as published, by its command and its manifests, with KEDA"
manifests "v$OLD" "$WORK/old"
uvx "elpio@$OLD" install --manifests "$WORK/old/deploy"
operator_is "$OLD" keda "on $OLD"
kubectl apply -n "$NS" -f - <<'YAML'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: web }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  port: 8080
  env: [{ name: TARGET, value: before }]
  scaling: { minScale: 1, maxScale: 3 }
YAML
until_ok 300 "the service is ready on KEDA" ready
until_ok 180 "the service answers" serves before

tenant edit stays,leaves
until_ok 60 "the tenant has its first role" bound_to "edit "
has() { [ "$(may create leaves)" = yes ]; }
until_ok 30 "the member has a right to lose" has
tenant view stays
until_ok 60 "the tenant has its second role, and the one before" bound_to "edit view "
for user in stays leaves; do
  [ "$(may create "$user")" = yes ] || fail "on $OLD, $user has no right that stayed: this trial would prove nothing"
done
note "on $OLD: bindings of reduced: $(bindings), create for stays: $(may create stays), for leaves: $(may create leaves)"
sheet=$(kubectl get elpiotenant reduced -o jsonpath='{.metadata.generation}')
pods=$(kubectl get pods -n "$NS" -l app=web -o jsonpath='{.items[*].metadata.uid}')
[ -n "$pods" ] || fail "the service has no pod to compare"

step "The command of the notes: $SET_IMAGE"
bash -euc "$SET_IMAGE"
operator_is "$VERSION" keda "after the command"
until_ok 120 "the tenant only has the binding of its role" bound_to "view "
for user in stays leaves; do
  gone() { [ "$(may create "$user")" = no ]; }
  until_ok 30 "$user cannot create a Deployment any more" gone
done
[ "$(may list stays)" = yes ] || fail "stays cannot read any more"
[ "$(kubectl get elpiotenant reduced -o jsonpath='{.metadata.generation}')" = "$sheet" ] || fail "the spec of the tenant changed"
is_ready() { [ "$(kubectl get elpiotenant reduced -o jsonpath='{.status.ready}')" = true ]; }
until_ok 60 "the tenant is ready" is_ready
serves before || fail "the service does not answer after the command"
[ "$(kubectl get pods -n "$NS" -l app=web -o jsonpath='{.items[*].metadata.uid}')" = "$pods" ] || fail "the command replaced the pods of the service"
says after
until_ok 60 "the service is ready on KEDA" ready
note "set image, $OLD to $VERSION: the operator stays on KEDA, the service answers and changes, the earlier role is gone"

step "What the notes say of elpio install as it is, and the way back: $SET_ENGINE"
elpio install
[ "$(engine)" = knative ] || fail "elpio install leaves the engine $(engine): the notes are wrong"
bash -euc "$SET_ENGINE"
operator_is "$VERSION" keda "after the way back"
says again
note "elpio install sets knative, and the command of the notes brings KEDA back"

step "The way from an earlier version: $INSTALL, with keda in the manifests"
manifests HEAD "$WORK/new"
(cd "$WORK/new" && bash -euc "$INSTALL")
operator_is "$VERSION" keda "after the manifests"
says last
note "elpio install --manifests, with keda in deployment.yaml: the operator stays on KEDA"
echo "The commands of the notes went as expected."
