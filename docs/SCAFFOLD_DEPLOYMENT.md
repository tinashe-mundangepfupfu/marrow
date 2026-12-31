# Package your own operator

`marrow init` and `marrow create api` give you a complete operator: a manager, a Dockerfile, and a README with every command up to a running Pod on kind. Follow that README first. `scripts/e2e-scaffold.sh` runs the same commands in a disposable cluster.

This page covers `scripts/scaffold-deployment.py`, the step that writes `deploy/config` (Kustomize) and `deploy/chart` (Helm). It supports namespaced APIs, one or more. The CRDs and the permissions come from your own code through `marrow gen manifests`; the permissions of the CronJob example are left out.

Run it in a project whose `vendor/` and `package.lock` exist, with `MARROW` set to the Marrow checkout, `PROJECT` to your project, and `marrow` on your `PATH`:

```sh
marrow gen manifests --dir "$PROJECT"
python3 "$MARROW/scripts/scaffold-deployment.py" --dir "$PROJECT" \
  --image registry.acme.test/widget:dev
kubectl kustomize "$PROJECT/deploy/config"
helm lint "$PROJECT/deploy/chart"
```

The operator runs two replicas, of which one reconciles while the other stands by with its data loaded.

The generated permissions are one Role in the operator's own namespace, which unites the rights of every API. `get` and `update` on leases apply only to the lease `<name>-leader`. RBAC cannot limit `create` by name, so the operator may create other leases in that namespace. If any API is cluster-scoped, `marrow gen manifests` writes a ClusterRole without lease rights to `config/rbac/role.yaml` and the lease rules as a Role to `config/rbac/leader-role.yaml`.

The generator checks the manifests against your code before it writes. It refuses to overwrite an existing `deploy/`. After a change to the API, move `deploy/` aside, generate it again, and review the difference before you restore your own changes.

The Deployment passes `--ffi-tls`, `--ns` and `--probe-addr`, runs as a non-root user, uses the mounted service account, and probes `/healthz` and `/readyz` on port 8081. The default namespace is the project name with `-system` appended. Helm uses the release namespace.

If the project has admission webhooks, also pass `--webhook-certs cert-manager` or `--webhook-certs secret`. The output then contains the webhook server, and `deploy/registration` with the webhook configurations. Install the server first and register the webhooks when it is ready. [Admission webhooks over HTTPS](WEBHOOKS.md#for-your-own-operator) has the commands and says what this order guarantees. The project name can have at most 55 characters, instead of 56 without webhooks.

Two extras:

- **Roles for people.** Each API gets the Roles `<name>-<plural>-admin`, `-editor` and `-viewer` in the operator's namespace. Nobody has them until you bind them, for example with `kubectl -n widget-op-system create rolebinding alice --role=widget-op-widgets-viewer --user=alice`.
- **ServiceMonitor** for the metrics, if you run the Prometheus operator: `--service-monitor` for Kustomize, `serviceMonitor.enabled=true` for Helm. If your Prometheus selects monitors by label, add that label. The metrics are plain HTTP without authentication.

## Images for AMD64 and ARM64

The generated Dockerfile builds on both architectures. `docker build` makes an image for the machine it runs on, and `kind load` needs exactly that. For a registry, one command builds both and pushes them under one name, so nodes of either kind need no node selector:

```sh
docker buildx create --name multi --driver docker-container --use
docker buildx build --platform linux/amd64,linux/arm64 --tag registry.acme.test/widget:0.1.0 --push .
```

The part for the other architecture runs under emulation (QEMU). Docker Desktop includes it, on Linux you install it first. The Blood compiler then runs many times slower, and a test under emulation says little about a real machine: Marrow's own images are not made this way.

With a machine of each kind you avoid emulation. Build and test on each, then join the two:

```sh
docker build --tag registry.acme.test/widget:0.1.0-amd64 . && docker push registry.acme.test/widget:0.1.0-amd64   # AMD64
docker build --tag registry.acme.test/widget:0.1.0-arm64 . && docker push registry.acme.test/widget:0.1.0-arm64   # ARM64
docker buildx imagetools create --tag registry.acme.test/widget:0.1.0 \
  registry.acme.test/widget:0.1.0-amd64 registry.acme.test/widget:0.1.0-arm64
```

On GitHub, `ubuntu-24.04-arm` is a native ARM64 runner, free for public repositories. Cross-compilation, one machine compiling for the other without emulation, is not set up: `blood build --target` exists, but the C code also needs libcurl and OpenSSL for the target, which the Dockerfile does not install.

## What the Image Contains

Your programs, the libraries they load, and the public CAs. There is no shell and no package manager, which keeps the image at about 10 MB to download and leaves an attacker little to work with.

- **Add a file or a program:** copy it to `/out` in the build stage, after the `collect` line. `collect` takes several programs, and finds the libraries of each, also your own. A `RUN` in the last stage does not work, because there is no shell.
- **Not there:** `/tmp`, `/etc/passwd` and time zones. Marrow needs none of them. If your code does, copy them to `/out` or mount a volume.
- **A library that a program loads by name at run time** (`dlopen`) is not found this way. Copy it yourself.
- **Security scanners** find the Debian packages in `/var/lib/dpkg/status.d`. They do not see AWS-LC, which is part of `/manager`.
- **Updates:** a new build takes the current Debian packages. libcurl is built from Debian's source of the same version, without the protocols that an operator does not use. Build without Docker's cache to be sure: `docker build --no-cache`.

To look into a running Pod, attach a container with a shell. The Pod refuses root, so it needs the user of the operator. For the webhook server the target is `webhook`.

```sh
echo '{"securityContext": {"runAsUser": 65532}}' > debug.json
kubectl debug -it "$POD" --image=busybox:1.37.0 --target=manager --custom=debug.json -- sh
```

The files of the operator are then in `/proc/1/root`.

## Install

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
