# Changelog

All notable changes to Elpio are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/).

## [0.3.7] - 2027-01-05

**A change of an `ElpioTenant` now deletes what it takes off.** `networkIsolation: false` really opens the namespace,
where the rule used to stay, and a `Secret` taken off `secrets` is deleted: a pod that still uses it can no longer
start. The upgrade itself deletes none of them.

### Upgrading from 0.3.6
**The CRDs change, and the operator gets one more right**: to list the pods. With Helm, apply the CRDs first, since
`helm upgrade` leaves them as they are. From a clone at the tag `v0.3.7`:

```bash
kubectl apply -f deploy/crds
helm upgrade elpio deploy/helm/elpio -n elpio-system --reuse-values --wait
```

Or `elpio install` from the 0.3.7 package, which applies the CRDs too and keeps the engine in place. The dispatchers
of the tasks that name no image restart on 0.3.7. From a version before 0.3.6, read the notes of the versions in
between too. [guides/upgrade.md](guides/upgrade.md) has the steps, and the way back.

Before the upgrade:
- **If you applied `deploy/webhook/webhook.yaml`**, write your list of allowed registries in the new file before you
  apply it: the first change of file removes the list, and every image is then accepted.
- **If you have NATS tasks at rest with KEDA 2.20 or 2.21**, those that never started do so after the upgrade, and
  handle the messages that their stream still holds. When the consumer of a task was deleted, **messages already
  handled come back too**: the service that handles them must accept one twice. Look at what the stream holds
  before you upgrade.
- With a role of your own for the operator, add `list` on `pods`.

After the upgrade:
- The state of each tenant names what an earlier spec left in its namespace. Read it, and delete what should not be
  there. This command does not show the values of the secrets:
  `kubectl get elpiotenants -o custom-columns='TENANT:.metadata.name,STATE:.status.conditions[?(@.type=="Ready")].message'`
- A service whose pod does not start can now be shown as not ready, with the reason `PodCannotStart`. Most of these
  services already did not start: the state did not say it. One that needs more than three minutes to start also has
  this reason in the meantime.

### Added
- Three pages in `guides/`, each with what was tried and with which version. The first goes from an empty
  cluster to the first answer, in HTTP then in HTTPS. The second is about upgrading, going back and changing the
  engine. The third is about uninstalling: the services first, then the CRDs, then the operator. In another order
  the deletion can wait for ever, and the page gives the way out.
- `ElpioService`: `unprivileged: true` runs the container as a user other than root, without Linux capabilities,
  without a way to gain privileges, and with the default seccomp profile of the runtime. It is off by default, and
  works with both engines. It needs the new CRD: `helm upgrade` does not change the CRDs, apply them first.

### Changed
- `ElpioTenant`: a change of the spec now deletes what it takes off: a `Secret` of `secrets`, `resourceQuota`,
  `limits`, or the `NetworkPolicy` of `networkIsolation`. **With `networkIsolation: false`, the other namespaces reach
  the pods of the tenant from then on**; up to 0.3.6 the rule stayed. **A pod that still uses a deleted `Secret` can no
  longer start**: first change what uses it, then take it off `secrets`. What an earlier version left is not deleted by
  the upgrade: the state of the tenant names it, and an administrator deletes what should not be there. An earlier
  `serviceAccount` stays too, without the role of the tenant.

### Fixed
- An object that took the name of one that the operator was about to delete is no longer deleted in its place. This
  could happen to a build, or to an object that the spec no longer asks for, when someone replaced it at that moment.
- `elpio install` keeps the engine in place. It used to put `knative` back each time, without saying so, on
  an operator set to `keda`: an upgrade with this command changed the engine. It now says which engine it
  leaves, and `--engine`, or `ELPIO_ENGINE` in its environment, changes it. After that, the services
  went on answering, but their changes were no longer applied, while they were still shown as ready. To get out
  of it: `elpio install --engine keda`. The changes that were waiting are then applied.
  When `ELPIO_ENGINE` comes from a ConfigMap or a Secret, the command stops before any change and says what to do.
- `helm rollback` with Helm 4 from any version between 0.3.3 and 0.3.6 to an earlier one was refused, with
  `webhooks[1].sideEffects: Required value`. The chart now has one object for each webhook, `<release>-services`
  and `<release>-tenants`, in place of `<release>-service-defaults`. While the upgrade replaces it, the change of
  a service can be refused for a moment: try again. In a trial, one request out of 334 was, and none went in
  without the checks. To go back from one of these versions without
  upgrading, first run `kubectl delete mutatingwebhookconfiguration elpio-service-defaults`.
- A restart of the operator with many services no longer slows down when the cluster lacks a kind that the
  operator looks for: a `Certificate` without cert-manager, or an `HTTPScaledObject` with a KEDA HTTP add-on
  that no longer has it. Each service made the operator read the list of the API again. With 100 services and
  a simulated API server, this took up to 12 times longer. A kind that is absent is now remembered for ten
  seconds: one that is installed is seen after that time.
