# Uninstall Elpio

**The order matters: the services first, while the operator still runs, then the definitions (CRDs), then
the operator.** Each `ElpioService` has a finalizer that only the operator removes. Without the operator, the
deletion of the services, and of the CRDs that hold them, waits for ever.

**Deleting the CRDs deletes every service, function, task and tenant of the cluster**, with what they made:
the pods stop, the domains no longer answer, and the namespace that a tenant made goes with all it holds.
Look at what is there first:

```bash
kubectl get elpioservices,elpiofunctions,elpiotasks,elpiotenants -A
```

## Installed with `elpio install`

With a clone at the tag of your version (`elpio version`):

```bash
git clone --depth 1 --branch v0.3.6 https://github.com/altikva/elpio elpio-clone
kubectl delete -f elpio-clone/deploy/crds
kubectl delete -f elpio-clone/deploy/operator
```

Wait for the first `kubectl delete` to end before the second. Nothing of Elpio is left after that but the
Secrets of the certificates, below.

## Installed with Helm

Helm removes neither the CRDs nor the namespace. Delete the CRDs first, while the operator runs:

```bash
kubectl delete crd elpioservices.elpio.io elpiofunctions.elpio.io elpiotasks.elpio.io elpiotenants.elpio.io
helm uninstall elpio -n elpio-system
kubectl delete namespace elpio-system
```

The last command removes the Secret `elpio-webhook-tls` too. Look first at what else you put in that
namespace.

## The Secrets of the certificates

cert-manager keeps the Secret of a certificate when the service goes, so that a service that comes back does
not ask for a new certificate. With the Knative engine it is named `<service>-tls`:

```bash
kubectl delete secret hello-tls -n default
```

## The deletion waits and does not end

The operator went first. Put it back, for the deletion to end, then remove it:

```bash
elpio install                      # or the helm install that you used
```

It ends the deletions that wait. With `elpio install`, give the engine that you had: `--engine keda` if it
was KEDA.

## The engine

Knative, KEDA and cert-manager are not part of Elpio, and other applications can use them. Remove them with
the tool that installed them, after Elpio.
