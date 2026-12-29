# Marrow CronJob manager

This chart runs a pre-alpha controller for `batch.example.io/v1` CronJobs: two replicas, of which one leads. It watches only the release namespace. The Deployment, Service, ServiceAccount, Role, RoleBinding and PodDisruptionBudget all use the name `marrow-cronjob`. Install one instance per namespace and avoid running another controller for those same resources.

The manager connects to the API server over HTTPS using libcurl and the Pod's mounted service account token and CA. Its internal Service exposes `/healthz`, `/readyz` and `/metrics` on port 8081. Restrict who can create or modify these custom CronJobs because they specify executable Job workloads.

## Install from a checkout

Run these commands from the repository root with an explicit target context. The example uses a locally built image loaded into an existing kind cluster named `development`.

```sh
export CONTEXT=kind-development
make docker-build IMG=marrow-cronjob:dev
kind load docker-image marrow-cronjob:dev --name development
helm upgrade --install marrow-cronjob ./charts/marrow-cronjob \
  --kube-context "$CONTEXT" --namespace marrow-system --create-namespace \
  --set image.repository=marrow-cronjob --set-string image.tag=dev \
  --wait --timeout 3m
kubectl --context "$CONTEXT" -n marrow-system get deployment marrow-cronjob
```

With a published image, omit the build and load steps and select a registry image accessible to your cluster. The default repository is `ghcr.io/tinashe-mundangepfupfu/marrow-cronjob`. For an OCI chart release, replace the local chart path with `oci://ghcr.io/tinashe-mundangepfupfu/charts/marrow-cronjob` and specify the desired published chart version using `--version`.

## Values

| Key | Default | Meaning |
| --- | --- | --- |
| `replicaCount` | 2 | Whole number from 1. With 1 there is no PodDisruptionBudget. Leader election stays on |
| `image.repository` | GHCR repository above | Image path without a tag or digest |
| `image.tag` | Chart appVersion | Use `--set-string` to preserve the tag verbatim |
| `image.digest` | Empty | A `sha256:` digest overrides the tag |
| `image.pullPolicy` | `IfNotPresent` | Use `Never` to require a preloaded image |
| `resources.requests` | 50m CPU, 64Mi memory | Requested capacity |
| `resources.limits` | 500m CPU, 512Mi memory | Container limits. See [measured memory](../../docs/DEPLOYMENT.md#memory) |
| `webhook.enabled` | `false` | Admission webhooks in their own Deployment. See [WEBHOOKS.md](../../docs/WEBHOOKS.md) |
| `webhook.replicaCount` | 2 | Webhook replicas |
| `webhook.certSecretName` | `marrow-cronjob-webhook-tls` | `kubernetes.io/tls` Secret with the serving certificate |
| `webhook.caBundle` | Empty | CA certificate as base64 PEM. Set this or the next one |
| `webhook.injectCaFrom` | Empty | `<namespace>/<name>` of a cert-manager Certificate |
| `webhook.failurePolicy` | `Fail` | `Ignore` accepts writes unchecked while no webhook replica answers |
| `webhook.allowFrom` | Empty | NetworkPolicy peers that may connect. Empty allows any |

Keep overrides in a separate values file and pass it with `-f` on each upgrade. The repository regenerates `values.yaml` and the resource templates from `config/base` using `scripts/manifests.sh`.

## CRD lifecycle

Helm installs the missing CRD from `crds/` before the manager. [Helm leaves existing CRDs in place](https://helm.sh/docs/chart_best_practices/custom_resource_definitions/), including on upgrade and uninstall. This schema is shared by all namespaces. Before upgrading, back up existing resources, check schema compatibility, and review the diff from the target release. A diff exits with code 1 when changes exist.

```sh
kubectl --context "$CONTEXT" diff -f charts/marrow-cronjob/crds/
```

After reviewing, apply the schema and wait for establishment before repeating the Helm upgrade with your image settings.

```sh
kubectl --context "$CONTEXT" apply --server-side -f charts/marrow-cronjob/crds/
kubectl --context "$CONTEXT" wait --for=condition=Established \
  crd/cronjobs.batch.example.io --timeout=60s
```

To remove the controller and its permissions while keeping the namespace, CRD and custom resources, run:

```sh
helm uninstall marrow-cronjob --kube-context "$CONTEXT" -n marrow-system --wait
```

Existing Jobs may continue running. If you intend to delete custom resources, remove them while the controller is still available to process finalizers. Deleting the CRD destroys its custom resources across **all** namespaces.
