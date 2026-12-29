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

For your own operator, copy `deployment.yaml`, `service.yaml`, `disruption-budget.yaml` and `network-policy.yaml` from [config/webhook](../config/webhook). Replace the image, and replace `marrow-cronjob-webhook` with the Service name in the webhook configurations that `marrow gen manifests` wrote. Those configurations need your `caBundle` too. They cover only the namespace `<project>-system`, which the generated operator watches. If yours watches every namespace, remove `.only_namespace(...)` from the generated `*_webhook.blood` file and generate them again.

What you get:

- Two replicas with a PodDisruptionBudget. Each stopping pod keeps serving for 5 seconds, until the API server has seen that it left the Service.
- A NetworkPolicy that allows HTTPS in and nothing out. Any source may connect until you set `webhook.allowFrom`.
- `failurePolicy: Fail`: while no replica answers, creating and updating CronJobs in that namespace fails. `webhook.failurePolicy=Ignore` lets them through unchecked.
- Only the namespace of the manager is affected. Objects that are being deleted are not sent to the webhook, so a webhook outage cannot block their finalizers.

## Certificates

- The server refuses to start when a file is missing or malformed, or the pair is mismatched, expired or not yet valid. The message names the file and the reason. Encrypted keys and RSA keys under 2048 bits are refused.
- Both files are read again every 10 seconds. New connections get the new certificate and open ones continue. The kubelet may take a minute or more to update a mounted Secret. A `subPath` mount never updates.
- If the new pair is unusable, for example half written, the current one stays in service and the log has one warning per change.
- When you replace the CA, publish a `caBundle` with the old and the new CA first.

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
| One object | 150,000 JSON values, 10,000 members per object, 64 levels. Beyond that the review gets 400 |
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
- Defaulting leaves fields alone that your type does not declare. List items are matched by position, so do not reorder or remove items that can carry such fields.
- In a two-minute attack from one address with 1,200 clients that never finished their requests, all small reviews from another address were answered. When both shared one address, 95% were. 1,200 clients spread over six addresses did not block reviews or health checks either. Larger attacks are untested.
- The server does not authenticate its callers. Set `webhook.allowFrom` to limit who can connect.

`scripts/test-webhook-tls.sh` checks this behaviour in Linux containers, including under the address, undefined behaviour and thread sanitizers.
