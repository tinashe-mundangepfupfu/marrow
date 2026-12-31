# Admission webhooks over HTTPS

`marrow.webhook.tls` serves webhook handlers over HTTPS with OpenSSL 3. It is Linux only, so the webhook server is its own binary and Deployment and the manager keeps building on macOS. [examples/cronjob_webhook](../examples/cronjob_webhook/main.blood) is the reference. The example image contains it as `/webhook`, next to `/manager`. It has had no outside security audit.

## Deploy it

The certificate must be valid for `<service>.<namespace>.svc`. Put it in a `kubernetes.io/tls` Secret in the namespace of the manager. The webhooks need Kubernetes 1.30 or newer and are off by default. With the Helm chart:

```sh
kubectl -n marrow-system create secret tls marrow-cronjob-webhook-tls --cert=tls.crt --key=tls.key
helm upgrade --install marrow-cronjob ./charts/marrow-cronjob --namespace marrow-system \
  --set webhook.enabled=true --set-string webhook.caBundle="$(base64 < ca.crt | tr -d '\n')" \
  --set 'webhook.allowFrom[0].ipBlock.cidr=10.0.0.0/16'   # your control plane and node addresses
```

With cert-manager, let a `Certificate` write the Secret and set `webhook.injectCaFrom=<namespace>/<certificate>` instead of `webhook.caBundle`.

Without Helm, `kubectl apply -k config/webhook` adds the same objects to an installation in `marrow-system`. It expects a cert-manager `Certificate` named `marrow-cronjob-webhook`; otherwise set `clientConfig.caBundle` yourself.

What you get:

- Two replicas with a PodDisruptionBudget. Each stopping pod keeps serving for 5 seconds, until the API server has seen that it left the Service.
- A NetworkPolicy that allows HTTPS in and nothing out. Any source may connect until you set `webhook.allowFrom`.
- `failurePolicy: Fail`: while no replica answers, creating and updating CronJobs in that namespace fails. `webhook.failurePolicy=Ignore` lets them through unchecked.
- Only the namespace of the manager is affected. Objects that are being deleted are not sent to the webhook, so a webhook outage cannot block their finalizers.

## For your own operator

`marrow create webhook` adds the handlers and their server to your project. The README of the project lists every command from there to a working webhook on kind. `scripts/scaffold-deployment.py` writes the manifests from the same reference files as above, with the registration taken from your code:

| Directory | Content |
|---|---|
| `deploy/config` | The operator, and the webhook server with its Service, disruption budget and NetworkPolicy. No webhook is registered |
| `deploy/registration` | The webhook configurations. They make the API server call the webhooks |
| `deploy/chart` | Both, for Helm. `webhook.register` decides about the second part |

You choose the source of the certificate, and the script stops without a choice:

- `--webhook-certs secret`: you create the Secret `<name>-webhook-tls`, valid for `<name>-webhook.<namespace>.svc`, and renew it yourself.
- `--webhook-certs cert-manager`: cert-manager must be in the cluster. The manifests contain a CA of its own that lasts ten years and a serving certificate from it, which cert-manager renews. To use your own issuer, change the `issuerRef` in `webhook-certificate.yaml`. It has to put `ca.crt` into the Secret, which ACME issuers do not. Tested with cert-manager 1.22 on Kubernetes 1.37.

Either way you register with the CA certificate at hand. A webhook without one fails every request.

### Kustomize

The namespace is always `<name>-system`. For another one, use the chart.

```sh
kubectl apply -f deploy/config/namespace.yaml
# With --webhook-certs secret only:
kubectl -n widget-op-system create secret tls widget-op-webhook-tls --cert=tls.crt --key=tls.key
cp your-ca.crt deploy/registration/ca.crt

kubectl apply -k deploy/config

# With --webhook-certs cert-manager only:
kubectl -n widget-op-system wait --for=condition=Ready certificate/widget-op-webhook --timeout=120s
kubectl -n widget-op-system get secret widget-op-webhook-tls -o jsonpath='{.data.ca\.crt}' \
  | base64 -d | openssl x509 -out deploy/registration/ca.crt

kubectl -n widget-op-system rollout status deployment/widget-op-webhook --timeout=180s
kubectl apply -k deploy/registration
```

`ca.crt` is public, so you can commit it.

### Helm

Create the namespace and, with `--webhook-certs secret`, the Secret first. Then install twice: without the registration, and with it.

```sh
helm upgrade --install widget-op deploy/chart -n widget-op-system --set webhook.register=false --wait

# From a file, or with cert-manager from the Secret:
CA=$(base64 < ca.crt | tr -d '\n')
CA=$(kubectl -n widget-op-system get secret widget-op-webhook-tls -o jsonpath='{.data.ca\.crt}')

helm upgrade --install widget-op deploy/chart -n widget-op-system --wait \
  --set webhook.register=true --set-string webhook.caBundle="$CA"
```