- The URL shown for a service is now one that answers. It is the custom domain once it is served, in `https`
  only when its certificate is there. Without a domain, it is the address inside the cluster, and `elpio status`
  says so. With the KEDA engine, a service that scales on its requests and has no domain shows no URL: the former
  one timed out while the service slept. `elpio status` gives the request to make instead.
- With the KEDA engine, `ingress.tls: true` had no effect and nothing said so. The service now has a
  `DomainReady` condition that is `False`, with the reason `TlsNotSupported`: this engine makes no
  certificate. The service goes on in HTTP, and its `Ready` condition does not change.
- With the KEDA engine, a service whose image does not exist, or whose pod stops at once, was shown as ready.
  `Ready` is now `False` in that case, with the reason `PodCannotStart` and a message that has the reason of
  Kubernetes and the image. A service of which no pod has started since its last change stays ready, with the
  reason `NotStarted`. `elpio status` shows the reason and the message. The role of the operator gets the right
  to list the pods: with a role of your own, add `list` on `pods`, or the state stays `NotStarted`.
- A NATS task that rests at zero, the default, never started with KEDA 2.20 or 2.21, and its messages waited:
  KEDA reads a consumer that only a dispatcher creates. The operator now starts one dispatcher for it, then KEDA
  stops it. **The tasks that waited start after the upgrade, and handle the messages that their stream still
  holds.** The same goes when the NATS server comes after the task, or when the consumer of a task at rest was
  deleted: a new consumer then receives all that the stream still holds, **messages already handled included**,
  so the service that handles them must accept one twice. While the server does not answer, or refuses the
  password, each NATS task at zero keeps one pod that tries again. With an earlier version, set `minReplicas`
  to 1, wait for the task to be ready, then set it back to 0.
- Applying `deploy/webhook/webhook.yaml` again emptied the list of allowed registries, which let every image in.
  The file now leaves `ELPIO_ALLOWED_REGISTRIES` out, so a list set with `kubectl set env` after this file stays.
  **Over a file of 0.3.6 or earlier, the first change of file still removes the list**: write yours in the new
  file before you apply it. When it starts without a list, the webhook says so in its log. The Helm chart keeps
  its own setting, `webhook.allowedRegistries`.
- With the KEDA engine, a service stayed ready when no node took its pod, or when its pod ran and its readiness
  probe never passed. After three minutes, `Ready` is now `False`, with the reason `PodCannotStart` and which of
  the two it is. A service that needs longer to start has it in the meantime, and it ends when the pod is ready.
- Deleting the CRDs waited for ever when the operator, or the CRDs, went before the services. The operator now ends
  this deletion, also when it is put back afterwards.
- With Knative, a service whose last version does not start only said that it was waiting for Knative. Its `Ready`
  condition now has the reason `PodCannotStart`, as with the KEDA engine, and the message has the reason of
  Kubernetes. With both engines, the message also says why Kubernetes refuses to create a container: a `Secret`
  that is missing, or an image that runs as root. A version that takes more than three minutes to be ready shows
  `PodCannotStart` in the meantime, now with Knative too, then the service is ready again.

## [0.3.6] - 2027-01-01

**This is a security fix. Every version from 0.1.0 to 0.3.5 is affected.** Everyone should upgrade, and
without waiting if you ever changed `rbac.role` or `spec.namespace` of an `ElpioTenant`.

### Security
- `ElpioTenant`: when `rbac.role` changed, the `RoleBinding` of the role before stayed next to the new one, and the
  tenant was shown as ready. A tenant that went from `admin` or `edit` to `view` kept its rights, and so did a
  member taken off the list in the same change. When `spec.namespace` changed, the binding stayed in the
  namespace before. These bindings are now deleted.

### Upgrading from 0.3.5
Upgrade the operator: `helm upgrade` with the chart of a clone at the tag `v0.3.6`, or `elpio install`
from the 0.3.6 package. The CRDs and the rights of the operator do not change. The dispatchers of the tasks that
name no image restart on 0.3.6. From a version before 0.3.5, read the notes of the versions in between too.

With KEDA, do not run `elpio install` as it is. In this version it has no option for the engine, and it sets the
operator back to `knative`: the changes of the services are then no longer applied. From 0.3.5, change the image only:

```bash
kubectl set image -n elpio-system deployment/elpio-operator operator=ghcr.io/altikva/elpio:0.3.6
```

From an earlier version, set `ELPIO_ENGINE` to `keda` in `deploy/operator/deployment.yaml` of a clone at the tag
`v0.3.6`, then run `elpio install --manifests deploy` in it. If the engine was already set back:
`kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda`.

**The upgrade deletes by itself the bindings that an earlier change left**, when the operator starts. Nothing to
change in the tenants. Only the bindings that the tenant made go. One that has the name of an earlier role and
another owner stays, and the state of the tenant names it. If a binding cannot be deleted, the tenant is not ready,
with the reason `EarlierRoleBinding`, and the operator tries again. This is also so for a binding that a finalizer
holds: Kubernetes gives its rights as long as it is there. Elpio does not remove the finalizer: look at who put it
there, then remove it yourself.

