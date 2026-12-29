#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A custom domain served over HTTPS with a real cert-manager, and a
#              secret read from a real vault by External Secrets Operator. It starts from
#              the last published version, then changes the issuer of the certificates,
#              one that does not exist included.
set -euo pipefail
# shellcheck source=hack/checks/previous.sh
. "$(dirname "$0")/previous.sh"

ESO_VERSION="${ESO_VERSION:-2.14.0}"
HOST=hello.example.test

vault() { kubectl exec -n vault deploy/vault -- env VAULT_ADDR=http://127.0.0.1:8200 VAULT_TOKEN=root vault "$@"; }
https() { ask "$@" --connect-to "$HOST:443:kourier.kourier-system.svc.cluster.local:443" "https://$HOST/"; }
says() { https --cacert /tmp/ca.crt | grep -q "Hello $1!"; }
secret_is() { [ "$(field secret/greeting '{.data.word}' | base64 -d)" = "$1" ]; }
no_pod() { local pods; pods=$(kubectl get pods -n "$NS" -l serving.knative.dev/service=hello -o name) && [ -z "$pods" ]; }
copies() { kubectl get deploy -n "$NS" -l serving.knative.dev/service=hello -o jsonpath='{.items[*].spec.replicas}'; }
asleep() { [ "$(copies)" = 0 ]; }
gone() { [ -z "$(kubectl get "$1" -n "$NS" --ignore-not-found -o name)" ]; }

# until_https <what> <value> [curl options]: wait for the value behind the certificate of
# $HOST. It tells how long that took since $start, and what a visitor got before.
until_https() {
  local what=$1 value=$2 answer seen=""
  shift 2
  until answer=$(https "$@" --cacert /tmp/ca.crt -w ' HTTP %{http_code}' 2>&1) && [[ $answer == *"Hello $value!"* ]]; do
    answer=$(grep -vE "^(command terminated|::error::)" <<<"$answer" | tr '\n' ' ' | cut -c1-200) || true
    [[ $seen == *"[$answer]"* ]] || { seen+=" [$answer]"; echo "after $((SECONDS - start))s: $answer"; }
    [ $((SECONDS - start)) -lt 120 ] || fail "$what: not within 120s, answers:$seen"
    sleep 1
  done
  note "$what: $((SECONDS - start))s; answers before:${seen:- none}"
}
# Called by the report of a failure, last: these requests may wake the service. Each one
# leaves out a part of the path, so that the part that does not answer has a name.
diagnose_more() {
  echo "::group::requests, one part of the path less each time"
  echo "--- the domain, over HTTPS"
  https -m 20 --cacert /tmp/ca.crt -v 2>&1 | tail -40
  echo "--- the name of the service, through the internal gateway"
  ask -m 20 -v "http://hello.$NS.svc.cluster.local/" 2>&1 | tail -20
  echo "--- the revision, without the gateway"
  ask -m 20 -v "http://$(field ksvc/hello '{.status.latestReadyRevisionName}').$NS.svc.cluster.local/" 2>&1 | tail -20
  kubectl get pods -n "$NS" -o wide
  echo "::endgroup::"
}

step "Cluster, Knative, cert-manager $CERT_MANAGER_VERSION, External Secrets Operator $ESO_VERSION"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
install_serving
install_cert_manager
helm upgrade --install external-secrets external-secrets --repo https://charts.external-secrets.io \
  --version "$ESO_VERSION" -n external-secrets --create-namespace --wait --timeout 5m >/dev/null
kubectl get crd externalsecrets.external-secrets.io \
  -o jsonpath='{range .spec.versions[*]}ExternalSecret {.name} served={.served}{"\n"}{end}'

step "Elpio $OLD as published, with the defaults of its chart, admission webhook included"
load_product_images
install_old
start_client

step "A local certificate authority, and a development vault"
kubectl apply -f - <<'EOF'
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: bootstrap }
spec: { selfSigned: {} }
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: { name: local-ca, namespace: cert-manager }
spec:
  isCA: true
  commonName: local-ca
  secretName: local-ca
  issuerRef: { name: bootstrap, kind: ClusterIssuer }
---
# The name Elpio asks for.
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: letsencrypt }
spec: { ca: { secretName: local-ca } }
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: { name: company-ca, namespace: cert-manager }
spec:
  isCA: true
  commonName: company-ca
  secretName: company-ca
  issuerRef: { name: bootstrap, kind: ClusterIssuer }
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: company-ca }
spec: { ca: { secretName: company-ca } }
---
apiVersion: v1
kind: Namespace
metadata: { name: vault }
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: vault, namespace: vault }
spec:
  selector: { matchLabels: { app: vault } }
  template:
    metadata: { labels: { app: vault } }
    spec:
      containers:
        - name: vault
          image: hashicorp/vault:1.17
          args: [server, -dev, -dev-root-token-id=root, "-dev-listen-address=0.0.0.0:8200"]
          readinessProbe: { httpGet: { path: /v1/sys/health, port: 8200 } }