Keep `webhook.register=true` and the CA in your values file from then on. `webhook.register` has no default, so an upgrade that forgets it fails instead of removing your webhooks. `helm rollback` to the first revision does remove them.

### What the order guarantees

While a registered webhook with `failurePolicy: Fail` does not answer, creating and updating its objects fails. Deleting them still works.

| Step | Kustomize | Helm |
|---|---|---|
| First install | `deploy/config` contains no registration, also when cert-manager is missing and `kubectl` applies only the rest. Nothing stops you from applying `deploy/registration` too early | The chart refuses to register for the first time until a replica is ready. `helm template`, and so Argo CD, cannot check this |
| No CA | `deploy/registration` does not build without a certificate in `ca.crt`. The API server refuses its files when they are applied one by one | `webhook.register=true` fails without a certificate in `webhook.caBundle` |
| Upgrade | Apply `deploy/config`, wait for the rollout, then apply `deploy/registration` | One replica or more keeps answering. A webhook that is **new** in the upgrade fails until the rollout is done, because old Pods do not know its path. To avoid that, first upgrade the old chart to the new `image.tag`, then install the new chart |
| Remove a webhook | `deploy/registration` first, then `deploy/config`. `kubectl apply` does not delete a configuration file that you removed: delete that object yourself | Nothing to do |
| Uninstall | Your part: `kubectl delete -k deploy/registration` before anything else | Helm deletes the registrations first |

- A server counts as available when it has been ready for 5 seconds. The network of the control plane needs a moment to know a new Pod, on a busy node up to a few seconds.
- Not covered: a control plane that cannot reach Pods at all, for example behind a firewall.
- Until you register, nothing is validated or defaulted, and existing objects are not checked afterwards.
- If you delete the namespace without the registration, the registration stays, and a new installation in the same namespace is blocked. Delete it by name: `<name>-validating-webhook-configuration` and `<name>-mutating-webhook-configuration`.
- Do not apply `config/webhook/` of your project as it is. Those files come from `marrow gen manifests`, have no CA and are only the input for the script.
- After a change to a webhook in your code, generate `deploy/` again and copy `ca.crt` over.
- cert-manager renews the serving certificate about every 60 days, and the CA after almost seven years. It adds a new CA to the registered webhooks itself, and the chart keeps what it added. Copy `ca.crt` or `webhook.caBundle` again when the CA has changed. A `helm rollback` to a revision from before the change needs `--force-conflicts` with Helm 4; cert-manager then adds the new CA again. Before cert-manager 1.19 the new CA replaces the old one at once, so writes fail until every replica has the new certificate, which takes a minute or two.
- cert-manager keeps its Secrets `<name>-webhook-tls` and `<name>-webhook-ca` after an uninstall. Delete them if you do not install again.

The script supports namespaced APIs only. For a cluster-scoped API, copy the Deployment, Service, disruption budget and NetworkPolicy from [config/webhook](../config/webhook), replace the image, and replace `marrow-cronjob` with your project name. Apply them, wait for the rollout, and only then apply the two files in `config/webhook/` of your project, with your CA as `caBundle` in every `clientConfig`.

The webhooks cover only the namespace of the operator. If yours watches every namespace, remove `.only_namespace(...)` from the generated `*_webhook.blood` file. Without it, an outage of the server blocks writes to your API in the whole cluster.

## Certificates

- The server refuses to start when a file is missing or malformed, or the pair is mismatched, expired or not yet valid. The message names the file and the reason. Encrypted keys and RSA keys under 2048 bits are refused.
- Both files are read again every 10 seconds. New connections get the new certificate and open ones continue. The kubelet may take a minute or more to update a mounted Secret. A `subPath` mount never updates.
- If the new pair is unusable, for example half written, the current one stays in service and the log has one warning per change.
- When you replace the CA, publish a `caBundle` with the old and the new CA first. In `deploy/registration/ca.crt`, put one after the other.

## Metrics

The server can serve `/metrics` over plain HTTP on a third port. It is off by default: the health port answers only `/healthz`, and the HTTPS port is for reviews. To turn it on, pass `--metrics-addr=0.0.0.0:8080` to the webhook server.

The NetworkPolicy lets nobody reach that port. Add a rule for your Prometheus, with the labels of its namespace, and a container port `metrics` with the number 8080 to the Deployment:

```yaml
  ingress:
    - ports:
        - port: https
    - ports:
        - port: metrics
      from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
```