The service account of the tenant loses its rights as well in a namespace that the tenant left. A pod that stayed
there and calls the Kubernetes API is refused from then on.

With a role of your own for the operator, check that it has `list` and `delete` on `rolebindings`, and `list` on
`namespaces`, in the whole cluster.

**If you do not upgrade now**, list these bindings:

```bash
kubectl get elpiotenants -o custom-columns=TENANT:.metadata.name,ROLE:.spec.rbac.role,NAMESPACE:.status.namespace
kubectl get rolebindings -A | grep elpio-tenant-
```

A tenant without a role has `edit`. Each tenant has one binding, `elpio-tenant-<role>`, in its namespace. Delete the
others: `kubectl delete rolebinding elpio-tenant-<earlier role> -n <namespace>`.

**What the upgrade does not do:**
- A member who had the `admin` role could give rights to others, with bindings of their own. They are not from Elpio
  and stay. After a role goes down from `admin`, read all of them: `kubectl get rolebindings -n <namespace> -o wide`.
- It cannot tell what was done with the rights that stayed.
- A `Secret` taken off `secrets`, and a quota, limits or a network policy that the spec no longer asks for, still stay.

### Changed
- `ElpioTenant`: after a change of `spec.namespace`, the state names the namespace before as long as it is there.
  Elpio does not delete it, since it holds data. It also says when deleting the tenant would delete it.

## [0.3.5] - 2026-12-29

### Upgrading from 0.3.4
The role of the operator gets the right to read a `ClusterIssuer` by its name. The chart and
`elpio install` add it. With a role of your own, add `get` on `clusterissuers` of `cert-manager.io`:
without it, the state of the domains stays as before.

Upgrade the operator: `helm upgrade` with the chart of a clone at the tag `v0.3.5`, or `elpio install`
from the 0.3.5 package. The CRDs do not change. The dispatchers of the tasks that name no image restart
on 0.3.5.

### Changed
- `ElpioService`: `DomainReady` names the `ClusterIssuer` that is missing (`IssuerNotFound`) or not ready
  (`IssuerNotReady`), and shows why a request of a certificate was refused. It used to say only that the
  certificate was being issued. The message of the `ClusterIssuer` itself is not copied, only its reason,
  since it can name objects of the platform.

## [0.3.4] - 2026-12-29

### Upgrading from 0.3.3
Upgrade the operator: `helm upgrade` with the chart of a clone at the tag `v0.3.4`, or `elpio install`
from the 0.3.4 package. The CRDs do not change. The dispatchers of the tasks that name no image restart
on 0.3.4.

### Added
- `certificates.clusterIssuer` in the Helm chart, or `ELPIO_CLUSTER_ISSUER` on the operator: the
  cert-manager `ClusterIssuer` that signs the certificates of the custom domains. The default is still
  `letsencrypt`: without this setting, nothing changes and no certificate is issued again.
  - **A change of this setting issues the certificate of every domain again.**
  - With an issuer that does not exist or is not ready, the domains keep their previous certificate and
    fail when it expires. Check that `DomainReady` is `True` on each service after the change.

## [0.3.3] - 2026-12-29

### Before upgrading
**Files that create an `ElpioTenant` and also name it in `tenants.allowedNamespaces` are refused on a new
cluster, so also when you rebuild one after a failure.** Where the tenant is already there, it goes on as
before. To check, compare the namespaces of your tenants with the setting, then with `keda`,
`knative-serving`, `kourier-system` and the namespace of the KEDA HTTP add-on:

```bash
kubectl get elpiotenants -o custom-columns=TENANT:.metadata.name,NAMESPACE:.status.namespace
helm get values elpio -n elpio-system
```

For a name that is in both, give the tenant another one, or remove it from the setting if it does not have
to reach the other tenants.

### Upgrading from 0.3.2
Upgrade the operator: `helm upgrade` with the chart of a clone at the tag `v0.3.3`, or `elpio install`
from the 0.3.3 package. The CRDs do not change. The dispatchers of the tasks that name no image restart
on 0.3.3.

### Changed
- A new `ElpioTenant` cannot take a namespace that every isolated tenant lets in: `keda`, those of the
  engine, and those of `tenants.allowedNamespaces`. The admission webhook refuses it, and the operator
  shows `NameReserved`. A tenant that already had one goes on as before, and its `Ready` condition asks
  to move it.

## [0.3.2] - 2026-12-29

### Upgrading from 0.3.1
Only the command line changes: upgrade the `elpio` package. The operator and the chart only take the
new version, and the CRDs do not change. When you upgrade the operator too, the dispatchers of the tasks
that name no image restart on 0.3.2.

### Added
- `elpio rollback <service>`: sends the traffic of a service back to its previous revision with the
  Knative engine, or to the one named with `--to`. When the last change never became ready, it keeps the
  revision that serves. With the KEDA engine, which keeps no previous revision, it says so and changes
  nothing.
  - **After a rollback, a new version gets no traffic until `elpio rollback <service> --to-latest`.**
  - It replaces a traffic split, and prints the command that puts it back. `--to-latest` sends everything
    to the latest version: it does not bring the split back.

