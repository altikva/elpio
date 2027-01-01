# From an empty cluster to the first answer

> **Written for Elpio 0.3.7, which is not published yet.** With 0.3.6, clone the tag `v0.3.6`. There, `elpio install`
> has no option for the engine: with KEDA, run it alone, then
> `kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda`.

This page goes from a cluster without anything to a service that answers, first in HTTP, then in HTTPS
on a domain. The README has the [versions that are tested](../README.md#versions), and the
[end of this page](#what-was-tried) says what was run, and with which version.

You need `kubectl`, pointed at a cluster where you are an administrator, and `helm`. To try on your
machine:

```bash
kind create cluster --name elpio
```

## 1. Choose the engine

Elpio does not serve the requests itself: an engine does. Install one of the two.

| | Knative | KEDA |
|---|---|---|
| A service without requests goes to zero after | about 90 seconds | about 200 seconds |
| First answer of a service at zero (small image, already on the node) | about 0.5 second | about 1.3 seconds |
| Traffic split between versions, `elpio rollback` | yes | no |
| Certificate of a domain | made by Elpio, with cert-manager | [by an ingress of your own](#https-with-keda) |

### Knative

```bash
kubectl apply -f https://github.com/knative/serving/releases/download/knative-v1.24.2/serving-crds.yaml
kubectl wait --for=condition=Established crd --all --timeout=60s
kubectl apply -f https://github.com/knative/serving/releases/download/knative-v1.24.2/serving-core.yaml
kubectl apply -f https://github.com/knative-extensions/net-kourier/releases/download/knative-v1.24.2/kourier.yaml
kubectl patch configmap/config-network --namespace knative-serving --type merge \
  --patch '{"data":{"ingress-class":"kourier.ingress.networking.knative.dev"}}'
kubectl patch configmap/config-domain --namespace knative-serving --type merge \
  --patch '{"data":{"example.test":""}}'
kubectl wait --for=condition=Available deployment --all -n knative-serving --timeout=240s
kubectl wait --for=condition=Available deployment --all -n kourier-system --timeout=60s
```

Put a domain of yours in the place of `example.test`: a service answers at
`<service>.<namespace>.example.test`.

### KEDA

The engine needs KEDA and its HTTP add-on, both in the namespace `keda`:

```bash
helm repo add kedacore https://kedacore.github.io/charts
helm repo update
helm install keda kedacore/keda --namespace keda --create-namespace --version 2.21.0
kubectl wait --for=condition=Available deployment --all -n keda --timeout=200s
helm install http-add-on kedacore/keda-add-ons-http --namespace keda --version 0.16.0
kubectl wait --for=condition=Available deployment --all -n keda --timeout=200s
```

## 2. Install Elpio

With the command line, which the [Quickstart](../README.md#quickstart) of the README installs:

```bash
elpio install                      # with KEDA: elpio install --engine keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
```

Or with Helm, from a clone at the tag of the version. The chart also installs the admission webhook,
which needs [cert-manager](#cert-manager) first:

```bash
git clone --depth 1 --branch v0.3.7 https://github.com/altikva/elpio
cd elpio
helm install elpio deploy/helm/elpio -n elpio-system --create-namespace   # with KEDA: --set engine=keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
```

Use one of the two, not both. Either way the operator is the Deployment `elpio-operator`, in the
namespace `elpio-system`.

## 3. Deploy a service

```bash
cat > hello.yaml <<'EOF'
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
EOF
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=240s
elpio status hello
```

To deploy a new version, change the file and run `elpio deploy -f hello.yaml` again.

## 4. Send the first request

The requests go to the entrance of the engine, which finds the service by the `Host` header. On a cluster
without a load balancer, such as kind, open a way to it with `port-forward`.

Knative:

```bash
kubectl -n kourier-system port-forward svc/kourier 18080:80 &
curl -i -H "Host: hello.default.example.test" http://127.0.0.1:18080
```

KEDA:

```bash
kubectl -n keda port-forward svc/keda-add-ons-http-interceptor-proxy 18080:8080 &
curl -i -H "Host: hello.default" http://127.0.0.1:18080/
```

Both answer `HTTP/1.1 200 OK` and `Hello World!`. Leave the service alone, and its pods go away
(`kubectl get pods -n default`). Send the request again: it wakes the service up.

## 5. HTTPS on a domain

### cert-manager

```bash
helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version v1.22.0 \
  --namespace cert-manager --create-namespace --set crds.enabled=true
kubectl -n cert-manager rollout status deployment/cert-manager-webhook --timeout=120s
```

It needs a `ClusterIssuer`, the authority that signs. For a public domain, use one that visitors already
trust, such as [Let's Encrypt](https://cert-manager.io/docs/configuration/acme/). With Knative and Kourier,
give the issuer a [DNS-01](https://cert-manager.io/docs/configuration/acme/dns01/) solver: Elpio makes the
`Certificate` itself, and Knative only routes the HTTP-01 challenges of its own certificates. To try, make an
authority of your own, which only your `curl` will know:

```bash
cat > company-ca.yaml <<'EOF'
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: selfsigned-bootstrap
spec:
  selfSigned: {}
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: company-ca
  namespace: cert-manager
spec:
  isCA: true
  commonName: company-ca
  secretName: company-ca
  privateKey:
    algorithm: ECDSA
    size: 256
  issuerRef:
    name: selfsigned-bootstrap
    kind: ClusterIssuer
    group: cert-manager.io
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: company-ca
spec:
  ca:
    secretName: company-ca
EOF
kubectl apply -f company-ca.yaml
kubectl wait --for=condition=Ready clusterissuer/company-ca --timeout=120s
kubectl get secret company-ca -n cert-manager -o jsonpath='{.data.tls\.crt}' | base64 -d > ca.crt
```

### HTTPS with Knative

Name the issuer, and let Knative take the domains that the services ask for:

```bash
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_CLUSTER_ISSUER=company-ca
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
kubectl patch configmap/config-network -n knative-serving --type merge \
  --patch '{"data":{"autocreate-cluster-domain-claims":"true"}}'
```

With Helm, [name the issuer in the chart](../README.md#choosing-the-certificate-issuer) instead of
`kubectl set env`.

**With `autocreate-cluster-domain-claims`, whoever can create a service can take any domain that is still
free.** On a cluster that several teams share, leave it at `false`, and create a
[`ClusterDomainClaim`](https://knative.dev/docs/serving/services/custom-domains/) for each domain.

Add the domain to `hello.yaml`, under `spec`:

```yaml
  ingress: { host: hello.example.test, tls: true }
```

```bash
elpio deploy -f hello.yaml
kubectl wait --for=condition=DomainReady elpioservice/hello -n default --timeout=180s
kubectl -n kourier-system port-forward svc/kourier 18443:443 &
curl -i --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/
```

For a real domain, point its DNS record to the external address of the Service `kourier`, in the
namespace `kourier-system`.

### HTTPS with KEDA

Elpio makes no certificate with this engine. An ingress controller does it, in front of the interceptor of
the HTTP add-on. Set the domain without `tls` in `hello.yaml`, under `spec`, then run
`elpio deploy -f hello.yaml`:

```yaml
  ingress: { host: hello.example.test }
```

**From then on, the service answers to this name only**: `Host: hello.default` gives a 404.

With Traefik, for instance:

```bash
helm repo add traefik https://traefik.github.io/charts
helm repo update
helm install traefik traefik/traefik --namespace traefik --create-namespace
kubectl -n traefik rollout status deployment/traefik --timeout=180s
cat > hello-ingress.yaml <<'EOF'
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: hello
  namespace: keda
  annotations:
    cert-manager.io/cluster-issuer: company-ca
spec:
  ingressClassName: traefik
  tls:
    - hosts: [hello.example.test]
      secretName: hello-example-test-tls
  rules:
    - host: hello.example.test
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: keda-add-ons-http-interceptor-proxy
                port:
                  number: 8080
EOF
kubectl apply -f hello-ingress.yaml
kubectl wait --for=condition=Ready certificate/hello-example-test-tls -n keda --timeout=120s
kubectl -n traefik port-forward svc/traefik 18443:443 &
curl -i --cacert ca.crt --connect-to "hello.example.test:443:127.0.0.1:18443" https://hello.example.test/
```

The Ingress is in the namespace `keda`, next to the interceptor, and not in the one of the service. For a
real domain, point its DNS record to the external address of the Service `traefik`.

## Next

- Remove the service: `elpio delete hello`. With Knative, the Secret of its certificate stays:
  `kubectl delete secret hello-tls -n default`. With KEDA, remove your Ingress and its Secret:
  `kubectl delete -f hello-ingress.yaml`, then `kubectl delete secret hello-example-test-tls -n keda`.
- [Upgrade Elpio, and go back](upgrade.md).
- [Uninstall Elpio](uninstall.md).

## What was tried

The steps of this page were run on new kind clusters before the release of 0.3.7, with **Elpio 0.3.5** and the
versions that the page names for the rest. Two commands could not be run as they are written:

- `git clone --branch v0.3.7`: the tag did not exist yet. It was run with `v0.3.5`.
- `elpio install --engine keda`: the option is new in 0.3.7. On these clusters, the engine was set with
  `kubectl set env`. The option itself was run from the code of 0.3.7, on an operator already in place.
