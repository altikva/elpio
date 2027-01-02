# Upgrade Elpio, and go back

Read the [CHANGELOG](../CHANGELOG.md) of each version between yours and the new one: a version that asks for
something says so under "Upgrading from".

**From 0.3.6 or earlier, if you have an `ElpioTenant`:** from 0.3.7, a change of its spec deletes what it takes off.

- `networkIsolation: false` now really opens the namespace: its `NetworkPolicy` goes. Before, it stayed.
- A `Secret` taken off `secrets` is deleted, and a pod that still uses it can no longer start. First change what uses it.

The upgrade itself deletes none of them. What an earlier spec left is named in the state of the tenant, and an
administrator deletes what should not be there. To read that state, without the values of the secrets in the spec:

```bash
kubectl get elpiotenants -o custom-columns='TENANT:.metadata.name,STATE:.status.conditions[?(@.type=="Ready")].message'
```

## With `elpio install`

Install the new version of the command line, then:

```bash
elpio install
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
```

**Up to 0.3.6, the command sets the engine back to Knative.** With the KEDA engine, the services go on
answering, but their changes are no longer applied, while they are still shown as ready. Put the engine back
after each `elpio install`; the changes that were waiting are then applied:

```bash
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda
```

From 0.3.7 the command keeps the engine that is in place, and says which one it is.

The settings that you added to the operator with `kubectl set env` stay. Those that you wrote in your own copy of
`deploy/operator/deployment.yaml` do not, when the new file lacks them: copy them to the new one, and install
from it with `elpio install --manifests deploy`.

`elpio install` does not touch the admission webhook. If you installed it from `deploy/webhook/webhook.yaml`,
**write your list of allowed registries in the new file before you apply it.** The files up to 0.3.6 have an
empty list, which lets every image in. Later ones leave the list out: a list set with `kubectl set env` after
such a file stays, but one that was in the file applied before, or set over it, is removed. Without a list, the
webhook says in its log, when it starts, that it accepts the images of every registry.

## With Helm

Helm does not upgrade the CRDs: apply them first. From a clone at the tag of the new version:

```bash
kubectl apply -f deploy/crds
helm upgrade elpio deploy/helm/elpio -n elpio-system --reuse-values --wait
```

To go back:

```bash
helm history elpio -n elpio-system
helm rollback elpio <revision> -n elpio-system --wait
```

**From 0.3.3, 0.3.4, 0.3.5 or 0.3.6 to 0.3.2 or earlier, Helm 4 refuses the rollback**, with
`webhooks[1].sideEffects: Required value`. Delete the configuration of the webhook first; the rollback makes
it again:

```bash
kubectl delete mutatingwebhookconfiguration elpio-service-defaults
helm rollback elpio <revision> -n elpio-system --wait
kubectl get mutatingwebhookconfiguration elpio-service-defaults
```

`elpio` is the name of the Helm release: put yours. If the first command finds nothing, list the
configurations with `kubectl get mutatingwebhookconfiguration`, and use the name of the one that belongs to
Elpio, in the last command too. **From the first command to the end of the rollback,
services are accepted without the checks of the webhook**, the allowed registries included. So run the rollback
at once, and check with the last command that the configuration is back. Tested with a rollback from
0.3.5 to 0.3.2, and from 0.3.6 to 0.1.0.

**A version up to 0.3.6 does not know `unprivileged`**: after a rollback to one of them, the pods of such a service
run again without these settings, and nothing says so.

**A rollback to 0.3.5 or earlier opens again the security problem that 0.3.6 fixed**: a tenant whose role goes
down keeps the rights before. Look at its `RoleBindings` by hand after each change of role or of namespace, as the
[notes of 0.3.6](../CHANGELOG.md) say.

## Changing the engine

**The services do not answer during the change.** The engine is the same for all the services, and a service
does not move from one to the other by itself: remove the services, change the engine, deploy them again. The
new engine has to be installed in the cluster first, and you need the file of each service.

```bash
kubectl delete elpioservices --all -A --cascade=foreground
elpio install --engine knative     # or --engine keda
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
elpio deploy -f hello.yaml
kubectl wait --for=condition=Ready elpioservice/hello -n default --timeout=240s
elpio status hello
```

`elpio install` says `engine changed from keda to knative`, and `elpio status` shows the new engine in the
column `ENGINE`. With a version before 0.3.7, or with Helm, the second command is another one:

- before 0.3.7: `kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=knative`
- with Helm: `helm upgrade elpio deploy/helm/elpio -n elpio-system --reuse-values --set engine=knative --wait`
  (this one was not part of the trials below)

The requests also go to another entrance: the one of [the new engine](getting-started.md#4-send-the-first-request).
If a domain points to the former one, change its DNS record or your ingress.

Time without an answer, from the deletion to the first `200`, measured once in each direction with Elpio 0.3.5,
where `kubectl set env` changed the engine. It was one service with a small image already on the node, and a
script that did not wait between the commands:

| From | To | No answer for |
|---|---|---|
| KEDA | Knative | 22 seconds |
| Knative | KEDA | 54 seconds |

Count more with more services, larger images, or commands typed by hand.

### The engine was changed while services ran

They go on answering through the former engine, but are no longer ready, and their changes are not applied:

- from KEDA to Knative, `Ready` stays `False` with the reason `Progressing`;
- from Knative to KEDA, it is `False` with the reason `NameTaken`.

Either end the change: remove each of these services with `--cascade=foreground`, then deploy it again (tried from
Knative to KEDA). Or put the former engine back. From Knative back to KEDA, the services are ready again, but each one leaves an object of
Knative with its name, which does not serve. Remove it:

```bash
kubectl get ksvc -A -l app.kubernetes.io/managed-by=elpio
kubectl delete ksvc hello -n default
```

The service goes on answering through KEDA. This was tried once, with one service.
