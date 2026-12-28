# Package your own operator

Use this one-time generator in a Marrow checkout for a project with namespaced APIs and no admission webhooks. It uses the project's own CRDs and permissions from `marrow gen manifests`. The reference controller's Job and event rules are excluded. Grant additional permissions only after reviewing the controller's actual API calls.

**The starter manager prints a message and exits.** Wire your reconciler to a live manager and supply its container image before installing anything. The example below renders locally with a placeholder image.

From the Marrow checkout, with Python 3, kubectl, Helm and a built Marrow CLI:

```sh
CLI="$PWD/bin/marrow"
PROJECT="$(mktemp -d)"
"$CLI" init --name widget-op --domain acme.test --dir "$PROJECT"
"$CLI" create api --group apps --version v1 --kind Widget --dir "$PROJECT"
"$CLI" gen manifests --dir "$PROJECT"

python3 scripts/scaffold-deployment.py --dir "$PROJECT" --cli "$CLI" \
  --image registry.acme.test/widget:dev
kubectl kustomize "$PROJECT/deploy/config"
helm lint "$PROJECT/deploy/chart"
helm template widget "$PROJECT/deploy/chart" --namespace widget-op-system --include-crds
```

The generator checks the input manifests against the CLI before creating `deploy/`. It refuses to overwrite an existing deployment. To refresh after changing API definitions, rerun `gen manifests`, keep the previous `deploy/` in a separate location, regenerate, and review the diff before restoring customizations.

The generated Deployment expects a non-root image that accepts `--ffi-tls`, `--ns` and `--probe-addr`, uses the mounted service account, and serves `/healthz`, `/readyz` and `/metrics` on port 8081. Adapt the templates and runtime dependencies to your manager. The default namespace is the project name with `-system` appended. Helm uses the release namespace.

After reviewing the manifests and replacing the placeholder with your own tagged image, choose **one** installation path and set `CONTEXT` to an explicit Kubernetes context.

```sh
kubectl --context "$CONTEXT" apply -k "$PROJECT/deploy/config"
```

Or install the chart:

```sh
helm upgrade --install widget "$PROJECT/deploy/chart" --kube-context "$CONTEXT" \
  --namespace widget-op-system --create-namespace --wait --timeout 3m
```

The Kustomize directory includes a Namespace and CRDs. Deleting the entire directory's resources can remove unrelated workloads and custom resources. Remove only the Deployment, Service, RoleBinding, Role and ServiceAccount when retiring the operator. Helm keeps CRDs during upgrade and uninstall. Review schema upgrades separately.
