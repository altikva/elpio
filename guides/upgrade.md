# Upgrade Elpio, and go back

Read the [CHANGELOG](../CHANGELOG.md) of each version between yours and the new one: a version that asks for
something says so under "Upgrading from".

## With `elpio install`

Install the new version of the command line, then:

```bash
elpio install
kubectl -n elpio-system rollout status deployment/elpio-operator --timeout=180s
```

**Up to 0.3.5, the command sets the engine back to Knative.** With the KEDA engine, the services go on
answering, but their changes are no longer applied, while they are still shown as ready. Put the engine back
after each `elpio install`; the changes that were waiting are then applied:

```bash
kubectl set env -n elpio-system deployment/elpio-operator ELPIO_ENGINE=keda
```

From 0.3.6 the command keeps the engine that is in place, and says which one it is.

`elpio install` does not touch the admission webhook. If you installed it from `deploy/webhook/webhook.yaml`,
that file has an empty list of allowed registries, which lets every image in: write your own list in the new
file **before** you apply it.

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

**From 0.3.3, 0.3.4 or 0.3.5 to 0.3.2 or earlier, Helm 4 refuses the rollback**, with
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
0.3.5 to 0.3.2.

## Changing the engine

`elpio install --engine keda`, or `--engine knative`, changes the engine of the operator, for all the
services. The engine has to be installed in the cluster first.
