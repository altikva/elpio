#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The command line, from the built package installed alone: the
#              quickstart of the README on an empty cluster, then the upgrade
#              from 0.1.0 on another.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

OLD=0.1.0
[ "$VERSION" != "$OLD" ] || fail "the code under test still says $OLD: give the release branch"
IMAGE=ghcr.io/altikva/elpio
one_pod() { [ "$(kubectl get pods -n elpio-system -l app.kubernetes.io/name=elpio-operator -o name | wc -l | tr -d ' ')" = 1 ]; }
operator_runs() {
  kubectl rollout status deploy/elpio-operator -n elpio-system --timeout=3m
  until_ok 60 "one operator pod" one_pod
  local version
  version=$(kubectl exec -n elpio-system deploy/elpio-operator -- elpio version 2>/dev/null)
  [ "$version" = "$1" ] || fail "the operator in the cluster is $version, expected $1"
  echo "ok: the operator in the cluster is $1"
}

step "The package, away from the repository"
uv build -q --wheel --out-dir "$WORK/dist" "$PRODUCT_DIR"
wheel=$(echo "$WORK"/dist/elpio-"$VERSION"-*.whl)
unzip -q "$wheel" 'elpio/manifests/*' -d "$WORK/unpacked"
for part in crds operator; do
  diff -r "$PRODUCT_DIR/deploy/$part" "$WORK/unpacked/elpio/manifests/$part" || fail "the package does not hold deploy/$part"
done
export UV_TOOL_DIR="$WORK/tools" UV_TOOL_BIN_DIR="$WORK/bin"
export PATH="$WORK/bin:$PATH"
uv tool install -q "$wheel"
cd "$WORK"
home=$("$WORK/tools/elpio/bin/python" -c 'import elpio, os; print(os.path.dirname(elpio.__file__))')
case "$home" in "$WORK/tools/"*) ;; *) fail "elpio runs from $home, not from the installed package" ;; esac
[ "$(elpio version 2>/dev/null)" = "$VERSION" ] || fail "the installed package is not $VERSION"
note "elpio $VERSION installed from $(basename "$wheel"), manifests included"

step "The quickstart of the README, on an empty cluster"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
load_product_images
start_client
# The first service the README shows, as it is written there.
awk '/^```yaml$/ { on = 1; next } /^```$/ { if (on) exit } on' "$PRODUCT_DIR/README.md" >hello.yaml
cat hello.yaml
elpio install
operator_runs "$VERSION"
elpio deploy -f hello.yaml
ready() { [ "$(kubectl get esvc hello -n default -o jsonpath='{.status.ready}')" = true ]; }
until_ok 300 "the service is Ready" ready
elpio services | tee services.txt
grep -q hello services.txt || fail "elpio services does not list the service"
elpio status hello | tee status.txt
grep -qE "hello +true +knative" status.txt || fail "elpio status does not show the service ready"
ask http://hello.default.svc.cluster.local | grep -q Hello || fail "the service does not answer"
elpio logs hello | tee logs.txt
grep -qi "hello" logs.txt || fail "elpio logs shows nothing of the service"
elpio delete hello
left() { [ -z "$(kubectl get esvc,ksvc -n default -o name)" ]; }
until_ok 60 "the service is gone" left
note "the quickstart of the README works to the end"

step "The engine stays when the command runs again"
engine() { kubectl get deploy elpio-operator -n elpio-system -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="ELPIO_ENGINE")].value}'; }
installs() { # <what it says> <engine that it leaves> [options]
  local said=$1 left=$2
  shift 2
  elpio install "$@" | tee installed.txt
  grep -qF "$said" installed.txt || fail "elpio install $* does not say: $said"
  [ "$(engine)" = "$left" ] || fail "elpio install $* leaves the engine $(engine), expected $left"
}
installs "engine changed from knative to keda" keda --engine keda
# A setting made by hand has to stay as well.
kubectl set env deploy/elpio-operator -n elpio-system ELPIO_CLUSTER_ISSUER=company-ca
installs "engine keda, unchanged" keda
kubectl get deploy elpio-operator -n elpio-system -o jsonpath='{.spec.template.spec.containers[0].env}' | grep -q company-ca ||
  fail "elpio install removes a setting of the operator"
