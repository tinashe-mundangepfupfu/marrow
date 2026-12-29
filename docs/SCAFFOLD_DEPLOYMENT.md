# Package your own operator

`marrow init` and `marrow create api` give you a complete operator: a manager, a Dockerfile, and a README with every command up to a running Pod on kind. Follow that README first. `scripts/e2e-scaffold.sh` runs the same commands in a disposable cluster.

This page covers `scripts/scaffold-deployment.py`, the step that writes `deploy/config` (Kustomize) and `deploy/chart` (Helm). It supports namespaced APIs, one or more. The CRDs and the permissions come from your own code through `marrow gen manifests`; the permissions of the CronJob example are left out.

Run it in a project whose `vendor/` and `package.lock` exist, with `MARROW` set to the Marrow checkout, `PROJECT` to your project, and `marrow` on your `PATH`:

```sh
marrow gen manifests --dir "$PROJECT"
python3 "$MARROW/scripts/scaffold-deployment.py" --dir "$PROJECT" \
  --image registry.acme.test/widget:dev --leader-elect
kubectl kustomize "$PROJECT/deploy/config"
helm lint "$PROJECT/deploy/chart"
```

`--leader-elect` runs two replicas, of which one reconciles while the other stands by with its data loaded.

The generated permissions are one Role in the operator's own namespace, which unites the rights of every API. `get` and `update` on leases apply only to the lease `<name>-leader`. RBAC cannot limit `create` by name, so the operator may create other leases in that namespace. If any API is cluster-scoped, `marrow gen manifests` writes a ClusterRole without lease rights to `config/rbac/role.yaml` and the lease rules as a Role to `config/rbac/leader-role.yaml`.

The generator checks the manifests against your code before it writes. It refuses to overwrite an existing `deploy/`. After a change to the API, move `deploy/` aside, generate it again, and review the difference before you restore your own changes.

The Deployment passes `--ffi-tls`, `--ns` and `--probe-addr`, runs as a non-root user, uses the mounted service account, and probes `/healthz` and `/readyz` on port 8081. The default namespace is the project name with `-system` appended. Helm uses the release namespace.

If the project has admission webhooks, also pass `--webhook-certs cert-manager` or `--webhook-certs secret`. The output then contains the webhook server, and `deploy/registration` with the webhook configurations. Install the server first and register the webhooks when it is ready. [Admission webhooks over HTTPS](WEBHOOKS.md#for-your-own-operator) has the commands and says what this order guarantees. The project name can have at most 55 characters, instead of 56 without webhooks.

Two extras:

- **Roles for people.** Each API gets the Roles `<name>-<plural>-admin`, `-editor` and `-viewer` in the operator's namespace. Nobody has them until you bind them, for example with `kubectl -n widget-op-system create rolebinding alice --role=widget-op-widgets-viewer --user=alice`.
- **ServiceMonitor** for the metrics, if you run the Prometheus operator: `--service-monitor` for Kustomize, `serviceMonitor.enabled=true` for Helm. If your Prometheus selects monitors by label, add that label. The metrics are plain HTTP without authentication.

After reviewing the manifests and pushing your image, choose **one** installation path and set `CONTEXT` to an explicit Kubernetes context.

```sh
kubectl --context "$CONTEXT" apply -k "$PROJECT/deploy/config"
```

Or install the chart:

```sh
helm upgrade --install widget "$PROJECT/deploy/chart" --kube-context "$CONTEXT" \
  --namespace widget-op-system --create-namespace --wait --timeout 3m
```

With webhooks, the chart also needs `webhook.register`.

The Kustomize directory includes a Namespace and CRDs. Deleting the entire directory's resources can remove unrelated workloads and custom resources. To retire the operator, first delete `deploy/registration` if you have webhooks, then only the Deployments, Services, RoleBinding, Roles and ServiceAccount. Helm keeps CRDs during upgrade and uninstall. Review schema upgrades separately.
