# Deploy the Marrow CronJob operator

This pre-alpha example manages `batch.example.io/v1` CronJobs. It creates native Jobs, so grant permission to edit these custom resources only to people trusted to run workloads. Use a dedicated namespace and one controller per namespace. The operator reads its mounted service account token and CA at startup and uses libcurl over HTTPS. Restart the pod if credentials expire. Restrict access to the internal metrics Service on 8081.

## Try it locally

Use Blood 0.0.23, Clang 16+, libcurl headers, Python 3, GNU Make, Docker with BuildKit, kubectl with Kustomize, kind and Helm. See the [build instructions](../README.md#quickstart). Run commands from the repository root.

```sh
blood pkg fetch
make test-e2e IMG=marrow-cronjob:dev
```

This loads the locally built image in two disposable clusters using isolated kubeconfigs. It applies the installer twice in one cluster. In the other it installs and upgrades the packaged Helm chart. Each run checks probes, metrics, access boundaries, validation and a real Job at the next UTC minute, then tests uninstall and removes its cluster. Allow several minutes. No registry login is needed.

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

## Failures and leader election

Each failed reconcile is written to the container log with its key and the API server's message, then retried with exponential backoff up to about 17 minutes. `marrow_reconcile_total{result="error"}` counts them. A cleared quota, permission or conflict needs no restart.

The manifests run one replica without leader election. To enable it, add `--leader-elect` and grant `get`, `create` and `update` on `leases` in `coordination.k8s.io`. A candidate waits for one full lease duration, 15 seconds by default, after it last saw the lease change. Standby replicas report not ready, so do not wait for a rollout of more than one replica.

## Iterate and distribute

- Run `make install CONTEXT=kind-marrow-dev` for just the CRD. Run `make run CONTEXT=kind-marrow-dev NAMESPACE=default` for a host process using your credentials. Use a supported kubeconfig and stop any other manager watching that namespace.
- Edit the Blood schema and permissions in [types.blood](../examples/cronjob/types.blood), or the pod in [config/base](../config/base). Run `make manifests` and review the diff including the generated Helm templates. Use `scripts/manifests.sh --check` with an up-to-date bin/manager to detect drift.
- Preview with `kubectl kustomize config/default` or `kubectl kustomize config/local`. The latter uses the local dev image. The installer targets marrow-system. Helm watches the release namespace.
- For a registry you control, set `IMG` to an explicit repository and new tag. Run `make docker-build`, then `make docker-push` after authenticating. Local builds target the Docker host architecture.
- Run `make bundle IMG="$IMG"` to generate dist/install.yaml and `make helm` for the chart archive. The bundle accepts a tag or digest. Pass your image separately through [Helm values](../charts/marrow-cronjob/README.md#values). Consumers can apply the reviewed bundle with `kubectl --context "$CONTEXT" apply -f dist/install.yaml` without Blood.
- [Scaffold your own project](SCAFFOLD_DEPLOYMENT.md) after wiring its controller.

## Release and GitOps

The following registry references are release targets. Check package availability before using them. The [release workflow](../.github/workflows/release.yml) validates a protected annotated version tag against a reviewed merge at the tip of main and passing CI. Follow [release integrity checks](../CONTRIBUTING.md#ci-and-release-integrity) before tagging. The CI job needs package write permission, a signing OIDC token and release write permission only for publication.

The workflow publishes Linux AMD64 images with provenance and SBOM, pushes an OCI Helm chart, signs both digests with Cosign and stages a draft release. ARM64 is only for local builds. The release job pulls the signed chart and AMD64 image back from GHCR and tests them in kind before drafting. Before announcing it, review the draft, confirm the package visibility allows anonymous pulls, verify the checksums and test an install on a fresh cluster. Verify the signed checksum bundle from the downloaded assets directory:

```sh
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity https://github.com/tinashe-mundangepfupfu/marrow/.github/workflows/release.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
sha256sum -c SHA256SUMS
helm upgrade --install marrow-cronjob oci://ghcr.io/tinashe-mundangepfupfu/charts/marrow-cronjob \
  --version 0.3.0 --namespace marrow-system --create-namespace --kube-context "$CONTEXT" --wait
```

Choose one deployment owner. [Flux](../config/gitops/flux.yaml) uses an OCIRepository and HelmRelease. [Argo CD](../config/gitops/argocd.yaml) requires the GHCR chart repository configured for Helm OCI, an existing CRD installed separately with `make install`, and a manual sync. Both examples pin the chart version. Review CRD changes separately on upgrade.

The v0.3.0 recovery run uses the protected main workflow identity above and checks out the original tagged source at `ce06ff6`. Normal tag pushes use `refs/tags/vX.Y.Z` in the identity. Manual dispatch is reserved for v0.3.0 recovery.
