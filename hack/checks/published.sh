#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The admission webhooks through an upgrade and a rollback, with Helm 4
#              and Helm 3: what they let in and refuse meanwhile, and the way
#              back from the versions that Helm 4 cannot roll back alone.
set -euo pipefail
# shellcheck source=hack/checks/previous.sh
. "$(dirname "$0")/previous.sh"

BEFORE=0.3.2 # one webhook; 0.3.3 to 0.3.5 have two in one object
TWO=0.3.5
HELM3=v3.19.0
hooks() { kubectl get mutatingwebhookconfigurations -o jsonpath='{range .items[*]}{.metadata.name}{":"}{range .webhooks[*]}{" "}{.name}{end}{"\n"}{end}' | grep elpio; }
service() { printf '{"apiVersion":"elpio.io/v1alpha1","kind":"ElpioService","metadata":{"name":"%s"},"spec":{"image":{"repository":"%s"}}}' "$1" "$2"; }
create() { service "$@" | kubectl create -n "$NS" --dry-run=server -f - 2>&1; }
admits() { create good ghcr.io/knative/helloworld-go >/dev/null; }
denies() { [[ "$(create bad docker.io/library/nginx || true)" == *"image registry not allowed"* ]]; }
guards() { admits && denies; }
chart() { # <version>: its chart, taken from its tag
  [ -d "$WORK/$1" ] || { mkdir "$WORK/$1"; git -C "$product" archive "v$1" deploy | tar -x -C "$WORK/$1"; }
  echo "$WORK/$1/deploy/helm/elpio"
}
start() { # <version>: a new installation of it
  if helm status elpio -n elpio-system >/dev/null 2>&1; then helm uninstall elpio -n elpio-system --wait >/dev/null; fi
  "${HELM:-helm}" install elpio "$(chart "$1")" -n elpio-system --create-namespace \
    --set webhook.allowedRegistries=ghcr.io/knative --wait --timeout 5m >/dev/null
  until_ok 60 "$1: the webhook guards the services" guards
}
upgrade() { "${HELM:-helm}" upgrade elpio "$1" -n elpio-system --reuse-values --wait --timeout 5m >/dev/null; }
back() { "${HELM:-helm}" rollback elpio 1 -n elpio-system --wait --timeout 5m >/dev/null; }

# watched <what> <command...>: ask for a good and a bad service without a pause while it runs.
watched() {
  local what=$1 good bad
  shift
  rm -f "$WORK/stop"
  while [ ! -f "$WORK/stop" ]; do
    if out=$(create good ghcr.io/knative/helloworld-go); then echo "$(date +%T.%N) admitted"; else echo "$(date +%T.%N) REFUSED $out"; fi
  done >"$WORK/good" &
  good=$!
  while [ ! -f "$WORK/stop" ]; do
    if out=$(create bad docker.io/library/nginx); then echo "$(date +%T.%N) LET IN"
    elif [[ "$out" == *"image registry not allowed"* ]]; then echo "$(date +%T.%N) denied"
    else echo "$(date +%T.%N) REFUSED $out"; fi
  done >"$WORK/bad" &
  bad=$!
  sleep 3
  "$@"
  sleep 10
  touch "$WORK/stop"
  wait "$good" "$bad"
  awk '/REFUSED/ && n++ < 5 { print substr($0, 1, 300) } /LET IN/' "$WORK/good" "$WORK/bad"
  note "$what: a good service: $(awk '/ admitted/ { ok++ } / REFUSED/ { no++; if (!first) first = $1; last = $1 }
    END { printf "%d admitted, %d refused", ok, no; if (no) printf " (%s to %s)", first, last }' "$WORK/good")$(
    awk '/ LET IN/ { in_++; next } { out++ } END { printf "; one that the policy denies: %d stopped, %d let in", out, in_ }' "$WORK/bad")"
  if grep -q 'LET IN' "$WORK/bad"; then fail "$what: a service went in without the policy"; fi
}

step "Cluster, cert-manager, images"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_cert_manager
load_product_images
new="$PRODUCT_DIR/deploy/helm/elpio"

step "$TWO to $VERSION and back, Helm 4"
helm version --short
start "$TWO"
hooks
watched "$TWO to $VERSION" upgrade "$new"
hooks
watched "$VERSION back to $TWO" back
until_ok 60 "back on $TWO, the webhook guards the services" guards

step "$BEFORE to $VERSION and back, Helm 4"
start "$BEFORE"
upgrade "$new"
until_ok 60 "$VERSION: the webhook guards the services" guards
back
hooks
until_ok 60 "back on $BEFORE, the webhook guards the services" guards
note "Helm 4 goes from $VERSION back to $BEFORE"

step "$BEFORE to $TWO, which Helm 4 cannot take back alone"
start "$BEFORE"
upgrade "$(chart "$TWO")"
if back 2>"$WORK/refused"; then fail "Helm takes $TWO back to $BEFORE: the changelog is out of date"; fi
grep -o 'webhooks\[1\].sideEffects: Required value' "$WORK/refused" | head -1
kubectl delete mutatingwebhookconfiguration elpio-service-defaults
back
hooks
until_ok 60 "back on $BEFORE, the webhook guards the services" guards
note "$TWO goes back to $BEFORE once its webhook configuration is deleted"

step "$BEFORE to $VERSION and back, Helm 3"
arch=$(docker version -f '{{.Server.Arch}}')
curl -fsSL "https://get.helm.sh/helm-$HELM3-linux-$arch.tar.gz" -o "$WORK/helm3.tar.gz"
echo "$(curl -fsSL "https://get.helm.sh/helm-$HELM3-linux-$arch.tar.gz.sha256")  $WORK/helm3.tar.gz" | sha256sum -c -
tar -xzf "$WORK/helm3.tar.gz" -C "$WORK"
HELM="$WORK/linux-$arch/helm"
"$HELM" version --short
start "$BEFORE"
upgrade "$new"
until_ok 60 "$VERSION: the webhook guards the services" guards
back
hooks
until_ok 60 "back on $BEFORE, the webhook guards the services" guards
note "Helm 3 goes from $VERSION back to $BEFORE"
