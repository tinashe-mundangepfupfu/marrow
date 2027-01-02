# Deploy the Marrow CronJob operator

This pre-alpha example manages `batch.example.io/v1` CronJobs. It creates native Jobs, so grant permission to edit these custom resources only to people trusted to run workloads. Use a dedicated namespace and one installation per namespace. The operator uses libcurl over HTTPS and follows rotated service account tokens. Restrict access to the internal metrics Service on 8081.

## Try it locally

Use Blood 0.0.30, Clang 16+ on x86-64 or Clang 18+ (Apple Clang 17+) on ARM64, libcurl headers, Python 3, GNU Make, Docker with BuildKit, kubectl with Kustomize, kind and Helm. See the [build instructions](../README.md#quickstart). Run commands from the repository root.

```sh
blood pkg fetch
make test-e2e IMG=marrow-cronjob:dev
```

This loads the locally built image into three disposable clusters, one after another, using isolated kubeconfigs. `scripts/e2e-kind.sh installer|helm|webhook` runs one of them. The first two check probes, metrics, access, real Jobs, leader handover, an API server outage, a rolling update, a broken version and uninstall. The third checks the admission webhooks. Allow about 25 minutes. No registry login is needed.

## Keep a development cluster

```sh
kind create cluster --name marrow-dev
export CONTEXT=kind-marrow-dev
export IMG=marrow-cronjob:dev
make docker-build
kind load docker-image "$IMG" --name marrow-dev
make deploy
kubectl --context "$CONTEXT" -n marrow-system apply -f config/samples/cronjob.yaml
kubectl --context "$CONTEXT" -n marrow-system get cronjobs.batch.example.io,jobs.batch
```

The sample pulls BusyBox and runs every minute. Use a fresh tag for each image rebuild to avoid a cached image. The [Helm instructions](../charts/marrow-cronjob/README.md) provide an alternative to `make deploy`. Avoid installing both in the same namespace.

```sh
kubectl --context "$CONTEXT" -n marrow-system delete cronjobs.batch.example.io hello
make undeploy
```

Remove custom resources while their manager can still process finalizers. Undeploy preserves the CRD, custom resources and namespace. Only when the entire local cluster is disposable, remove it with `kind delete cluster --name marrow-dev`. Deleting the CRD directly would destroy these resources across all namespaces.

## Failures

Each failed reconcile is written to the container log with its key and the API server's message, then retried with exponential backoff up to about 17 minutes. `controller_runtime_reconcile_errors_total` counts them. A cleared quota, permission or conflict needs no restart. The delay starts at 5 ms and doubles with each failure of the same object, so after an outage it can take about as long as the outage lasted until everything is retried. In the first minute each failing object is retried about 14 times and writes roughly 2.4 kB of log. `RateLimiterConfig` can also limit the retries of all objects together. That is off, because it keeps a large backlog waiting for minutes, and its objects in memory.

One reconcile may take 30 seconds (`--reconcile-timeout-secs`, which a request that gets no answer can overrun until its own limit of 30 seconds) and two run at the same time (`--concurrency`).

A request that gets no answer also delays the shutdown, by up to 30 seconds. Set `terminationGracePeriodSeconds` above that if a reconcile must never be cut off.

An answer of the API server may have 64 MiB. The manager loads 500 objects at a time, so a watched type whose objects average more than about 130 kB never finishes loading. The log then says `the answer is larger than 64 MiB`. Watch fewer of them, by namespace or label.

## Replicas and leader election

The manifests run two replicas with `--leader-elect`. One leads and does the work. The other has its data loaded and stands by.

- **Ready** means that a replica has loaded its data and can take over. It does not mean that it leads. Readiness stays true through a later API outage. Look at `leader_election_master_status` to find the leader.
- **Handover.** A leader that is stopped finishes its work, for at most 25 seconds, and releases the lease. The next one takes over within a few seconds. After a crash it takes about 15 seconds, the lease duration.
- **API outage.** A leader that cannot renew its lease for 10 seconds stops leading and ends its process, and Kubernetes restarts the container. When the API server gives no answer at all, the process can take 30 seconds longer to end. A write that was already on its way can still be applied then, after another replica has taken over. The standby keeps running. Expect one restart of the leader for each longer outage.
- **Rolling update.** New replicas start before old ones stop. A version that cannot read the API never becomes ready, so its rollout stalls while the old replicas keep working.
- **One replica** works too, with `replicaCount=1` in the chart. It still uses the lease, and the chart then leaves out the PodDisruptionBudget, which would block node drains. With Kustomize, remove the budget yourself.

The lease is in the namespace given with `--ns`. An operator that watches several namespaces (`--ns a,b`) or all of them keeps it in the namespace of its own pod. Set `--leader-elect-namespace` for another one. To change it on a running operator, scale to zero first: replicas that use different namespaces do not see each other's lease, so two could lead.

## Metrics

`/metrics` on port 8081 has the metrics of controller-runtime under the same names, so dashboards and alerts for Kubebuilder operators work. [METRICS.md](METRICS.md) lists them all, with the differences and example alerts. Scrape each pod, not the Service, which answers for a random replica.

**HTTPS and login for the metrics are still outstanding.** Whoever can reach port 8081 can read them, so restrict access to it, for example with a NetworkPolicy.

| Metric | Watch for |
|---|---|
| `leader_election_master_status` | 1 on the leader, 0 on a standby. Alert when no pod, or more than one, reports 1 |
| `marrow_informer_last_contact_age_seconds` | Time since the API server last answered. Alert above 180 |
| `controller_runtime_reconcile_errors_total` | Failed reconciles. Alert when it keeps rising |
| `controller_runtime_terminal_reconcile_errors_total` | Failures that are not retried. Someone has to act |
| `workqueue_depth` | Objects that wait. Alert when it does not come down |

An active CronJob ends its reconciles with the result `requeue_after`, not `success`.

## Memory

Every replica holds all CronJobs and Jobs of its namespace, the standby included. The request is 64Mi and the limit 512Mi. Measured peaks with `scripts/load/run.py scale`, which uses small objects and a fake API server:

| CronJobs / Jobs | Linux ARM64 | macOS ARM64 |
|---|--:|--:|
| 500 / 1,000 | 28 MB | 22 MB |
| 2,000 / 4,000 | 44 MB | 49 MB |
| 5,000 / 10,000 | 83 MB | 122 MB |

Larger objects need more. Nothing above 5,000 CronJobs has been tested.

Objects with a free-form field need much more than their size. An operator took about 50 MiB for each object of 1 MB that held hundreds of thousands of small values, and nine of them exceeded the limit of 512Mi. Limit who may create such objects, limit the size in the schema, or raise the memory limit.

## Webhooks

Admission webhooks are optional and off by default. They run as a separate Deployment. See [WEBHOOKS.md](WEBHOOKS.md).

## Iterate and distribute

- Run `make install CONTEXT=kind-marrow-dev` for just the CRD. Run `make run CONTEXT=kind-marrow-dev NAMESPACE=default` for a host process using your credentials. Use a supported kubeconfig and stop any other manager watching that namespace.
- Edit the Blood schema and permissions in [types.blood](../examples/cronjob/types.blood), or the pod in [config/base](../config/base). Run `make manifests` and review the diff including the generated Helm templates. Use `scripts/manifests.sh --check` with an up-to-date bin/manager to detect drift.
- Preview with `kubectl kustomize config/default` or `kubectl kustomize config/local`. The latter uses the local dev image. The installer targets marrow-system. Helm watches the release namespace.
- For a registry you control, set `IMG` to an explicit repository and new tag. Run `make docker-build`, then `make docker-push` after authenticating. Local builds target the Docker host architecture. [Images for both architectures](SCAFFOLD_DEPLOYMENT.md#images-for-amd64-and-arm64) need another command.
- Run `make bundle IMG="$IMG"` to generate dist/install.yaml and `make helm` for the chart archive. The bundle accepts a tag or digest. Pass your image separately through [Helm values](../charts/marrow-cronjob/README.md#values). Consumers can apply the reviewed bundle with `kubectl --context "$CONTEXT" apply -f dist/install.yaml` without Blood.
- [Scaffold your own project](SCAFFOLD_DEPLOYMENT.md) after wiring its controller.

## Release and GitOps

The following registry references are release targets. Check package availability before using them. The [release workflow](../.github/workflows/release.yml) validates a protected annotated version tag against a reviewed merge at the tip of main, signed by GitHub, and passing CI. The tag itself may be unsigned. Follow the [release integrity checks](../CONTRIBUTING.md#ci-and-release-integrity) before tagging. Only the last job, which publishes, has the signing token and may write releases. The jobs that build may write packages, and the jobs that test may only read the repository.

The workflow builds one image for Linux AMD64 and one for ARM64, each on a runner of that architecture, and pushes them with provenance and SBOM by digest only. On both architectures it then pulls that digest and runs all kind scenarios with it. Only when both pass does it join the two images in one index, sign the index and each image, tag the version, push and sign the OCI Helm chart and stage a draft marked as a pre-release. When a test fails on one architecture, the registry holds untagged images and no new version. [Every step and what it protects](../CONTRIBUTING.md#the-release-chain)

A failed run can be repeated from the Actions page as long as main has not moved and no draft exists. **Re-run failed jobs** continues with the images that already passed. **Re-run all jobs** builds and tests new ones. Delete an unpublished draft before you repeat a run.

The version names the index, and each node pulls the image of its own architecture. The chart, `install.yaml` and `webhook.yaml` therefore need no node selector in a cluster with AMD64 and ARM64 nodes. Before announcing a release, review the draft, confirm the package visibility allows anonymous pulls, verify the checksums and test an install on a fresh cluster. Verify the signed checksum bundle from the downloaded assets directory:

```sh
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity https://github.com/tinashe-mundangepfupfu/marrow/.github/workflows/release.yml@refs/tags/v0.6.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS   # checks the files you downloaded
helm upgrade --install marrow-cronjob oci://ghcr.io/tinashe-mundangepfupfu/charts/marrow-cronjob \
  --version 0.6.0 --namespace marrow-system --create-namespace --kube-context "$CONTEXT" --wait
```

From v0.5.0 on, check the image with its version or with the digest from `oci-digests.txt`. Its first line is the index, then come the AMD64 image, the ARM64 image and the chart. The signature of the index also covers the SBOM and provenance of both images, because the index names them by digest.

```sh
IMAGE=ghcr.io/tinashe-mundangepfupfu/marrow-cronjob
cosign verify "$IMAGE:0.6.0" --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/tinashe-mundangepfupfu/marrow/.github/workflows/release.yml@refs/tags/v0.6.0
docker buildx imagetools inspect "$IMAGE:0.6.0"   # lists linux/amd64, linux/arm64 and an attestation for each
```

Choose one deployment owner. [Flux](../config/gitops/flux.yaml) uses an OCIRepository and HelmRelease. [Argo CD](../config/gitops/argocd.yaml) requires the GHCR chart repository configured for Helm OCI, an existing CRD installed separately with `make install`, and a manual sync. Both examples pin the chart version. Review CRD changes separately on upgrade.