## [0.3.1] - 2026-12-29

### Upgrading from 0.3.0
Upgrade the operator: `helm upgrade` with the chart of a clone at the tag `v0.3.1`, or `elpio install`
from the 0.3.1 package. The CRDs do not change. The dispatchers of the tasks that name no image restart
on 0.3.1.

- After the upgrade, a service of an isolated tenant answers through the gateway, on the Internet if it
  is exposed. Check that a service that is not for everyone verifies who calls it.
- `helm rollback` to 0.3.0 brings the previous policy back, and what it blocked.

### Fixed
- `ElpioTenant` with the KEDA engine: on a cluster that applies network policies, the services of an
  isolated tenant did not answer through the gateway.

### Changed
- `ElpioTenant`: the policy of an isolated tenant lets in the namespaces of the engine
  (`knative-serving` and `kourier-system`, or the one of the KEDA HTTP add-on) and `keda`, so that
  requests sent through the gateway reach the services of an isolated tenant. The pods of two tenants
  still cannot call each other. The policy of an existing tenant changes when the operator starts.

### Added
- `tenants.allowedNamespaces` in the Helm chart, or `ELPIO_TENANT_ALLOWED_NAMESPACES`: other namespaces
  that isolated tenants let in, such as the one of another gateway. Empty by default.

## [0.3.0] - 2026-12-28

### Upgrading from 0.2.0
In this order. The reasons are in the breaking changes below. From 0.1.0, go to 0.2.0 first: the
upgrade straight to 0.3.0 has not been tried.

1. List the changes made by hand on the objects of Elpio, with the command given below. Write each
   value to keep in the Elpio resource.
2. With services on the KEDA engine whose metric is `concurrency` or `rps`: upgrade KEDA to 2.20 or
   later, then the KEDA HTTP add-on to 0.14 or later, at a quiet moment.
3. Stop the dispatcher of each Redis task whose handler can take close to 30 seconds:
   `kubectl annotate scaledobject/<task> -n <namespace> autoscaling.keda.sh/paused-replicas=0`, then
   wait for its pod to go. Messages wait in the queue.
4. Apply the CRDs by hand, from a clone at the tag `v0.3.0`: `kubectl apply -f deploy/crds`. Helm
   does not upgrade the CRDs of an installed chart. `elpio install` applies its own.
5. Upgrade the operator: `helm upgrade` with the chart of the same clone, or `elpio install` from the
   0.3.0 package. With the services of step 2 and an add-on outside of the namespace `keda`, set its
   address in the same upgrade: `keda.httpScaler` in the chart, or `ELPIO_KEDA_HTTP_SCALER` on the
   operator. The dispatchers that name no image restart on 0.3.0.
6. Start the dispatchers of step 3:
   `kubectl annotate scaledobject/<task> -n <namespace> autoscaling.keda.sh/paused-replicas-`.

To go back, run `helm rollback` and leave the new CRDs in place. For the services of step 2, the
breaking changes give what to delete afterwards.

### Breaking changes
- **KEDA engine: a service with the metric `concurrency` or `rps` now needs KEDA 2.20 or later, and the
  KEDA HTTP add-on 0.14 or later.** 0.2.0 worked with KEDA 2.15. Upgrade KEDA first, then the add-on,
  then Elpio.
  - **Requests can hang while the add-on is upgraded**, since they go through it. From 0.13.0, with one
    client per service, a few requests per service got no answer before the client gave up at 60
    seconds (up to five in our trials). Choose a quiet moment, and give the clients a timeout. In the
    same trials, the upgrades of KEDA from 2.15.1 to 2.21.2 and of Elpio lost no request.
  - Not concerned: the Knative engine, services with the metric `cpu`, and every `ElpioTask`. KEDA 2.15
    still serves them.
  - With an older KEDA or add-on, a request may not wake a service. So Elpio refuses it before it
    touches anything: `SpecApplied` says which one to upgrade, the services go on with the objects of
    0.2.0, and no change of their spec is applied until then. A new service gets no object.
- **KEDA engine: the `HTTPScaledObject` of these services is replaced** by an `InterceptorRoute` and a
  `ScaledObject` of Elpio: the add-on is to remove that kind in 1.0. When the new operator starts, it
  takes over the `ScaledObject` of each service, then deletes the `HTTPScaledObject`. The address of
  the services does not change.
  - Upgrade the add-on to 1.0 only after Elpio, once no `HTTPScaledObject` is left:
    `kubectl get httpscaledobjects -A`.
  - If the add-on is not in the namespace `keda`, set `keda.httpScaler` in the Helm chart, or
    `ELPIO_KEDA_HTTP_SCALER` on the operator. Otherwise `SpecApplied` gives the address to set.
  - To go back to 0.2.0, wait after the rollback until each `HTTPScaledObject` is `Ready`, then delete
    the routes, which 0.2.0 does not know and which come first:
    `kubectl delete interceptorroutes -A -l app.kubernetes.io/managed-by=elpio`. Until then, a new
    host or port of a service has no effect. This is no longer possible with the add-on 1.0.
