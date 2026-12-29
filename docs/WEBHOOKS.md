# Admission webhooks over HTTPS

`marrow.webhook.tls` serves webhook handlers over HTTPS with OpenSSL 3. It is Linux only, so the webhook server is its own binary and Deployment and the manager keeps building on macOS. [examples/cronjob_webhook](../examples/cronjob_webhook/main.blood) is the reference. The example image contains it as `/webhook`, next to `/manager`. It has had no outside security audit.

## Deploy it

The certificate must be valid for `<service>.<namespace>.svc`. Put it in a `kubernetes.io/tls` Secret, then apply this with your own image:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata: {name: marrow-cronjob-webhook, namespace: marrow-system}
spec:
  replicas: 2
  selector: {matchLabels: {app: marrow-cronjob-webhook}}
  template:
    metadata: {labels: {app: marrow-cronjob-webhook}}
    spec:
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, fsGroup: 65532, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: webhook
          image: marrow-cronjob:dev
          command: ["/webhook", "--cert-path=/tls/tls.crt", "--key-path=/tls/tls.key"]
          ports: [{containerPort: 9443}]
          readinessProbe: {httpGet: {path: /healthz, port: 9443, scheme: HTTPS}}
          lifecycle: {preStop: {sleep: {seconds: 5}}}
          resources: {requests: {cpu: 50m, memory: 64Mi}, limits: {memory: 512Mi}}
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
          volumeMounts: [{name: tls, mountPath: /tls, readOnly: true}]
      volumes: [{name: tls, secret: {secretName: marrow-cronjob-webhook-tls, defaultMode: 0440}}]
---
apiVersion: v1
kind: Service
metadata: {name: marrow-cronjob-webhook, namespace: marrow-system}
spec:
  selector: {app: marrow-cronjob-webhook}
  ports: [{port: 443, targetPort: 9443}]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: marrow-cronjob-webhook, namespace: marrow-system}
spec:
  podSelector: {matchLabels: {app: marrow-cronjob-webhook}}
  policyTypes: [Ingress]
  ingress:
    - from: [{ipBlock: {cidr: 10.0.0.0/16}}] # your control plane and node addresses
      ports: [{port: 9443}]
```

The `preStop` sleep keeps a stopping pod serving until the API server has seen that it left the Service.

Register the paths `/mutate-batch-v1-cronjob` and `/validate-batch-v1-cronjob` in a `MutatingWebhookConfiguration` and a `ValidatingWebhookConfiguration`. Set `clientConfig.caBundle` to the base64 CA certificate. With cert-manager, let a `Certificate` write the Secret and annotate both configurations with `cert-manager.io/inject-ca-from: <namespace>/<certificate>` instead. Use `failurePolicy: Fail` only with at least two replicas.

## Certificates

- The server refuses to start when a file is missing or malformed, or the pair is mismatched, expired or not yet valid. The message names the file and the reason. Encrypted keys and RSA keys under 2048 bits are refused.
- Both files are read again every 10 seconds. New connections get the new certificate and open ones continue. The kubelet may take a minute or more to update a mounted Secret. A `subPath` mount never updates.
- If the new pair is unusable, for example half written, the current one stays in service and the log has one warning per change.
- When you replace the CA, publish a `caBundle` with the old and the new CA first.

## Limits

| Limit | Value |
|---|---|
| TLS | 1.2 and 1.3, ECDHE with AES-GCM or ChaCha20, HTTP/1.1 only, IPv4 only |
| Connections | 512, fewer when the open file limit is below 1600. A new one replaces the connection that has been without a request the longest |
| Handshake, then first request byte | 10 s each |
| Gap while a request arrives, idle connection | 10 s, 90 s |
| Whole request until the answer starts, whole answer | 30 s each |
| Request body | 16 MiB (`ServerConfig.with_max_body_bytes`). Larger ones get 413 |
| Buffered requests | 64 MiB for all connections (`ServerConfig.with_max_buffered_bytes`), plus 32 KiB for each |
| One object | 150,000 JSON values, 10,000 members per object, 64 levels. Beyond that the review gets 400 |
| Answer | 100 violations, an 8 MiB patch |
| Shutdown | stops accepting, then up to 5 s for requests in flight |

- Handlers run one at a time on one thread, so a slow handler delays every other request. Keep them short and do not call other services from them.
- When the request buffer is full, requests over 32 KiB wait, and after a second the oldest of them is closed. Requests over 1 MiB take turns, two at a time by default, and get 408 after waiting 10 s. Smaller reviews still get through. A connection that sent more than 32 KiB is closed after its answer.
- With these defaults, attacks with unfinished and unread requests used at most about 190 MiB here, handlers included. Keep the 512 MiB limit for your own handlers, and raise it together with the buffer.
- Evicted connections, closed requests and failed handshakes are logged as counts, at most every 10 s. A certificate that nears its end without being renewed is logged every 6 hours.
- The PEM private key is wiped after loading. OpenSSL keeps the parsed key in memory while it serves.
- TLS ends inside the process, which relays to its own HTTP listener on `127.0.0.1`. Do not use `hostNetwork`, because every process on the node could then reach that listener. Containers in the same pod can reach it too.
- The server does not authenticate its callers. The NetworkPolicy above limits who can connect.

`scripts/test-webhook-tls.sh` checks this behaviour in Linux containers, including under the address, undefined behaviour and thread sanitizers.