---
apiVersion: v1
kind: Service
metadata: { name: vault, namespace: vault }
spec: { selector: { app: vault }, ports: [{ port: 8200 }] }
EOF
kubectl wait clusterissuer/letsencrypt clusterissuer/company-ca --for=condition=Ready --timeout=2m
kubectl wait deploy/vault -n vault --for=condition=Available --timeout=3m
vault kv put secret/hello word=first
kubectl create secret generic vault-token -n "$NS" --from-literal=token=root
kubectl apply -n "$NS" -f - <<'EOF'
apiVersion: external-secrets.io/v1
kind: SecretStore
metadata: { name: vault }
spec:
  provider:
    vault:
      server: http://vault.vault.svc.cluster.local:8200
      path: secret
      version: v2
      auth: { tokenSecretRef: { name: vault-token, key: token } }
EOF
kubectl wait secretstore/vault -n "$NS" --for=condition=Ready --timeout=2m

step "A service with a domain, a certificate and a secret"
kubectl apply -n "$NS" -f - <<EOF
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata: { name: hello }
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  env: [{ name: TARGET, valueFrom: { secretKeyRef: { name: greeting, key: word } } }]
  externalSecrets:
    - name: greeting
      storeRef: vault
      refreshInterval: 10s
      data: [{ secretKey: word, remoteKey: hello, remoteProperty: word }]
  ingress: { host: $HOST, tls: true }
EOF
until_ok 90 "the secret comes from the vault" secret_is first
until_ok 90 "the certificate is asked for" kubectl get "certificate/$HOST" -n "$NS"
kubectl wait "certificate/$HOST" -n "$NS" --for=condition=Ready --timeout=2m
until_ok 300 "the service is Ready" is esvc/hello '{.status.ready}' true

step "Knative and the right to claim the domain"
sleep 20
claimed='{.status.conditions[?(@.type=="DomainClaimed")]'
note "domain claim before any setting: $(field "domainmapping/$HOST" "$claimed.status} $claimed.reason}")"
domain='{.status.conditions[?(@.type=="DomainReady")]'
until_ok 60 "the service is Ready and says why its domain is not" is esvc/hello "$domain.reason}" DomainAlreadyClaimed
is esvc/hello '{.status.ready}' true || fail "the domain changes the readiness of the service"
# The hardest case for a new domain: its route is made just after the service went to zero,
# and the first request has to wake it.
until_ok 240 "the service sleeps before its domain is allowed" asleep
kubectl patch configmap/config-network -n knative-serving --type merge \
  -p '{"data":{"autocreate-cluster-domain-claims":"true"}}'
kubectl wait "domainmapping/$HOST" -n "$NS" --for=condition=Ready --timeout=5m
until_ok 60 "the service says that its domain is served" is esvc/hello "$domain.status}" True

step "HTTPS, checked against the authority"
field secret/local-ca '{.data.tls\.crt}' cert-manager | base64 -d \
  | kubectl exec -i -n "$NS" client -- sh -c 'cat >/tmp/ca.crt'
asleep || fail "the service does not sleep before the first request: $(copies) copies asked for"
note "before the first request: $(copies) copies asked for, $(kubectl get pods -n "$NS" -l serving.knative.dev/service=hello -o name | wc -l | tr -d ' ') pods, those that stop included"
start=$SECONDS
until_https "HTTPS answers with the value of the vault" first
if https >/dev/null 2>&1; then fail "the certificate is accepted without the authority: the check proves nothing"; fi
https --cacert /tmp/ca.crt -v 2>&1 | grep -iE "subject:|issuer:|SSL connection|Hello" || true

step "The upgrade from $OLD keeps the certificate"
# The serial changes when it is issued again.
serial() { field secret/hello-tls '{.data.tls\.crt}' | base64 -d | openssl x509 -noout -serial; }
issuer() { field "certificate/$HOST" '{.spec.issuerRef.name}'; }
before=$(serial)
[ -n "$before" ] || fail "no certificate to compare"
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values --wait --timeout 5m
sleep 60
[ "$(serial)" = "$before" ] || fail "the upgrade issued the certificate again"
[ "$(issuer)" = letsencrypt ] || fail "the upgrade changed the issuer to $(issuer)"
says first || fail "HTTPS does not answer after the upgrade"
note "the upgrade from $OLD keeps the certificate and its issuer"

step "Another issuer, for the service that runs"
# At each second: the previous certificate or the new one, never a failure.
field secret/company-ca '{.data.tls\.crt}' cert-manager | base64 -d \
  | kubectl exec -i -n "$NS" client -- sh -c 'cat >/tmp/company.crt; cat /tmp/ca.crt /tmp/company.crt >/tmp/both.crt'