- `ElpioTask`: without `dispatcherImage`, the dispatcher has the version of the operator,
  where it was `latest`. `ghcr.io/altikva/elpio-dispatcher:latest` counts as not set: 0.2.0
  wrote it in every task that named no image. To choose another image, name its version or
  its digest. An upgrade of the operator now restarts these dispatchers.
- Before that upgrade, stop the dispatcher of a Redis task whose handler can take close to
  30 seconds, as in the steps for 0.2.0: the dispatcher of 0.2.0 has 30 seconds to stop,
  and Redis loses the message it has in hand if it is killed.
- **A change made by hand on an object that Elpio renders is overwritten when the new operator
  starts.** Up to 0.2.0, such a change blocked the resource instead: no change of its spec was
  applied anymore. Before the upgrade, list who else wrote on these objects:

  ```bash
  kubectl get deployments,services,cronjobs,namespaces,serviceaccounts,resourcequotas,limitranges,networkpolicies,rolebindings,secrets \
    -A -l app.kubernetes.io/managed-by=elpio --show-managed-fields -o go-template='{{range .items}}{{$o := .}}{{range .metadata.managedFields}}{{if not .subresource}}{{if ne .manager "elpio"}}{{$o.kind}} {{$o.metadata.namespace}}/{{$o.metadata.name}}: {{.manager}}{{"\n"}}{{end}}{{end}}{{end}}{{end}}'
  ```

  Add the kinds of what is installed: `ksvc,domainmappings` with the Knative engine,
  `httpscaledobjects` with the KEDA engine, `scaledobjects,triggerauthentications` with KEDA,
  `certificates` with cert-manager, `externalsecrets` with the External Secrets Operator, and
  `elpioservices` if you have functions: the service of a function goes back to its spec at its
  next build. An object that lost its label `app.kubernetes.io/managed-by` is not listed.

  A controller of the cluster can be in the list. A name such as `kubectl-edit` or `kubectl-patch`
  is a change made by hand. Only the fields that Elpio writes go back: `kubectl get <object> -o yaml
  --show-managed-fields` tells which ones were changed. Write the value in the Elpio resource, or
  accept to lose it. On a cluster, the command was tried with a Knative service only.
- `ElpioTenant`: a quota raised by hand on `elpio-quota` goes back to the one of the tenant, and new
  pods can then be refused. Write the value in the `ElpioTenant` **before** the upgrade.
- Fleet API: a service whose field was changed with another tool gets a 409, which names the field
  and that tool, where it got a 500.

### Added
- A `SpecApplied` condition on every Elpio resource: whether the objects of its last spec are in
  the cluster. When one is refused, it gives the object, the fields and the reason, and the
  operator tries again every minute. `Ready` does not change: it is about what runs.
- `ElpioTask`: `status.dispatcherImage`, the image of the last dispatcher seen available. It is
  absent as long as none was.
- `ElpioTask`: a `DispatcherUpdated` condition. While a new dispatcher replaces the one that
  runs, it says so and since when, and `status.dispatcherImage` keeps the previous image.
  `Ready` does not change: the previous dispatcher still serves the queue. After 180 seconds
  without progress, it gives the command that shows why. Nothing is rolled back. At zero
  replicas its reason is `Idle`, and its status `Unknown` when the image has not run yet.
- `ElpioService`: a `DomainReady` condition for a service with `ingress.host` on the Knative
  engine. It follows the `DomainMapping` and, with TLS, the `Certificate`, and gives their
  reason when the domain is not served. `Ready` does not change: it is about the service.

### Changed
- Helm chart: the role of Spero, off by default, no longer reads the objects of the KEDA HTTP
  add-on. Spero does not use them. It still reads the Elpio resources and the `ScaledObject`.

### Fixed
- A field changed by hand on a rendered object made every later change of the resource fail, without
  a word in its status. The spec now decides on the fields that Elpio writes.
- `ElpioTenant`: a key removed from `secrets` stayed in the `Secret`. It is now removed. One that was
  removed before the upgrade stays: delete it from the `Secret` yourself.
- `ElpioService` on the KEDA engine: a change of `scaling.metric` from a request metric to `cpu` was
  refused at each try, without a word in the status. Now the pods stay, both ways. The address
  that clients use changes: see "Changing the metric of a service" in the README first.
- An object with the labels of Elpio that another controller made is no longer taken for one of
  ours: it is reported with `NameTaken`.
- While the operator looked for a kind that the cluster does not have, its other handlers could fail with
  a `KeyError` and wait a minute to try again. This is how it runs once the add-on 1.0 has removed
  `HTTPScaledObject`.
- Shorter operator logs: an unexpected error is given by its type and its calls.
  The operator needs kopf 1.44 or later.
- `ElpioTask`: a dispatcher has 60 seconds to stop, enough to wait for its handler, which
  can take 30, and to settle the message in hand.
- `ElpioTask`: a dispatcher created with `latest` kept pulling its image at every start after
  it moved to a version, and did not start when the registry was away. The operator now
  writes the pull policy: `Always` for `latest` or no version, `IfNotPresent` for a version
  or a digest. The upgrade corrects the dispatchers that 0.2.0 created.
