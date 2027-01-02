<div align="center">

<img src="docs/assets/marrow.svg" alt="Marrow" width="100%">

**Build Kubernetes operators in [Blood](https://github.com/anomalyco/blood). Test their behavior before they touch a cluster.**

[Install](#install-the-cronjob-operator) · [Quickstart](#quickstart) · [Verification](#verify-a-reconciler) · [Live operator](#run-the-cronjob-manager) · [Deploy](#deploy-to-kind) · [Benchmarks](#benchmarks) · [Packages](#packages) · [Docs](#documentation)

</div>

Marrow lets you run the same reconciler against an in-memory Kubernetes API and a live cluster. In a test, you can advance the clock, inject a write conflict, and check that a retry creates exactly one Job.

> [!WARNING]
> Marrow is pre-alpha and targets Blood `0.0.30`. Nobody has audited Blood’s TLS bindings. Managers therefore use libcurl by default. [Read what is not ready](#what-works-and-what-is-not-ready).

## What works and what is not ready

This list is about v0.6.0 ([release notes](docs/releases/v0.6.0.md)).

Works, and is tested on disposable kind clusters:

- Several controllers and resource types in one operator, under one lease.
- Two replicas with leader election: handover on shutdown and after a freeze, rolling updates, and a broken version that stalls its own rollout. [Details](docs/DEPLOYMENT.md#replicas-and-leader-election)
- Recovery without a restart by hand from rejected writes, dropped watches, rotated tokens and an unreachable API server.
- Admission webhooks over HTTPS with certificate reload, on Linux. [Details](docs/WEBHOOKS.md)
- CRD schemas, manifests and roles generated from your own code, and a proof that runs under that role.
- Metrics with the names and meanings of controller-runtime. [All of them](docs/METRICS.md)
- Ready-made types for 17 Kubernetes kinds, compared with the API definition of Kubernetes v1.38.0.

Not ready:

- The metrics have no HTTPS and no login yet. This is the next planned step. [Until then](docs/DEPLOYMENT.md#metrics)
- Blood is pre-1.0, so a compiler upgrade can break your code.
- The C code for webhook HTTPS is new. Nobody outside the project has audited it.
- Tested up to 5,000 CronJobs with 10,000 Jobs, against a fake API server. The longest soak test ran 15 minutes, so slow leaks and behavior over days are unknown.
- A proof covers one reconciler at a time, not how several work together.

## Install the CronJob operator

[Marrow v0.6.0](https://github.com/tinashe-mundangepfupfu/marrow/releases/tag/v0.6.0) runs on **Linux AMD64 and ARM64** nodes. One image name covers both, also in a cluster with both, without a node selector. Marrow is pre-alpha, so APIs change between releases. You can install it without a Blood compiler or registry login. For ARM64 before v0.5.0, [build locally with kind](#deploy-to-kind).

Check your target with `kubectl config current-context`, then choose **one** method. Both install the cluster-wide `cronjobs.batch.example.io` CRD and a controller that watches only the `marrow-system` namespace. Restrict write access to these custom resources because they can launch Jobs.

### Helm

```sh
helm upgrade --install marrow-cronjob \
  oci://ghcr.io/tinashe-mundangepfupfu/charts/marrow-cronjob \
  --version 0.6.0 \
  --namespace marrow-system --create-namespace \
  --wait --timeout 3m
```

### kubectl

```sh
kubectl apply -f https://github.com/tinashe-mundangepfupfu/marrow/releases/download/v0.6.0/install.yaml
```

### Verify the installation

```sh
kubectl -n marrow-system rollout status deployment/marrow-cronjob --timeout=3m
```

[Helm values and CRD upgrades](charts/marrow-cronjob/README.md) · [Sample CronJob](https://github.com/tinashe-mundangepfupfu/marrow/blob/v0.6.0/config/samples/cronjob.yaml) · [Deployment guide](docs/DEPLOYMENT.md)

## Quickstart

### Prerequisites
- [Blood `0.0.30`](https://github.com/anomalyco/blood/releases) (`blood --version`)
- Clang 16+ on x86-64 or Clang 18+ (Apple Clang 17+) on ARM64 and libcurl development headers (on Ubuntu, install `clang libcurl4-openssl-dev`)
- OpenSSL 3 development headers to build the webhook server, Linux only (`libssl-dev`)
- Python 3 and the OpenSSL command-line tools for the loopback mTLS tests (on Ubuntu, install `python3 openssl`)

### Build the CLI

```sh
# Restore locked dependencies on a fresh checkout
blood pkg fetch

blood build marrow.cli.main -o ./marrow
./marrow doctor

# Run the CronJob example with a simulated clock
./marrow verify --target examples/cronjob
```

<details>
<summary>Run the full workspace checks and all nine deterministic VM suites</summary>

```sh
# Type-check, lint, and run tests across all 17 workspace packages
blood check
blood lint
blood test

# Run deterministic virtual-time fiber tests (zero real sleeps)
blood test --engine vm pkg/core
blood test --engine vm pkg/schema
blood test --engine vm pkg/kube
blood test --engine vm pkg/k8s
blood test --engine vm pkg/cron
blood test --engine vm pkg/ctrl
blood test --engine vm pkg/verify
blood test --engine vm pkg/webhook
blood test --engine vm examples/cronjob
```

</details>

### Scaffold an operator

Run these commands from the repository root in Bash or Zsh:

```sh
export MARROW="$PWD" PATH="$PWD:$PATH"
marrow init --domain example.io --name my-operator --dir ../my-operator
cd ../my-operator
marrow create api --group apps --version v1 --kind Widget
```

Then follow `README.md` in the new project. It has every command up to a running operator on kind, in the order that works: copy the framework packages, `blood pkg lock`, `marrow gen manifests`, `marrow verify`, build the image, deploy. The manifests come from your own code, so they can only be generated after the packages are in place.

The new `Widget` keeps the `message` of its spec in a ConfigMap that it owns. Its role, a proof under that role and a unit test come with it. Run `marrow create api` again with another `--kind` to add an API: it gets its own controller in the same manager and its own CRD, and its rights join the shared role.

`marrow create webhook --group apps --version v1 --kind Widget --defaulting --validating` adds admission webhooks. [Serve them over HTTPS](docs/WEBHOOKS.md).

## Verify a reconciler

The [CronJob test](examples/cronjob/cronjob_tests.blood) runs the controller through five minutes of virtual time after injected faults stop. Here is a shorter version with a single schedule.

```blood
test "CronJobReconciler checks all five invariants" {
    let initial = std.json.encode(CronJob.new("default", "demo", "*/5 * * * *"))
    let spec = marrow.verify.ModelSpec.new(
        "cronjob-controller",
        marrow.kube.Resource.gvr<CronJob>(),
        marrow.core.NamespacedName.new("default", "demo"),
        initial,
    )
        .with_child_gvr(marrow.kube.Resource.gvr<marrow.k8s.Job>())
        .with_required_use(marrow.kube.Resource.gvr<marrow.k8s.Job>(), .Create)
        .with_role(rbac_spec().rules)
        .with_watches(cronjob_controller().watched())

    let cfg = marrow.verify.Config.quick()
        .with_trials(10u64)
        .with_max_steps(8u64)
        .with_periodic_horizon(std.time.seconds(300))
        .with_invariants(marrow.verify.InvariantSuite.all())

    provide { marrow.verify.Runtime, CronJobReconciler } {
        marrow.verify.verify_model<CronJob>(spec, cfg).assert_proved()
    }
}
```

A failed reconcile is requeued with backoff and logged, whatever the error. Return `Error.permanent` when a retry cannot help. The harness never sends an extra event after an injected fault, so a controller that drops a key fails verification.

The [verification harness](pkg/verify) checks idempotency, convergence, finalizer termination, orphaned children and conflict safety within the configured bounds. When a check fails, it shrinks the sequence of events and returns a replay token (`mv1_…`).

- `with_role` runs the proof under the operator's own role. A call that the role does not allow fails the proof, which names the verb and the resource. `verdict.unused_rights()` lists what the role allows and the proof never used.
- `with_watches` fails a proof whose role does not let the operator list and watch everything that its controller watches. The proof does not check the lease rights.
- `with_object` puts an object into the cluster before the operator starts, such as a Secret that your resource refers to.
- `with_required_use` fails a proof that never made that call. Without it, a proof still fails when the operator never wrote to its child type.

A proof covers the situations it explored, not every possible one.

## Describe what a controller watches

A `ControllerSpec` names the primary type and everything else whose changes matter. `run_manager` runs one controller for each entry of a list. They share one process, one lease, and one watch for each resource and namespace.

```blood
priv enum Part { Sites, Databases }

pub fn site_controller() -> marrow.ctrl.ControllerSpec<Site> {
    marrow.ctrl.ControllerSpec.new<Site>("site")
        .owns(marrow.ctrl.kind<marrow.k8s.Deployment>())
        .owns(marrow.ctrl.kind<marrow.k8s.Service>())
        .references(marrow.ctrl.kind<marrow.k8s.Secret>(), { site =>
            [marrow.core.NamespacedName.new(site.metadata.ns, site.spec.secret_name)]
        })
}

marrow.ctrl.http.run_manager(runtime, [Part.Sites, Part.Databases]) { part, slot =>
    match part {
        .Sites => provide { SiteReconciler } { slot.run(site_controller()) }
        .Databases => provide { DatabaseReconciler } { slot.run(database_controller()) }
    }
}?
```

- `owns` reconciles the object that is the controller owner of the changed one.
- `references` reconciles every object that names the changed one.
- `maps` takes a function from the changed object to the keys to reconcile.

The `match` must cover every `Part`, and each branch must run its controller, or the program does not compile. A `Part` that is missing from the list does compile. When one controller or watch fails for good, all controllers finish their work and the process ends with that error.

## Use the Kubernetes types

`marrow.k8s` has complete types for ConfigMap, CronJob, DaemonSet, Deployment, HorizontalPodAutoscaler, Ingress, Job, NetworkPolicy, PersistentVolumeClaim, Pod, PodDisruptionBudget, Role, RoleBinding, Secret, Service, ServiceAccount and StatefulSet. A script generates them from the Kubernetes API definition. Use your own type for other kinds: it needs `std.Json` and `marrow.kube.Resource`.

## Change an object

Use `marrow.kube.modify<T>`. It reads the object, passes it to your function and sends only the fields you changed. Fields that your type does not declare stay as they are.

```blood
let job = marrow.kube.modify<marrow.k8s.Job>(ns, name) { job =>
    let next = job.clone()
    next.metadata.labels.set("team", "billing")
    next
}?
```

- If someone else changed the object in the meantime, the call fails with a conflict and changes nothing. Return the error from your reconciler, which then runs again.
- Items of a changed list keep their undeclared fields too. Marrow follows items by `name` when each has its own, otherwise by content and place. When it is unclear which stored item a new one is and a field could get lost, the call fails before it writes and names the field. Declare the field, or add and remove items in separate calls. Renaming an item counts as removing one and adding another.
- An item without a name that you replace at its place counts as edited, so it keeps the undeclared fields of the old one.
- The role needs `get` and `patch`.
- Change the status with `patch_status<T>`.

`marrow.kube.create_or_modify<T>` does the same for an object that may not exist yet, such as a child of the object you reconcile. It also needs `create`.

`marrow.kube.replace<T>` stores exactly the object you pass and deletes every field that your type does not declare.

## Run the CronJob manager

Build the manager and use a kubeconfig whose current context targets the intended cluster. The operator requires its CRD and RBAC permissions and can create Jobs.

```sh
blood build examples.cronjob.manager.main -o /tmp/marrow-cronjob-manager
/tmp/marrow-cronjob-manager --ns default
```

The manager uses libcurl for HTTPS. `--blood-tls` selects Blood's HTTP client with [AWS-LC](https://github.com/aws/aws-lc) instead, linked into the binary. It speaks TLS 1.3 only, and refuses a kubeconfig with a client certificate or `insecure-skip-tls-verify`. AWS-LC is widely used, but Blood's binding to it is new and unaudited. `--ffi-tls` keeps libcurl. Both flags make the manager refuse a server without HTTPS, so leave them out with `kubectl proxy`. Omit `--server` to retain kubeconfig credentials and CA settings. The manager requests 60-second watches. Idle reads yield every second so the informer can check cancellation without reopening a watch. The native driver times out after 90 seconds without data.

Active CronJobs requeue at their next scheduled UTC tick. Suspended CronJobs wait for changes. Periodic resync is off by default. Use `--resync-secs 2` to opt into the previous two-second resync. Two objects are reconciled at the same time (`--concurrency`), each for at most 30 seconds (`--reconcile-timeout-secs`). With `--leader-elect`, several managers can run and one works.

The metrics endpoint uses the names and meanings of controller-runtime for reconciles, work queues, API requests, leadership and the process, so dashboards and alerts for Kubebuilder operators work without a change. [All metrics and example alerts](docs/METRICS.md)

## Deploy to kind

With the [build prerequisites](#prerequisites), Docker, kind, kubectl, Helm and GNU Make installed, run the reference operator in disposable clusters.

```sh
blood pkg fetch
make test-e2e IMG=marrow-cronjob:dev
```

This builds the Linux image, loads it directly into kind and checks the Kustomize installer, the Helm chart and the admission webhooks, each in its own cluster that it deletes afterwards. Allow about 25 minutes. No registry login is needed.

[Deploy to an existing cluster](docs/DEPLOYMENT.md) · [Helm values](charts/marrow-cronjob) · [Package your own controller](docs/SCAFFOLD_DEPLOYMENT.md)

## Benchmarks

The same CronJob operator, written with Marrow and with Kubebuilder, on one kind cluster: 1,000 CronJobs with 2 Jobs each, a limit of 0.5 CPU, 2 reconciles at a time. Medians of three runs on 31 December 2026. Bold marks a clear difference.

| | Marrow | Kubebuilder |
|:--|--:|--:|
| Start until all 1,000 are Ready | **2.0 s** | 2.3 s |
| Peak memory of the process, at 400 changes per second | **30 MiB** | 60 MiB |
| CPU time per 1,000 changes, at 400 per second | **0.54 s** | 0.63 s |
| CPU time per 1,000 changes, at 50 per second | 0.83 s | 0.85 s |
| 99% of the changes are live after, at 400 per second | 28 ms | 29 ms |
| Idle: CPU, in thousandths of one | 16 | **3** |
| Idle: API requests per minute | 60 | **30** |
| Image to download, for ARM64 | **9.6 MB** | 10.8 MB |

Both kept up with every rate, so this shows no upper limit. The Kubebuilder operator is tuned: its cache drops `managedFields`, and its own status updates do not reconcile an object again.

Since that run, Marrow does less when idle. Measured again on 1 January 2027, with one replica as in the table, it makes 30 API requests per minute and uses 2.2 thousandths of a CPU. Kubebuilder used 2.4 that day. That was one run of 50 seconds each.

[Interactive report with Grafana screenshots](docs/benchmark-report.html), drawn by Blood; download it and open it in a browser · [All results](bench/RESULTS.md) · [How it is measured, what it does not show, and how to run it](bench/README.md)

## Packages

Nine packages declare `caps: []`. They isolate the domain logic from the eight host adapters and binaries that provide network, filesystem and process access.

| Capability-free packages | What they do |
|---|---|
| [Core](pkg/core) · [Schema](pkg/schema) | Define Kubernetes metadata, conditions, OpenAPI schemas, CRDs and RBAC. |
| [Kubernetes API](pkg/kube) | Supply typed resources, in-memory and live APIs, scripted transport and fault injection. |
| [Kubernetes types](pkg/k8s) | Define 17 built-in kinds, from ConfigMap to StatefulSet. |
| [Controller](pkg/ctrl) | Manage queues, informer caches, rate limits, retries, status patches, finalizers and leader election. |
| [Verification](pkg/verify) · [Webhooks](pkg/webhook) | Check reconciler invariants and validate admission requests against the same schema used for the CRD. |
| [Cron](pkg/cron) · [CronJob example](examples/cronjob) | Parse schedules without heap allocations and implement concurrency policies and job history limits. |

| Host adapters and binaries | What they do |
|---|---|
| [HTTP](pkg/kube_http) · [Native TLS](pkg/kube_ffitls) | Discover cluster settings and stream watches over Blood HTTP or libcurl. |
| [Operator runtime](pkg/ctrl_http) · [Webhook routes](pkg/webhook_http) · [Webhook HTTPS](pkg/webhook_tls) | Serve health probes, Prometheus metrics and webhook routes, the last over HTTPS with OpenSSL. |
| [Marrow CLI](cmd/marrow) · [CronJob manager](examples/cronjob_manager) · [CronJob webhooks](examples/cronjob_webhook) | Scaffold projects, check manifest drift, run verification and start the reference operator and its webhook server. |

## Documentation

- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — Install, replicas, metrics, memory and releases
- [`docs/SCHEMAS.md`](docs/SCHEMAS.md) — CRD schemas from Blood types, and how they compare with Kubebuilder's markers
- [`docs/METRICS.md`](docs/METRICS.md) — Every metric, compared with controller-runtime, and example alerts
- [`docs/WEBHOOKS.md`](docs/WEBHOOKS.md) — Admission webhooks over HTTPS
- [`PLAN.md`](PLAN.md) — Architecture vision and 6-phase roadmap
- [`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md) — Product Requirements, DX Charter, Toolchain Evolution Policy, and Blood Pre-1.0 Debt Register
- [`docs/PHASE2_REQUIREMENTS.md`](docs/PHASE2_REQUIREMENTS.md) · [`docs/PHASE3_REQUIREMENTS.md`](docs/PHASE3_REQUIREMENTS.md) · [`docs/PHASE4_6_REQUIREMENTS.md`](docs/PHASE4_6_REQUIREMENTS.md) — Detailed phase specs and acceptance criteria
- [`docs/UPGRADING_BLOOD.md`](docs/UPGRADING_BLOOD.md) — Repeatable Blood toolchain upgrade playbook
- [Blood upstream feedback](docs/BLOOD_UPSTREAM_FEEDBACK.md) — Reproductions, submitted issues and version checks
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — Development workflow, invariants, and PR checklist

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