all_along() { # <file>
  # shellcheck disable=SC2016
  kubectl exec -n "$NS" client -- sh -c 'rm -f /tmp/stop; while [ ! -e /tmp/stop ]; do
    curl -s -o /dev/null -m 10 -w "%{http_code}\n" --cacert /tmp/both.crt "$@" || true; sleep 0.5; done' loop \
    --connect-to "$HOST:443:kourier.kourier-system.svc.cluster.local:443" "https://$HOST/" >"$1"
}
none_failed() { # <file>: ends all_along, whose process is $requests
  sleep 10
  kubectl exec -n "$NS" client -- touch /tmp/stop
  wait "$requests"
  sort "$1" | uniq -c
  [ "$(sort -u "$1")" = 200 ] || fail "requests failed during the change of issuer"
}
all_along "$WORK/codes" &
requests=$!
helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values \
  --set certificates.clusterIssuer=company-ca --wait --timeout 5m
by_company() { https --cacert /tmp/company.crt | grep "Hello first!"; }
until_ok 120 "HTTPS answers with a certificate of the other issuer" by_company
none_failed "$WORK/codes"
if says first; then fail "the previous issuer still signs the certificate"; fi
note "$(wc -l <"$WORK/codes") HTTPS requests during the change of issuer, none failed"
kubectl exec -n "$NS" client -- cp /tmp/company.crt /tmp/ca.crt

step "An issuer that does not exist, then one that is not ready, then a good one"
to_issuer() { # <name>
  helm upgrade elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --reuse-values \
    --set "certificates.clusterIssuer=$1" --wait --timeout 5m
}
domain_tells() { [[ "$(field esvc/hello "$domain.reason} $domain.message}")" == "$1 "*"$2"* ]]; }
before=$(serial)
all_along "$WORK/missing" &
requests=$!
to_issuer late-ca
until_ok 120 "the state says that the issuer does not exist" \
  domain_tells IssuerNotFound "the ClusterIssuer late-ca does not exist"
is esvc/hello '{.status.ready}' true || fail "the issuer changes the readiness of the service"
[ "$(serial)" = "$before" ] || fail "the certificate changed without an issuer"
late_ca() { kubectl apply -f - <<<"{\"apiVersion\":\"cert-manager.io/v1\",\"kind\":\"ClusterIssuer\",\"metadata\":{\"name\":\"late-ca\"},\"spec\":{\"ca\":{\"secretName\":\"$1\"}}}"; }
late_ca no-such-secret
until_ok 120 "the state says that the issuer is not ready" \
  domain_tells IssuerNotReady "the ClusterIssuer late-ca is not ready: "
said=$(field esvc/hello "$domain.message}")
echo "$said"
[[ $said != *no-such-secret* ]] || fail "the service shows the message of the issuer, which names a secret of the platform"
# Nothing is told to Elpio: the state comes back by itself.
late_ca company-ca
until_ok 180 "the state says that the domain is served" is esvc/hello "$domain.status}" True
[ "$(serial)" != "$before" ] || fail "the certificate was not issued again"
none_failed "$WORK/missing"
note "$(wc -l <"$WORK/missing") HTTPS requests without an issuer, then with a new one, none failed"

step "The value changes in the vault"
vault kv put secret/hello word=second
until_ok 90 "the secret follows" secret_is second
until_ok 240 "the old pod is gone" no_pod
until_ok 120 "the next pod reads the new value" says second

step "The service changes its domain, then takes the first one back"
moves_to() { # <new host> <old host>
  local HOST=$1 start=$SECONDS
  kubectl patch esvc hello -n "$NS" --type merge -p "{\"spec\":{\"ingress\":{\"host\":\"$1\"}}}"
  # Not "kubectl wait --for=create": with two objects that are both missing, it fails at once.
  until_ok 60 "the mapping of $1 is asked for" kubectl get "domainmapping/$1" -n "$NS"
  until_ok 60 "the certificate of $1 is asked for" kubectl get "certificate/$1" -n "$NS"
  until_https "HTTPS answers at $1 with its own certificate" second -m 5
  until_ok 60 "the mapping of $2 is removed" gone "domainmapping/$2"
  until_ok 60 "the certificate of $2 is removed" gone "certificate/$2"
  until_ok 60 "the service says that $1 is served" is esvc/hello "$domain.status}" True
}
# A route that was just made, and no pod left at all: the first request has to wake the
# service through this route. Only a pod can give the answer.
until_ok 240 "no pod is left before the domain changes" no_pod
moves_to "other.$HOST" "$HOST"
note "a route just made wakes a service that has no pod left"
moves_to "$HOST" "other.$HOST"
note "a domain that the service leaves is removed, with its certificate"

step "Deleting the service"
kubectl delete esvc hello -n "$NS"
until_ok 120 "the certificate goes with it" gone "certificate/$HOST"
until_ok 120 "the external secret goes with it" gone externalsecret/greeting
until_ok 120 "the secret goes with it" gone secret/greeting
echo "HTTPS and external secrets went as expected."