- `ElpioService`: a changed or removed `ingress.host` left the old `DomainMapping` and its
  `Certificate`, and the old domain kept answering. What an
  earlier spec left behind is removed, also when the upgraded operator starts. The old
  `Certificate` goes just before the new one is applied: both write to the same Secret, and
  cert-manager issues nothing while the two exist. When a `Certificate` that the service did
  not make uses that Secret, it is left alone and `DomainReady` names it (`SecretInUse`).

## [0.2.0] - 2026-12-27

First release under the Apache License 2.0.

### Upgrading from 0.1.0
Tried from the published 0.1.0 with a service, a Redis task, a tenant and a function,
with the Helm chart, there and back: nothing was lost or recreated, and the service kept
answering. The same with the KEDA engine, two services, a RabbitMQ task and a NATS task,
these two with a dispatcher at rest. The upgrade with `elpio install` was tried with a
service.

1. Write the port in the `broker.address` of each Redis or RabbitMQ task that has none.
   This restarts its dispatcher: on Redis, do it while the queue is empty, since 0.1.0 can
   lose the message it has in hand when it stops.
2. Stop the dispatcher of each Redis task, and wait for its pod to go. Messages wait in
   the queue: `kubectl annotate scaledobject/<task> autoscaling.keda.sh/paused-replicas=0`.
   RabbitMQ and NATS tasks can keep running.
3. Apply the CRDs by hand, from a clone: `kubectl apply -f deploy/crds`. Helm does not
   upgrade the CRDs of an installed chart. `elpio install` applies them.
4. Upgrade the operator: `helm upgrade`, or `elpio install` from the 0.2.0 package.
5. If you applied the build pipeline yourself, apply it again in each namespace that has
   it: `kubectl apply -f deploy/tekton`.
6. In the tasks that set `dispatcherImage`, set it to the 0.2.0 image. The others use
   `latest`: their next pod runs the new version, even before you upgrade the operator.
7. Start the dispatchers: `kubectl annotate scaledobject/<task> autoscaling.keda.sh/paused-replicas-`.
8. A RabbitMQ or NATS task that rests at zero never ran in 0.1.0, and now does: expect the
   messages that wait. If the NATS stream is not named like the queue, set `broker.stream`.

`ElpioFunction` did not work in 0.1.0: builds fail with the default builder, and the
service of a built function is refused. A function left in `BuildFailed` is built again
when its spec changes. `elpio install` from the 0.1.0 package did not work either.

On the KEDA engine, 0.1.0 can keep serving the old version of a service after a change,
without saying so. If you changed a service since, check what it serves after the upgrade.

To go back, stop the dispatchers, run `helm rollback`, set the 0.1.0 dispatcher image,
and start them again. Leave the new CRDs in place.

### Breaking changes
- **Write the port in `broker.address` before you upgrade to 0.2.0.** An `ElpioTask` whose
  address is not one server with its port is refused, with the reason `InvalidAddress`.
  0.1.0 took port 6379 or 5672 when a Redis or RabbitMQ address had none; it accepts the
  port too, so you can write it now. For NATS, the port can be left out, and a scheme, a
  user and a path are still accepted.
- The dispatcher of a task refused in this way is not removed: it still reads the queue at
  its previous address. No other change to the task is applied until the address is
  corrected, a new `dispatcherImage` included. The state of the task says both.
- An IPv6 address is refused too, where 0.1.0 could use one for NATS: write a name or an
  IPv4 address. `redis://`, a database number, a RabbitMQ virtual host and a list of NATS
  servers are refused: the dispatcher of 0.1.0 already stopped on them.
- A resource whose object already exists, and was made by someone else, is refused with
  the reason `NameTaken`. 0.1.0 replaced that object. Give the resource another name, or
  remove the object yourself.
- An `ElpioTenant` is refused in the same way when its namespace already exists. Choose
  another namespace, free that one yourself, or hand it over with two labels, see
  "Tenants and existing namespaces" in the README.
- A tenant of 0.1.0 that took over an existing namespace keeps working. 0.2.0 no longer
  deletes that namespace with the tenant, and the state of the tenant says so. Check it
  before you delete such a tenant:
  `kubectl get elpiotenant <tenant> -o jsonpath='{.status.conditions[*].message}'`. After a
  return to 0.1.0, deleting the tenant deletes the namespace again: save it first.
- Another object that 0.1.0 took over, such as a `Deployment`, cannot be told from one it
  made: it is deleted with its resource. Save what you need before you delete it.

### Known limits
- Function builds are checked end to end on kind clusters, with the Knative engine and
  on volumes that belong to root. The build also ran on a Google Cloud disk, no other.
- A RabbitMQ password with other characters than letters, digits and `._~!*+,;=-` needs a
  task with `minReplicas` at 1 or more. The task says so.
- A custom domain needs a right that Knative does not give by default, see the README.
  Without it the domain does not answer, and the `ElpioService` is `Ready` all the same.