# One that a copy of the manifests has goes with the next file that lacks it, as upgrade.md says.
cp -R "$PRODUCT_DIR/deploy" own
sed -i.bak 's/^          env:$/&\n            - { name: ELPIO_TENANT_ALLOWED_NAMESPACES, value: of-the-copy }/' own/operator/deployment.yaml
rm own/operator/deployment.yaml.bak
settings() { kubectl get deploy elpio-operator -n elpio-system -o jsonpath='{.spec.template.spec.containers[0].env}'; }
elpio install --manifests own
[[ "$(settings)" == *of-the-copy* ]] || fail "elpio install --manifests does not take a setting of the copy"
elpio install
[[ "$(settings)" != *of-the-copy* ]] || fail "a setting of a copy stays: guides/upgrade.md is wrong"
[[ "$(settings)" == *company-ca* ]] || fail "a setting made by hand is gone"
note "a setting of a copy of the manifests goes with the next elpio install, one made by kubectl set env stays"
operator_runs "$VERSION"
note "elpio install keeps the engine and the settings of the operator"
kind delete cluster --name "$CLUSTER"

step "Another cluster, for the upgrade"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
start_client

step "Elpio $OLD, from its clone"
# "latest" was $OLD when it was published.
docker pull -q "$IMAGE:$OLD"
docker tag "$IMAGE:$OLD" "$IMAGE:latest"
# kind cannot load a pulled image that lists platforms Docker did not fetch.
docker image save --platform "linux/$(docker version -f '{{.Server.Arch}}')" "$IMAGE:latest" -o "$WORK/old.tar"
kind load image-archive "$WORK/old.tar" --name "$CLUSTER"
mkdir "$WORK/old"
git -C "$PRODUCT_DIR" archive "v$OLD" deploy | tar -x -C "$WORK/old"
if uvx "elpio@$OLD" install; then fail "the published $OLD installs without a clone: this check is out of date"; fi
note "the published $OLD cannot install without a clone"
uvx "elpio@$OLD" install --manifests "$WORK/old/deploy"
operator_runs "$OLD"
kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: hello }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, value: "$OLD" }]
EOF
until_ok 300 "the service answers on $OLD" answers hello / "Hello $OLD"
uid=$(field ksvc/hello '{.metadata.uid}')

step "Elpio $VERSION, from its package alone"
load_product_images
elpio install
operator_runs "$VERSION"
[ "$(field ksvc/hello '{.metadata.uid}')" = "$uid" ] || fail "the service was recreated"
answers hello / "Hello $OLD" || fail "the service does not answer after the upgrade"
until_ok 60 "the service is Ready" is esvc/hello '{.status.ready}' true
kubectl patch esvc hello -n "$NS" --type merge -p "{\"spec\":{\"env\":[{\"name\":\"TARGET\",\"value\":\"$VERSION\"}]}}"
until_ok 180 "a change to the service goes through" answers hello / "Hello $VERSION"
elpio status hello -n "$NS"
note "elpio install: $OLD to $VERSION, service kept"

step "The CRDs go before the service, with the operator in place"
crds_gone() {
  local names
  names=$(kubectl get crd -o name) && ! grep -q 'elpio\.io' <<<"$names"
}
service_gone() {
  local names
  names=$(kubectl get ksvc -n "$NS" -o name) && [ -z "$names" ]
}
kubectl delete -f "$PRODUCT_DIR/deploy/crds" --wait=false
until_ok 120 "the CRDs are gone" crds_gone
until_ok 120 "what the service made is gone" service_gone
note "the deletion of the CRDs ends with the operator in place"

step "The operator goes first, and comes back"
elpio install
operator_runs "$VERSION"
kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: hello }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
EOF
until_ok 300 "the service is Ready" is esvc/hello '{.status.ready}' true
kubectl delete deploy/elpio-operator -n elpio-system --cascade=foreground
kubectl delete -f "$PRODUCT_DIR/deploy/crds" --wait=false
sleep 15
# Without this, the end of the step would prove nothing.
if crds_gone; then fail "the CRDs went without the operator: this check is out of date"; fi
kubectl apply -f "$PRODUCT_DIR/deploy/operator"
until_ok 180 "the CRDs are gone" crds_gone
until_ok 120 "what the service made is gone" service_gone
note "an operator that is put back ends the deletion of the CRDs"