The metrics contain the paths of your webhooks and no data from reviews. They are not encrypted and need no login. [All metrics](METRICS.md#webhooks)

## Limits

| Limit | Value |
|---|---|
| TLS | 1.2 and 1.3, ECDHE with AES-GCM or ChaCha20, HTTP/1.1 only, IPv4 only |
| Connections | 512, fewer when the open file limit is below 1600. Each carries one request, so a review costs a TLS handshake. When all are taken, the oldest unfinished one of the address that holds the most is closed. A request that has arrived completely is not |
| Handshake, then first request byte | 10 s each |
| Gap while a request arrives | 10 s |
| Whole request until the answer starts, whole answer | 30 s each |
| Request body | 16 MiB (`ServerConfig.with_max_body_bytes`). Larger ones get 413 |
| Buffered requests | 64 MiB for all connections (`ServerConfig.with_max_buffered_bytes`), plus 32 KiB for each |
| One object | 150,000 JSON values, 10,000 members per object, 64 levels. Beyond that the object is refused, and the user sees why. A review nested deeper than the JSON parser reads is refused the same way |
| Answer | 100 violations, an 8 MiB patch |
| Shutdown | stops accepting, then up to 5 s for requests in flight |

- Reviews must have the Content-Type `application/json`. Others get 400.
- Health checks have their own plain HTTP port, 8081, which serves only `/healthz`. It keeps answering while the HTTPS port is full, and answers 503 when the TLS acceptor or the handlers have not moved for 10 s. The NetworkPolicy does not list it: the kubelet connects from the pod's own node, which Kubernetes always allows.
- Handlers run one at a time on one thread, so a slow handler delays every other request. Keep them short and do not call other services from them.
- When the request buffer is full, requests over 32 KiB wait, and after a second the oldest of them is closed. Requests over 1 MiB take turns, two at a time by default, and get 408 after waiting 10 s. Smaller reviews still get through.
- With these defaults, attacks with up to 1,900 clients that leave requests unfinished, and reconnect when they are closed, used at most about 330 MiB here, handlers included. Keep the 512 MiB limit for your own handlers, and raise it together with the buffer.
- Evicted connections, closed requests and failed handshakes are logged as counts, at most every 10 s. A certificate that nears its end without being renewed is logged every 6 hours.
- The PEM private key is wiped after loading. OpenSSL keeps the parsed key in memory while it serves.
- TLS ends inside the process, which relays to its own HTTP listener on `127.0.0.1`. Do not use `hostNetwork`, because every process on the node could then reach that listener. Containers in the same pod can reach it too.
- Defaulting allows a DELETE without calling your function, because the review has no object. To guard deletion, use `handle_validate` and register DELETE.
- An object that does not fit your type, such as a number above its limit, is refused, and the user sees why. With `handle_validate`, so is every change to a stored object that does not fit. Use `handle_validate_raw` or `handle_validate_with_schema` if users must be able to repair one. No handler allows a change to a stored object over the size and nesting limits.
- If you register DELETE, a stored object that `handle_validate` cannot decode, or that is over the limits, cannot be deleted while the webhook is registered. That also holds up deleting its namespace. The generated webhooks do not register DELETE.
- `failurePolicy: Ignore` is no protection: whatever makes the call fail lets the object pass. A review the webhook refuses, including one nested too deeply, does not pass. Keep the default, `Fail`, for rules that must hold.
- Defaulting leaves fields alone that your type does not declare. List items are matched by position, so do not reorder or remove items that can carry such fields.
- In a two-minute attack from one address with 1,200 clients that never finished their requests, all small reviews from another address were answered. When both shared one address, 95% were. 1,200 clients spread over six addresses did not block reviews or health checks either. Larger attacks are untested.
- The server does not authenticate its callers unless `--client-ca-path` names a PEM file of CAs. Then it accepts a connection only with a certificate from one of those CAs, valid now, and allowed to be a client certificate. `--client-names` is a comma-separated list; when it is set, the certificate's common name or a DNS subject alternative name must be one of those names. A CA file that could verify nobody stops startup: one that has only expired CAs, or a certificate that is no CA. Every CA in the file is trusted by itself, so an intermediate CA works without its root. If its root restricts it, for example to certain names, list only the root, or the restriction does not apply. The file is re-read every 10 seconds together with the server certificate and key, and the three change only together. So while one of them is unusable, the previous three stay in service, which includes a CA that you just removed. The log says so, and `certwatcher_read_certificate_errors_total` counts it. There are no revocation lists: to shut out one leaked client certificate, change the names or the CA. The check guards the HTTPS port only. Other containers in the pod can reach the handlers without a certificate, as described above. The health port stays plain HTTP. Session resumption stays off, so a client cannot skip the check after the CA changes.
- Only a cluster whose API server can be given a kubeconfig for admission webhooks can present a client certificate. Many managed clusters do not allow that, so the option is off by default. A conversion webhook is called without a client certificate. Do not require client certificates on a port that also serves conversion.
- The chart, `config/webhook` and the deployment generator have no setting for client certificates yet. Mount the CA file from a ConfigMap or Secret into the `webhook` container and add `--client-ca-path` and `--client-names` to its `command`, with a Kustomize patch for example. `scripts/e2e-webhook-package1.sh` shows it, and how to configure the API server.

`scripts/test-webhook-tls.sh` checks this behaviour in Linux containers, including under the address, undefined behaviour and thread sanitizers.