- The KEDA engine uses `HTTPScaledObject`, which the KEDA HTTP add-on plans to remove in
  its 1.0. Stay on an earlier version of the add-on.

### Changed
- Relicensed under the Apache License 2.0 (`Apache-2.0`), replacing MIT for code and
  CC-BY-4.0 for docs. Releases up to and including 0.1.0 stay available under their
  original terms. Added a `NOTICE` file.
- `ElpioService` reports Ready from its child's actual readiness, not from the apply.
- Operator code: shared owner-reference and apply loop for the kopf handlers,
  per-object tenant builders, a deterministic CA temp file.

### Added
- Contributor License Agreement (`CLA.md`) and a `CONTRIBUTING.md` guide. New
  contributors sign through CLA Assistant on their first pull request.
- `ElpioService`: custom domains with automatic TLS (Knative engine), traffic
  splitting across revisions, and environment from Secrets, ConfigMaps, `envFrom`
  and External Secrets (External Secrets Operator 0.16 or later).
- Operator observability: Prometheus metrics, Kubernetes Events, richer
  `status.conditions`.
- `ElpioTask`: broker credentials and TLS, from Secrets of the namespace of the task,
  named by `broker.auth.secretName` and `broker.tls.caSecretName`.
- Opt-in admission checks: ban `:latest` images, require resource requests.
- `FileStateStore`, so the fleet registry survives restarts.
- Cluster token and CA read from a Secret reference.
- Helm chart: optional in-cluster Spero deploy.
- CLI: `status`, `logs` and `delete` commands.
- Release images on GHCR signed with keyless cosign, with SBOMs attached.
- CI: e2e suite on a kind cluster, one cluster per serving engine.

### Fixed
- `ElpioTask`: a task on RabbitMQ or NATS that rests at zero, the default, starts when
  a message waits. KEDA was given the address of the dispatcher, where it needs a URL
  for RabbitMQ and the HTTP monitoring endpoint for NATS, so no dispatcher ever
  started. New optional fields for NATS: `broker.monitoringAddress`, `broker.stream`
  and `broker.account`.
- `ElpioTask` is `Ready` when its Secrets are complete, KEDA can watch the queue of a
  task that rests at zero, and the dispatcher stays up. It used to be `Ready` as soon
  as its objects were applied. The condition says what is missing.
- KEDA engine: a change to a service woken by requests takes effect while it is in use.
  With 0.1.0 the old version still answered after three minutes, and nothing said so;
  the new one now answers within seconds. The operator no longer applies the minimum
  number of pods, zero by default, over the number the autoscaler chose. The trials show
  the effect of this fix, not the exact cause: they never saw the pods go back to zero.
- A resource no longer takes over an object it did not make. It used to replace an
  object of the same kind and name, such as a `Deployment` or a namespace, and to
  delete it with itself. It now changes nothing and is not `Ready`, with the reason
  `NameTaken` and the name of the object. Objects made by 0.1.0 are recognised.
- `ElpioTenant`: a namespace that is older than its tenant is no longer deleted with it.
- `ElpioTask`: an address that is not one server with its port is refused, with the
  reason `InvalidAddress`. A task with `insecureSkipVerify` shows the condition
  `BrokerVerified` as `False`, and a RabbitMQ task without `broker.auth` says that it
  uses the default account.
- NATS dispatcher: it exits after five seconds without a first connection, where it
  tried for two minutes a server that refuses its password.
- Operator RBAC: one more right, to read, create and patch the `triggerauthentications` of KEDA.
- `elpio install` works from the published package. The manifests were not in it,
  so the command only worked from a clone. The operator it installs now has the
  version of the package, where it was `latest`: running `elpio install` again
  with a newer version upgrades the operator.
- Helm chart: `helm upgrade --reuse-values` from 0.1.0 no longer fails on the
  missing `spero` values.
- `ElpioFunction`: the service of a built function is published. Its image was
  written as a string, which the `ElpioService` CRD refuses, so no function was
  ever served. If publishing fails for another reason, the function now says so in
  its `Ready` condition (`PublishFailed`) and in an event, and it is tried again.
- The `ElpioService` examples write `image` as an object, the only form the CRD
  accepts. Images on a registry with a port, and images pinned by digest, are now
  read correctly by the admission policy.
- `ElpioFunction`: the build pods set `fsGroup: 65532`, the group of the git clone,
  so it can write to a volume that belongs to root, as cloud disks usually do.
- `ElpioFunction`: old build runs no longer pile up. The run of the current
  generation and the two newest older ones are kept; the rest are deleted with
  their workspace volumes, `<name>-build` runs of earlier versions included. This
  happens at each spec change and when the operator restarts. No new RBAC verb.
- `ElpioFunction`: a build superseded by a spec change is cancelled, so it stops
  using resources and no longer goes on to push its image.
- `ElpioFunction`: a failed build raises one `BuildFailed` event, where it used
  to raise one every 15 seconds.
- Dispatcher extra: `pika` is capped below 2.0 (`pika>=1.3,<2`). pika 2.0 removes
  `BlockingConnection`, which the RabbitMQ adapter is built on, so a fresh install
  of `elpio[dispatcher]` would fail at startup once 2.0 is out. Moving off
  `BlockingConnection` is separate work.
