<p align="center">
  <img src="https://raw.githubusercontent.com/altikva/elpio/main/assets/img/elpio-cli.svg" alt="The elpio CLI landing screen: banner, command list, and examples" width="760">
</p>

**Turn any Kubernetes cluster into a private serverless platform.**

---

**Elpio** is an installable, self-hosted **Cloud Run / Cloud Functions / Cloud Tasks** for
your own Kubernetes — scale-to-zero, request-driven autoscaling, simplified cluster + node
autoscaling, and a clean multi-tenant model. GKE-first, **portable by design** (EKS / AKS / k3s).

Elpio is an [Altikva](https://altikva.com) open-source product, released under the Apache
License 2.0. The name is a coined mark rooted in Greek *elpis* ("hope") — part of the Altikva
family lineage *ha-tikva* (Hebrew) → *Spero* (Latin) → *Elpio*.

> **Status: alpha (v0.3.6).** All four reconcilers ship: `ElpioService` (Knative/KEDA serving),
> `ElpioFunction` (Tekton + Buildpacks), `ElpioTask` (KEDA + broker), and `ElpioTenant` (namespace,
> RBAC, quotas, network isolation). Alongside them: OIDC auth, an admission webhook, a multi-cluster
> management API, a Helm chart, and CI. The operator emits Prometheus metrics and Kubernetes Events,
> and every CR carries `status.conditions`, so the sibling agent
> [Spero](https://github.com/altikva/spero) can supervise and heal them. Released images are signed
> (keyless cosign) and ship an SBOM. The kind-based e2e harness runs per engine in CI behind
> `ELPIO_E2E=1`.
>
> **Known issue in 0.1.0:** `ElpioFunction` builds fail with the default builder. Use
> 0.2.0 or later for functions.

## Why

Elpio does **not** reimplement a serverless runtime. It's the opinionated, enterprise control
plane that assembles proven CNCF primitives — **Knative**, **KEDA**, **Tekton**, **cert-manager**,
**Karpenter** — behind a declarative CRD/operator model. Its value is the enterprise wrapper the
public clouds don't give you: on-prem security integration, hard multi-tenancy, golden-path
config, fleet management, and a one-command installer.

## How it works

You declare an `ElpioService`; the **operator** reconciles it onto a serving engine. No SSH, no
imperative `kubectl apply` scripts — just Kubernetes-native reconciliation.

```yaml
apiVersion: elpio.io/v1alpha1
kind: ElpioService
metadata:
  name: hello
spec:
  image: { repository: ghcr.io/knative/helloworld-go, tag: latest }
  scaling: { minScale: 0, maxScale: 10, target: 100, metric: concurrency }
```

The operator renders the engine objects, owns them (so they garbage-collect with the CR), and
writes back `.status`:

<p align="center">
  <img src="https://raw.githubusercontent.com/altikva/elpio/main/assets/img/elpio-operator.svg" alt="elpio operator reconcile log: rendering Knative Services and reporting success" width="720">
</p>

| CRD | Equivalent | Engine |
|-----|-----------|--------|
| `ElpioService` | Cloud Run | Knative Serving (default) or KEDA |
| `ElpioFunction` | Cloud Functions | Tekton + Buildpacks → `ElpioService` |
| `ElpioTask` | Cloud Tasks | KEDA + broker + dispatcher |

The serving engine is a **strategy** (`ELPIO_ENGINE=knative|keda`) behind one stable CRD —
Knative for the highest Cloud Run parity, KEDA for a lighter footprint.

Each `ElpioService` also supports:

- **Env from secrets** — `env[].valueFrom` (Secret / ConfigMap keys), bulk `envFrom`, and
  `externalSecrets` synced from an external store via the External Secrets Operator (0.16 or
  later), so nothing sensitive lives inline in the spec. A running pod keeps the value it started
  with: a changed secret is read by the next pod.
- **Custom domains + automatic TLS (Knative engine)**: set `ingress.host` (and `ingress.tls: true`) to get a
  Knative `DomainMapping` plus a cert-manager `Certificate` for the host. The cluster needs a
  `ClusterIssuer` named `letsencrypt`, or [the one that you name](#choosing-the-certificate-issuer),
  and Knative must be allowed to claim the domain: set
  `autocreate-cluster-domain-claims: "true"` in the `config-network` ConfigMap, or create a
  `ClusterDomainClaim` for each host. The `DomainReady` condition of the service tells whether
  the domain is served and, when it is not, why; `Ready` is about the service itself.
- **Custom domains (KEDA engine)**: the interceptor answers for `ingress.host` in HTTP only. Elpio
  makes no certificate with this engine: with `ingress.tls: true`, `DomainReady` is `False` with the
  reason `TlsNotSupported`, and the service goes on in HTTP. For HTTPS, leave `ingress.tls` out and put
  in front of the interceptor an ingress that has the certificate and keeps the `Host` header.
- **Traffic splitting** — pin `traffic` percentages across named revisions (Knative engine).

```yaml
spec:
  image: { repository: ghcr.io/acme/api, tag: 1.4.0 }
  env:
    - name: DB_PASSWORD
      valueFrom: { secretKeyRef: { name: db-creds, key: password } }
  ingress: { host: api.example.com, tls: true }
  traffic:
    - { revisionName: api-00002, percent: 80 }
    - { latestRevision: true, percent: 20 }
```

### Choosing the certificate issuer

The certificates of the custom domains are signed by the cert-manager `ClusterIssuer` named
`letsencrypt`. To use another one, for all the services:

```bash
helm upgrade elpio deploy/helm/elpio -n elpio-system --reuse-values --set certificates.clusterIssuer=company-ca
```

Without Helm, set `ELPIO_CLUSTER_ISSUER` in the environment of the operator.

Create the `ClusterIssuer` first, and check that it is `Ready`. **A change issues the certificate of
every domain again.** Each domain answers with its previous certificate until the new one is there. A
public authority limits how many certificates it issues: with many domains, read its limits first.

**With an issuer that does not exist or is not ready, nothing breaks at once**: the domain keeps its
previous certificate, and fails when that one expires. After a change, check that `DomainReady` is
`True` on each service. When it is not, its reason and its message say why:

| Reason | What to do |
|--------|------------|
| `IssuerNotFound` | create the `ClusterIssuer`, or name another one |
| `IssuerNotReady` | `kubectl describe clusterissuer <name>`: its own message is not shown on the service, since it can name objects of the platform |
| another one | read the message, then `kubectl describe certificaterequests -n <namespace>` |

The domain comes back by itself once the issuer is ready. `DomainReady` stays `True` while the current
certificate is the right one: an issuer that is deleted later shows only when a certificate has to be
issued again.

### Changing the domain of a service

A change of `ingress.host` cuts the previous domain at once: its `DomainMapping` and its
`Certificate` are removed. The new domain is served when `DomainReady` is `True`. With TLS, this
takes the time that the authority needs to issue the certificate. Until then the new domain can
answer with the certificate of the previous one, which a browser refuses.

To change without an interruption, point the DNS of the new host to the cluster, create a second
`ElpioService` with the same spec and the new host, wait until its `DomainReady` is `True`, move
your clients to the new domain, then delete the first service.

The certificate and its private key are in the Secret `<service>-tls`, in the namespace of the
service. Its name comes from the service, so two services do not share it, and the next certificate
of the service replaces its content: do not use this name for something else. cert-manager keeps the
Secret by default when the domain, `ingress.tls` or the service is removed. Once nothing uses it:

```bash
kubectl delete secret <service>-tls -n <namespace>
```

### Changing the metric of a service (KEDA engine)

**Between a request metric (`concurrency`, `rps`) and `cpu`, clients have to change address.** With a
request metric they go through the interceptor of the HTTP add-on, which wakes a service at zero.
With `cpu` the interceptor no longer knows the service and answers with an error: clients call the
service itself, which keeps one pod at least.

| `scaling.metric` | Address for clients in the cluster |
|------------------|------------------------------------|
| `concurrency`, `rps` | the interceptor, `keda-add-ons-http-interceptor-proxy.keda:8080`, with the header `Host: <ingress.host>`, or `Host: <service>.<namespace>` without one |
| `cpu` | `<service>.<namespace>:<port>` |

While clients call the address that the current metric does not count, the service sees no load and
goes down to `scaling.minScale`. So hold the pods with it during the whole change, in both directions.

To go to `cpu` without an interruption:

1. Set `scaling.minScale` to the number of pods that the load needs, with `scaling.maxScale` at
   least as high, and set `resources.requests.cpu`: KEDA refuses a `cpu` metric without it. Wait
   until these pods are ready.
2. Move the clients to the address of the service.
3. Set `scaling.metric` to `cpu`.
4. Once `SpecApplied` is `True` and the service is `Ready`, lower `scaling.minScale` again.

To go back:

1. Set `scaling.minScale` and `scaling.maxScale` in the same way, and wait until these pods are ready.
2. Set the request metric.
3. Once `SpecApplied` is `True` and the service is `Ready`, move the clients to the interceptor.
4. Lower `scaling.minScale` again, to 0 if the service can rest.

The service keeps the same `ScaledObject` during the change: only what it measures is replaced.

### Copies on different nodes

To keep a service answering when a node is lost, set `scaling.minScale` to 2 or more. Elpio adds no
placement rule of its own, since a preference for different nodes is already there:

- **Knative engine:** from Knative 1.15.0, each revision prefers nodes that do not run it yet. This is
  the default of `default-affinity-type` in the ConfigMap `config-deployment` of `knative-serving`. An
  administrator can turn it off, and an older Knative does not have it.
- **Both engines:** the default scheduler of Kubernetes prefers to spread the pods of a Deployment over
  the nodes and the zones.

It is a preference, not a guarantee: two copies can share a node, for example when the other nodes are
full. Pods that run are not moved when a node comes back. To see where the copies are:

```bash
kubectl get pods -o wide -l serving.knative.dev/service=hello   # Knative engine
kubectl get pods -o wide -l elpio.io/service=hello              # KEDA engine
```

### HTTP add-on in another namespace (KEDA engine)

KEDA asks the HTTP add-on for the load of a service at the address that the add-on's chart gives it in
the namespace `keda`: `keda-add-ons-http-external-scaler.keda:9090`. If yours is elsewhere, give the
operator its address as `<service>.<namespace>:<port>`, with `keda.httpScaler` in the Helm chart or
`ELPIO_KEDA_HTTP_SCALER` in its environment. With a wrong address, a service at zero does not wake up.

## Versions

Elpio drives tools that you install in the cluster. These are the versions its checks ran with;
others may work and have not been tried.

| Tool | Checked with | Known limit |
|------|--------------|-------------|
| Knative Serving | 1.15, 1.24 | |
| KEDA | 2.15, 2.20, 2.21 | 2.20 or later for a service with a request metric (`concurrency`, `rps`) on the `keda` engine |
| KEDA HTTP add-on (`keda` engine) | 0.14.0, 0.16.0 | 0.14 or later |
| Tekton Pipelines | 1.18 | |
| cert-manager | 1.22 | |
| External Secrets Operator | 2.14, 3.0 | 0.16 or later |

An engine or an add-on can be installed while the operator runs, with no restart. The operator remembers
for ten seconds that a kind is absent, so it can take that long to see the new one. A service that was
refused because of it is tried again every minute.

## Changes made by hand

The spec decides. A field that Elpio writes and that someone changes on the `Deployment`, the
Knative `Service` or another object goes back to the spec the next time the operator applies the
resource: when the resource changes, and when the operator starts. Change the resource itself. A
field that Elpio does not write is left alone. The number of replicas is left to the autoscaler.

The fleet API does not take a field from someone else. When a field of an `ElpioService` was changed
with another tool, a request that gives it another value gets a 409, which names the field and that
tool.

## Observability

The operator emits Kubernetes **Events** on reconcile transitions and, when `ELPIO_METRICS=1`,
exposes **Prometheus** metrics on `:9095` (`ELPIO_METRICS_PORT` to change it):
`elpio_reconcile_total{kind,result}`, `elpio_reconcile_duration_seconds`, and
`elpio_services_ready`. An `ElpioService` only reports `Ready` once its rendered child (Knative
Service or KEDA `ScaledObject`) is itself Ready. An object that already
exists under the name a CR needs, and that the CR did not make, is left as it is: the CR reports
`NameTaken` with the name of the object. The `SpecApplied` condition tells whether the objects of
the last spec are in the cluster. When it is `False`, it names the object and the fields that the
cluster refused, while `Ready` still tells whether what runs does. Because every CR exposes `status.conditions`, you
can run the bundled in-cluster [Spero](https://github.com/altikva/spero) supervisor with
`--set spero.enabled=true` on the Helm chart.

## Is my image good?

The `REASON` that `elpio status` shows, from the `Ready` condition, tells what is known of the image:

| Reason | `READY` | Meaning |
|--------|---------|---------|
| `NotStarted` | `true` | KEDA engine only: a request can wake the service, but no pod has started since the last change of the spec |
| `Reconciled` | `true` | a pod of this version has started; the service can be asleep since |
| `PodCannotStart` | `false` | its pod does not start: the message has the reason of Kubernetes and the image. It ends by itself when a pod starts, or when the spec changes |

**`kubectl wait --for=condition=Ready` does not prove the image with the KEDA engine**: nothing starts a pod
before the first request. To prove a new version, send it a request, then look at `elpio status`. The
state follows within 15 seconds. With Knative, each version is started once before the service is ready:
of the image, the state says `Progressing` while it starts, then `Reconciled` or `PodCannotStart`, and never
`NotStarted`.

`PodCannotStart` shows at once when Kubernetes reports an error of the container, such as an image that does not
exist. It takes three minutes when no node takes the pod, or when the pod runs and its readiness probe does not
pass. A service that needs longer to start has it in the meantime, and it ends when the pod is ready. It is the
same on a cluster that adds nodes on demand, when the new node takes more than three minutes to arrive.
To know more, describe the pods: `kubectl describe pods -l elpio.io/service=<name>` with the KEDA engine,
`kubectl describe pods -l serving.knative.dev/service=<name>` with Knative.

## Security

A few install-time knobs harden a deployment:

- **Restrict images.** Set `webhook.allowedRegistries` to a comma-separated allowlist (for
  example, `ghcr.io/altikva,registry.mycorp.io`) so the admission webhook only admits images
  from registries you trust. Leaving it empty accepts images from any registry, which is the
  default for the base install.
- **Run a service without privileges.** With `unprivileged: true` in its spec, the container runs as a
  user other than root, has no Linux capability, cannot gain privileges, and uses the default seccomp
  profile of the runtime. It is off by default, since an image that runs as root does not start this
  way: the service then shows `PodCannotStart` with the reason of Kubernetes. The image has to name its
  user by a number, such as `USER 65532`: Kubernetes refuses a name, which it cannot check.
- **Tighten admission further.** Opt in to `ELPIO_BAN_LATEST=1` to reject mutable `:latest` image
  tags, and `ELPIO_REQUIRE_REQUESTS=1` to require CPU/memory requests on every service.
- **Admission webhook needs cert-manager.** The webhook serves over TLS, so the cluster must
  have cert-manager installed for `webhook.enabled: true` to work.
- **Management API requires OIDC.** The fleet management API fails closed: without
  `ELPIO_OIDC_JWKS_URI` (and the matching issuer and audience) configured, it rejects requests
  rather than running unauthenticated. Cluster credentials are never returned in API responses,
  and cluster bearer tokens can be sourced from a Secret (`tokenSecretRef`) instead of inline.
- **Least-privilege operator RBAC.** The operator's `bind`/`escalate` rights are scoped to the
  built-in `admin`/`edit`/`view` ClusterRoles a Tenant binds, so it can never grant an arbitrary
  role.
- **Verify what you run.** Released images are signed with keyless **cosign** and ship an **SBOM**,
  so you can verify provenance before deploying.

## Quickstart

New to it? [From an empty cluster to the first answer](https://github.com/altikva/elpio/blob/develop/guides/getting-started.md)
installs an engine and Elpio, sends the first request, then sets up HTTPS. See also how to
[upgrade and go back](https://github.com/altikva/elpio/blob/develop/guides/upgrade.md) and how to
[uninstall](https://github.com/altikva/elpio/blob/develop/guides/uninstall.md).

```bash
pip install elpio                  # the elpio CLI

# point kubectl at any cluster (kind, minikube, GKE, EKS, ...) that has a
# serving engine installed — Knative Serving (default) or KEDA.
elpio install                      # applies the CRDs + operator, for Knative the first time
                                   # with KEDA: elpio install --engine keda
elpio deploy -f hello.yaml         # the ElpioService shown above
elpio services                     # list ElpioServices
elpio status hello                 # readiness, its reason, URL
elpio logs hello                   # logs of its running pods: none before it is
                                   # reconciled, or once scaled to zero
elpio rollback hello               # back to the previous revision (Knative engine)
elpio delete hello
```

<p align="center">
  <img src="https://raw.githubusercontent.com/altikva/elpio/main/assets/img/elpio-usage.svg" alt="elpio services and elpio status listing two ready ElpioServices with their engine and URL" width="800">
</p>

Working from a clone instead? `task e2e-up` provisions kind + Knative/KEDA, and
`task operator-run` runs the operator locally (`kopf run -m elpio.operator.handlers`).

## Going back to the previous version

```bash
elpio rollback hello               # all the traffic to the revision before the one that serves
elpio rollback hello --to hello-00003   # or to a revision that you name
elpio rollback hello --to-latest   # follow the latest version again
```

The command sets `traffic` in the `ElpioService` and waits until the requests go there. Nothing is
built or started again but the pods of that revision. When the last change never became ready,
Knative still serves the version before it: the command then keeps that one.

- Run again, it goes one more version back.
- It replaces a traffic split, and prints the command that puts it back. `--to-latest` sends everything
  to the latest version: it does not bring the split back.
- **After a rollback, a new version gets no traffic until `--to-latest`**, `elpio deploy` included.
- A tool that applies your files again, such as Argo CD or Flux, can undo it when the files set
  `traffic`: change them too.
- The previous revision reads its Secrets and ConfigMaps as they are now.
- With the KEDA engine there is no previous revision: the command says so and changes nothing. Deploy
  the previous file again.

## Tenants and existing namespaces

An `ElpioTenant` makes its namespace, and deleting the tenant deletes that namespace with all it
holds. A namespace that already exists is refused (`NameTaken`). To hand it over, label it; it then
stays when the tenant is deleted. The labels are the proof, for any object: whoever can set them can
already change the object, and for a namespace that takes a right on the cluster, which the roles of a
tenant do not give.

```bash
kubectl label namespace <namespace> app.kubernetes.io/managed-by=elpio elpio.io/tenant=<tenant>
```

A tenant cannot take a namespace that has a part in the platform: those that every isolated tenant lets
in, listed below. The admission webhook refuses a new tenant of that name, or with it as
`spec.namespace`; without the webhook the tenant shows `NameReserved`. A tenant that already had one
goes on as before, and its `Ready` condition asks to move it.

A change of `rbac.role` deletes the `RoleBinding` of the role before. A change of `spec.namespace` does so in the
namespace before, which stays with all it holds: the state of the tenant names it, and an administrator of the
cluster deletes it once its data is moved. **Deleting the tenant deletes it too**, unless it was there before the
tenant.

As long as one of these bindings is there, even held by a finalizer, it gives its role: the tenant is not ready,
with the reason `EarlierRoleBinding`, and its state names it. Elpio tries again, and leaves the finalizer alone.

A change of the spec also deletes what it takes off: a `Secret`, the quota, the limits, or the `NetworkPolicy` when
`networkIsolation` becomes `false`, which opens the namespace. Only an object that the tenant made goes. One that was
already out of the spec before the change stays, such as what a version up to 0.3.6 left: the state of the tenant
names it. So does one that a spec added without ever being applied in full, and that the next one takes off. An
earlier `serviceAccount` always stays, without the role of the tenant, for the pods that use it. **A pod that still
uses a `Secret` that is deleted can no longer start**: first change what uses it, then take it off `secrets`.

A member with the `admin` role can give rights to others. Those `RoleBindings` are not from Elpio, and stay when
the role of the tenant goes down. Read all of them after such a change:
`kubectl get rolebindings -n <namespace> -o wide`.

## Isolation between tenants

`networkIsolation`, on by default, closes the namespace of a tenant to the pods of the other
namespaces. It needs a cluster that applies network policies. It lets in:

- the pods of the tenant itself;
- the parts that bring requests to its services: `knative-serving` and `kourier-system` with Knative,
  the namespace of the HTTP add-on with KEDA;
- `keda`, which reads the queue of an `ElpioTask`;
- the namespaces of `tenants.allowedNamespaces` in the Helm chart, or of
  `ELPIO_TENANT_ALLOWED_NAMESPACES` on the operator, separated by commas: name there the one of another
  gateway, or of an ingress controller that calls a service itself.

What it does not do:

- **A service stays reachable through the gateway, by another tenant too.** One that is exposed on the
  Internet answers everyone, and `visibility: cluster-local` answers the whole cluster. A service that
  is not for everyone has to check who calls it.
- It does not limit what goes out of the namespace.
- Tenants share the nodes and their kernel. It suits teams that trust each other, not unknown code.

## Task brokers

An `ElpioTask` reads its queue from Redis, RabbitMQ or NATS JetStream. By default it rests at zero:
KEDA watches the queue and starts a dispatcher when a message waits. The task is `Ready` once KEDA
can watch the queue and its dispatcher stays up; otherwise its `Ready` condition says what to change.

`broker.address` is `host:port`; only NATS can go without the port, which is then 4222. An IPv6
address is not accepted: use a host name. **NATS** needs the HTTP monitoring endpoint of the server
too, since KEDA reads the stream there: port 8222 of the same host, unless `broker.monitoringAddress`
says otherwise. Set `broker.stream` when the stream is not named like the queue, and `broker.account`
when the server configures accounts. KEDA reads a consumer named `<queue>-workers`, which the dispatcher
creates: a task at zero starts one dispatcher for that, then goes back to zero. If the consumer is deleted, a
task at rest creates it again by itself. A dispatcher that runs receives nothing more, until
`kubectl rollout restart deployment/<task>`. In both cases the new consumer receives all that the stream still
holds, messages already handled included: the service that handles them must accept one twice.

**Credentials and TLS** come from Secrets of the task's namespace
([example](https://github.com/altikva/elpio/blob/main/examples/task-secure-broker.yaml)):

```yaml
apiVersion: elpio.io/v1alpha1
kind: ElpioTask
metadata: { name: emails }
spec:
  queue: emails
  handlerService: mailer
  broker:
    type: rabbitmq
    address: rabbitmq.infra:5671
    auth:
      secretName: rabbitmq-emails
      usernameEnv: BROKER_USER       # keys of that Secret
      passwordEnv: BROKER_PASSWORD
    tls:
      enabled: true                  # the certificate is verified
      caSecretName: rabbitmq-ca      # its ca.crt key; without it, the public CAs
```

KEDA takes RabbitMQ credentials in a URL. With other characters than letters, digits and
`._~!*+,;=-`, set `minReplicas` to 1 or more: the dispatcher then runs without KEDA. The same goes
for a queue KEDA cannot reach. A dispatcher reads its credentials when it starts, so restart it after
changing the Secret.

What to know before you open tasks to several teams:

- **Who can read a password.** The dispatcher container, and the `tick` container of a task with a
  `schedule`, hold the credentials in their env vars, for RabbitMQ also inside a URL that KEDA needs
  (`ELPIO_KEDA_RABBITMQ_HOST`). Anyone who can run a command in these pods can read them. The objects
  only hold references, and the dispatcher does not log its env vars.
- **RabbitMQ without `broker.auth`** gets `guest` with the password `guest`, the default account of
  RabbitMQ and of its clients. The `Ready` condition says so. Set `broker.auth` outside of a test.
- **`insecureSkipVerify`** trusts any server. The task then shows the condition `BrokerVerified` as
  `False`, and an event. The condition only speaks of this setting: without `broker.tls`, the
  connection is neither encrypted nor verified, password included, and the task does not show it. A NATS
  address in `tls://` is the exception: it is encrypted, and verified with the public CAs.
- **KEDA calls the address the task gives.** `address` and `monitoringAddress` only accept a server and
  its port, but any server: whoever can create a task can make KEDA and the dispatcher try to connect to
  a server they reach. The monitoring endpoint of NATS is read without credentials, over HTTP unless it
  starts with `https://`. To close this, limit the egress of the `keda` namespace and of the namespaces
  of your tasks with a `NetworkPolicy`; `ElpioTenant` only limits what comes in.

## NATS dead-letter subject

An `ElpioTask` with a `nats` broker consumes the JetStream subject named by
`queue` and publishes messages that exhaust their retries to `<queue>.dead`. A
stream must cover both subjects, and Elpio does not create it. For `queue: jobs`:

```bash
nats stream add jobs --subjects "jobs,jobs.dead" --defaults
```

Without a stream on `<queue>.dead` the dead-letter publish fails. The message is
not acked: NATS redelivers it every 30 seconds, the handler is called again, and
the dispatcher logs an error until the publish succeeds.

## Development

```bash
task dev      # editable install + dev deps
task unit     # unit tests (no cluster)
task lint     # ruff
task e2e      # end-to-end (needs a kind cluster + Knative/KEDA)
```

## Layout

```
src/elpio/
  models/      ElpioService / Task spec (Pydantic mirror of the CRDs)
  engines/     serving-engine strategy: base + knative + keda
  providers/   portability seams: StateStore (in-memory / file), IdentityProvider (OIDC)
  operator/    kopf reconcilers + Events/metrics
  webhook/     admission policy (image allowlist, ban :latest, require requests)
  api/         multi-cluster fleet management API (OIDC-gated)
  dispatcher/  ElpioTask brokers (Redis / RabbitMQ / NATS) with creds + TLS
  tenant.py    ElpioTenant rendering (namespace, RBAC, quotas, NetworkPolicy)
  cli.py       the `elpio` command
deploy/        CRDs + operator manifests (+ Helm chart, optional Spero)
guides/        first steps, upgrade, uninstall
```

## License

Elpio is released under the [Apache License 2.0](https://github.com/altikva/elpio/blob/main/LICENSE), SPDX `Apache-2.0`.
See [LICENSE](https://github.com/altikva/elpio/blob/main/LICENSE) and [NOTICE](https://github.com/altikva/elpio/blob/main/NOTICE). The license does not grant rights to the
Elpio name or marks.

Contributions are accepted under the [Contributor License Agreement](https://github.com/altikva/elpio/blob/main/CLA.md); see
[CONTRIBUTING](https://github.com/altikva/elpio/blob/main/CONTRIBUTING.md).
