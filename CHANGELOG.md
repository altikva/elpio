# Changelog

All notable changes to Elpio are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Fixed
- `ElpioTask`: a task on RabbitMQ or NATS that rests at zero, the default, starts when
  a message waits. KEDA was given the address of the dispatcher, where it needs a URL
  for RabbitMQ and the HTTP monitoring endpoint for NATS, so no dispatcher ever
  started. New optional fields for NATS: `broker.monitoringAddress`, `broker.stream`
  and `broker.account`.
- `ElpioTask`: broker credentials and TLS reach the dispatcher and KEDA.
  `broker.auth.secretName` and `broker.tls.caSecretName` name the Secrets, in the
  namespace of the task. The `*Env` fields named variables that nothing set.
- `ElpioTask` is `Ready` when its Secrets are complete, KEDA can watch the queue of a
  task that rests at zero, and the dispatcher stays up. It used to be `Ready` as soon
  as its objects were applied. The condition says what is missing.
- KEDA engine and `ElpioTask`: a change to the resource, or a restart of the operator,
  no longer sets the number of pods back to its minimum, zero by default, while they
  are at work.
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
- `elpio logs` shows the logs of a service on the Knative engine. It looked for a
  label the pods do not have, and printed nothing.
- Helm chart: `helm upgrade --reuse-values` from 0.1.0 no longer fails on the
  missing `spero` values.
- `ElpioService`: `externalSecrets` is written as `external-secrets.io/v1`. The
  `v1beta1` it used is no longer served since External Secrets Operator 0.17, so
  the secret was never created there. External Secrets Operator 0.16 or later is
  now required.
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

### Changed
- Relicensed under the Apache License 2.0 (`Apache-2.0`), replacing MIT for code and
  CC-BY-4.0 for docs. Releases up to and including 0.1.0 stay available under their
  original terms. Added a `NOTICE` file.

### Added
- Contributor License Agreement (`CLA.md`) and a `CONTRIBUTING.md` guide. New
  contributors sign through CLA Assistant on their first pull request.
- Initial project scaffold (Altikva open-source product, MIT + CC).
- `ElpioService` CRD (`elpio.io/v1alpha1`) with scale-to-zero defaults.
- Kubernetes operator (kopf) reconciling `ElpioService` onto a serving engine.
- Serving-engine strategy: **Knative** (default) and **KEDA**, behind one CRD.
- Portability seams: `StateStore`, `IdentityProvider` interfaces.
- `elpio` CLI: `install`, `deploy`, `services`, `operator`, `version`.
- `ElpioFunction` / `ElpioTask` stub CRDs (Phase 3).
- Unit tests (model + engine rendering) and a kind-based e2e harness stub.

[Unreleased]: https://github.com/altikva/elpio