- Redis dispatcher: a requeue or dead-letter that meets a temporary server error
  (`READONLY`, `OOM`, `LOADING`, `CLUSTERDOWN`, `TRYAGAIN`, `MASTERDOWN`) is
  retried, where the message used to be lost. `READONLY` drops the connection
  first. On any other error the worker still fails, after writing the message
  body and its list to the error log so it can be pushed back. Treat those logs
  as holding whatever personal data the messages hold.
- RabbitMQ dispatcher: a dead-lettered message is now persistent, so it survives a
  broker restart, and keeps the producer's properties, except `user_id`,
  `expiration` and the `CC` header. If the dead-letter queue is missing, the
  publish fails and the original is not acked, where the message used to be lost.
- NATS dispatcher: a failed dead-letter publish no longer acks the message, which
  lost it. It is redelivered after 30 seconds. A JetStream stream must cover
  `<queue>.dead`.
- Dispatcher: a lost broker connection is retried with a capped backoff, where the
  worker used to exit (Redis, RabbitMQ) or keep polling a dead connection (NATS).
  Refused credentials, bad certificates and configuration errors still surface.
  A call that holds no message gives up after ten attempts; a Redis requeue or
  dead-letter is retried until it goes through. SIGTERM now lets the message in
  hand be settled, then closes the connection. An empty NATS queue no longer logs
  an error on every poll.
- Dispatcher: a failing message is now dead-lettered after `ELPIO_MAX_ATTEMPTS`
  deliveries on Redis, RabbitMQ and NATS; the count used to restart at each
  redelivery, so it was retried for ever. RabbitMQ retries go to the back of the
  queue. A dispatcher from an earlier version cannot read a Redis entry that has
  been retried, and loses it: scale the dispatcher to zero when switching
  versions.
- `ElpioFunction`: an operator restart no longer sends a function back to
  `Building` for good, and an update now publishes once its build succeeds.
  Each generation of the spec gets its own PipelineRun,
  `<name>-build-<generation>`, cut to 63 characters. A function left in
  `Building` by this bug is built once more after the upgrade. A failed build is
  retried by changing the spec.
- `ElpioFunction`: an update that keeps its `image` tag now reaches the running
  service. The `elpio-buildpacks` pipeline reports the digest of the image it
  pushed, and the `ElpioService` is published as `<image>@sha256:...`, so an older
  build that finishes last no longer changes what is served. Upgrade the pipeline
  with the operator (`kubectl apply -f deploy/tekton`, or the Helm chart): with the
  earlier pipeline the service is still published by tag, and the operator logs a
  warning. Functions already published move to a digest at their next update.
- `ElpioFunction`: a function builds with the default builder. The
  `elpio-buildpacks` pipeline used the catalog `buildpacks` task, which asks for a
  Platform API the current lifecycle no longer supports and runs as user 1000,
  which the builder does not define. The pipeline now has its own build step. It
  runs as the user the builder image declares, never as root, so it follows
  `spec.builder`. A custom builder needs lifecycle 0.14 or later and a numeric,
  non-root user. Upgrade the pipeline with the operator.
- `ElpioFunction`: a Go function builds. The build asked for a process named `web`,
  which the Go buildpack does not define; the default process of the buildpacks is
  used instead.
- `ElpioFunction`: a `subPath` that is absolute or contains `..` fails the build.

### Security
- Management API: fails closed without OIDC, redacts cluster credentials, and
  authorizes each endpoint against the resource it touches.
- Identity: JWT audience and issuer enforced, JWKS over HTTPS only.
- Operator RBAC: `bind`/`escalate` scoped to the admin, edit and view ClusterRoles.
- `NatsBroker`: hardened sync-over-async lifecycle.
- Every workflow action pinned to a commit; Dependabot keeps them and the Python
  dependencies up to date.

## [0.1.0] - 2026-06-06

### Added
- Initial project scaffold (Altikva open-source product, MIT + CC).
- `ElpioService` CRD (`elpio.io/v1alpha1`) with scale-to-zero defaults.
- Kubernetes operator (kopf) reconciling `ElpioService` onto a serving engine.
- Serving-engine strategy: **Knative** (default) and **KEDA**, behind one CRD.
- Portability seams: `StateStore`, `IdentityProvider` interfaces.
- `elpio` CLI: `install`, `deploy`, `services`, `operator`, `version`.
- `ElpioFunction` / `ElpioTask` stub CRDs (Phase 3).
- Unit tests (model + engine rendering) and a kind-based e2e harness stub.

[Unreleased]: https://github.com/altikva/elpio/compare/v0.3.6...HEAD
[0.3.6]: https://github.com/altikva/elpio/compare/v0.3.5...v0.3.6
[0.3.5]: https://github.com/altikva/elpio/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/altikva/elpio/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/altikva/elpio/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/altikva/elpio/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/altikva/elpio/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/altikva/elpio/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/altikva/elpio/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/altikva/elpio/releases/tag/v0.1.0
