# Uninstall Elpio

**Deleting the CRDs of Elpio deletes every Elpio service of the cluster**, and every function, task and
tenant, with what they made. The pods stop, the domains no longer answer, and the namespace that a tenant made
goes with all it holds. Look at what is there first:

```bash
kubectl get elpioservices,elpiofunctions,elpiotasks,elpiotenants -A
```

**Keep the order: the services, then the CRDs, then the operator.** If the CRDs or the operator go before the
services, the deletion can wait for ever: only the operator ends the deletion of a service. Up to 0.3.6, it no
longer can once the CRDs are being deleted.

## 1. The services, with what they made

```bash
kubectl delete elpiofunctions,elpioservices,elpiotasks,elpiotenants --all -A --cascade=foreground
```

The command names each service that it deletes, and ends when their objects are gone too: about 30 seconds with
Knative, one second with KEDA. **Keep `--cascade=foreground`.** Without it, in one trial out of three, a Knative
service went on running after everything else was gone.

## 2. The CRDs, then the operator

Installed with `elpio install`, from a clone at the tag of your version (`elpio version`):

```bash
git clone --depth 1 --branch v0.3.6 https://github.com/altikva/elpio elpio-clone
kubectl delete -f elpio-clone/deploy/crds
kubectl delete -f elpio-clone/deploy/operator
```

Installed with Helm, which removes neither the CRDs nor the namespace:

```bash
kubectl delete crd elpioservices.elpio.io elpiofunctions.elpio.io elpiotasks.elpio.io elpiotenants.elpio.io
helm uninstall elpio -n elpio-system
kubectl delete namespace elpio-system
```

The last command removes the Secret `elpio-webhook-tls` too. Look first at what else you put in that
namespace.

Each command ends by itself in a few seconds. Check that nothing is left; this must print nothing:

```bash
kubectl get crd,namespace,clusterrole,clusterrolebinding,mutatingwebhookconfiguration -o name | grep elpio
```

## The Secrets of the certificates

cert-manager keeps the Secret of a certificate when the service goes, so that a service that comes back does
not ask for a new certificate. With the Knative engine it is named `<service>-tls`:

```bash
kubectl delete secret hello-tls -n default
```

## The deletion of the CRDs does not end

The CRDs or the operator went before the services. After 0.3.6, the operator ends this deletion by itself, in less
than a minute: if it is gone, put it back. Up to 0.3.6, putting it back does not help. In another terminal, list
the services that wait:

```bash
kubectl get elpioservices -A
```

Then, for each one, remove by hand the mark that the operator would have removed:

```bash
kubectl patch elpioservice.elpio.io hello -n default --type merge -p '{"metadata":{"finalizers":null}}'
```

It answers `patched`, and the deletion of the CRDs ends. Functions and tasks carry the same mark: do the same for
them. Then delete the operator, if it is still there.

## A Knative service is still there

It can happen when the services were deleted without `--cascade=foreground`. Find what Elpio made:

```bash
kubectl get ksvc -A -l app.kubernetes.io/managed-by=elpio
```

Once Elpio is uninstalled, whatever this lists has no owner any more:

```bash
kubectl delete ksvc -A -l app.kubernetes.io/managed-by=elpio
```

## The engine

Knative, KEDA and cert-manager are not part of Elpio, and other applications can use them. Remove them with
the tool that installed them, after Elpio.

## What was tried

On new kind clusters, with **Elpio 0.3.5** and one or two services. The clone was at the tag `v0.3.5`: `v0.3.6` did
not exist yet. Functions, tasks and tenants were not part of these trials.

| | Knative | KEDA |
|---|---|---|
| The order of this page, with `elpio install` | 3 times, nothing left | once, nothing left |
| The order of this page, with Helm | once, nothing left of Elpio | not tried |
| The way out, when the deletion of the CRDs does not end | twice, nothing left | once, nothing left |
| A Knative service left alone, found and deleted | once | |
