#!/usr/bin/env bash
# Package 1 on disposable kind clusters: a deep review is refused with failurePolicy Ignore,
# and an API server that presents a client certificate can write while a Pod without one cannot.
# Uses its own kubeconfig. Does not touch any other cluster.
set -euo pipefail
cd "$(dirname "$0")/.."
export IMG=${IMG:-marrow-cronjob:v060-p1}
PROBE_IMG=${PROBE_IMG:-marrow-p1-probe:v060-p1}
[[ "$IMG" =~ ^[a-z0-9._:/-]+:[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && "${IMG##*:}" != latest ]] ||
    { echo "IMG must be a local image with an explicit non-latest tag" >&2; exit 1; }
[[ "$PROBE_IMG" =~ ^[a-z0-9._:/-]+:[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && "${PROBE_IMG##*:}" != latest ]] ||
    { echo "PROBE_IMG must be a local image with an explicit non-latest tag" >&2; exit 1; }

tmp=$(mktemp -d)
export KUBECONFIG="$tmp/config"
unset HELM_KUBECONTEXT HELM_KUBEAPISERVER HELM_KUBETOKEN HELM_KUBECAFILE
suffix=$(python3 -c 'import secrets; print(secrets.token_hex(8))')
depth_cluster="marrow-p1-depth-$suffix"
cert_cluster="marrow-p1-certs-$suffix"
clusters=()
k() { kubectl --request-timeout=20s "$@"; }
die() { echo "FAIL: $*" >&2; exit 1; }
cleanup() {
    rc=$?
    trap - EXIT
    local cluster
    for cluster in "${clusters[@]+"${clusters[@]}"}"; do
        kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" || rc=1
    done
    if [[ "${PROBE_BUILT:-}" == 1 ]]; then
        docker image rm "$PROBE_IMG" >/dev/null 2>&1 || true
    fi
    rm -rf "$tmp"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker image inspect "$IMG" >/dev/null
# The release image has no openssl. A Pod without a client certificate still needs a TLS client.
if ! docker image inspect "$PROBE_IMG" >/dev/null 2>&1; then
    docker build --quiet -t "$PROBE_IMG" - >/dev/null <<'EOF'
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get update && apt-get install -y --no-install-recommends openssl && rm -rf /var/lib/apt/lists/*
EOF
    PROBE_BUILT=1
fi

serve_webhook() {
    local ns=$1
    shift
    kubectl -n "$ns" create secret tls webhook-tls --cert="$tmp/tls.crt" --key="$tmp/tls.key"
    kubectl -n "$ns" create configmap webhook-ca --from-file=ca.crt="$tmp/client-ca.crt"
    cat <<EOF | kubectl apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: webhook
  namespace: $ns
spec:
  replicas: 1
  selector:
    matchLabels: {app: webhook}
  template:
    metadata:
      labels: {app: webhook}
    spec:
      containers:
        - name: webhook
          image: $IMG
          imagePullPolicy: IfNotPresent
          command: ["/webhook", "--cert-path=/tls/tls.crt", "--key-path=/tls/tls.key", "--health-addr=0.0.0.0:8081"]
          args: [$(python3 -c 'import json,sys; print(",".join(json.dumps(a) for a in sys.argv[1:]))' "$@")]
          ports:
            - {name: https, containerPort: 9443}
            - {name: health, containerPort: 8081}
          readinessProbe:
            httpGet: {path: /healthz, port: health}
          volumeMounts:
            - {name: tls, mountPath: /tls, readOnly: true}
            - {name: ca, mountPath: /ca, readOnly: true}
      volumes:
        - name: tls
          secret: {secretName: webhook-tls}
        - name: ca
          configMap: {name: webhook-ca}
---
apiVersion: v1
kind: Service
metadata:
  name: webhook
  namespace: $ns
spec:
  selector: {app: webhook}
  ports:
    - {name: https, port: 443, targetPort: 9443}
EOF
    kubectl -n "$ns" rollout status deploy/webhook --timeout=120s
}

# -nodes, not -noenc: the host openssl on macOS is LibreSSL.
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$tmp/ca.key" -out "$tmp/ca.crt" -days 2 -subj /CN=webhook-ca \
    -addext basicConstraints=critical,CA:TRUE >/dev/null
openssl req -newkey rsa:2048 -nodes -keyout "$tmp/tls.key" -out "$tmp/tls.csr" -subj /CN=webhook >/dev/null
openssl x509 -req -in "$tmp/tls.csr" -CA "$tmp/ca.crt" -CAkey "$tmp/ca.key" -CAcreateserial -out "$tmp/tls.crt" -days 2 \
    -extfile <(printf 'subjectAltName=DNS:webhook.webhooks.svc,DNS:webhook.webhooks.svc.cluster.local\n') >/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$tmp/client-ca.key" -out "$tmp/client-ca.crt" -days 2 -subj /CN=client-ca \
    -addext basicConstraints=critical,CA:TRUE >/dev/null
openssl req -newkey rsa:2048 -nodes -keyout "$tmp/apiserver.key" -out "$tmp/apiserver.csr" -subj /CN=kube-apiserver >/dev/null
openssl x509 -req -in "$tmp/apiserver.csr" -CA "$tmp/client-ca.crt" -CAkey "$tmp/client-ca.key" -CAcreateserial \
    -out "$tmp/apiserver.crt" -days 2 -extfile <(printf 'extendedKeyUsage=clientAuth\n') >/dev/null

echo "== deep review with failurePolicy Ignore"
clusters+=("$depth_cluster")
kind create cluster --name "$depth_cluster" --kubeconfig "$KUBECONFIG" --wait 120s
kind load docker-image --name "$depth_cluster" "$IMG"
kubectl create namespace webhooks
serve_webhook webhooks
cat <<EOF | kubectl apply -f -
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: widgets.example.io
spec:
  group: example.io
  names: {kind: Widget, listKind: WidgetList, plural: widgets, singular: widget}
  scope: Namespaced
  versions:
    - name: v1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingWebhookConfiguration
metadata:
  name: deep-review
webhooks:
  - name: widgets.example.io
    admissionReviewVersions: ["v1"]
    sideEffects: None
    failurePolicy: Ignore
    timeoutSeconds: 5
    clientConfig:
      service: {name: webhook, namespace: webhooks, path: /validate-batch-v1-cronjob, port: 443}
      caBundle: $(base64 < "$tmp/ca.crt" | tr -d '\n')
    rules:
      - apiGroups: ["example.io"]
        apiVersions: ["v1"]
        operations: ["CREATE"]
        resources: ["widgets"]
EOF
kubectl wait --for=condition=Established crd/widgets.example.io --timeout=60s
python3 - "$tmp/deep.json" <<'PY'
import json, sys
nested = 0
for _ in range(200):
    nested = [nested]
open(sys.argv[1], "w").write(json.dumps({
    "apiVersion": "example.io/v1", "kind": "Widget",
    "metadata": {"name": "deep", "namespace": "webhooks"},
    "spec": nested,
}))
PY
if answer=$(kubectl apply -f "$tmp/deep.json" 2>&1); then
    die "a review nested 200 levels was admitted: $answer"
fi
grep -F "nesting exceeds maximum depth" <<< "$answer" || die "the refusal had no reason: $answer"
kubectl -n webhooks get widget deep >/dev/null 2>&1 && die "the deep object was stored"
echo "deep review refused with a reason"

echo "== API server client certificate"
mkdir -p "$tmp/pki"
cp "$tmp/client-ca.crt" "$tmp/apiserver.crt" "$tmp/apiserver.key" "$tmp/pki/"
cat > "$tmp/pki/webhook.kubeconfig" <<EOF
apiVersion: v1
kind: Config
clusters:
  - name: webhook
    cluster:
      server: https://webhook.webhooks.svc
      certificate-authority-data: $(base64 < "$tmp/ca.crt" | tr -d '\n')
users:
  - name: apiserver
    user:
      client-certificate: /etc/webhook-pki/apiserver.crt
      client-key: /etc/webhook-pki/apiserver.key
contexts:
  - name: webhook
    context: {cluster: webhook, user: apiserver}
current-context: webhook
EOF
cat > "$tmp/pki/admission.yaml" <<'EOF'
apiVersion: apiserver.config.k8s.io/v1
kind: AdmissionConfiguration
plugins:
  - name: ValidatingAdmissionWebhook
    configuration:
      apiVersion: apiserver.config.k8s.io/v1
      kind: WebhookAdmissionConfiguration
      kubeConfigFile: /etc/webhook-pki/webhook.kubeconfig
  - name: MutatingAdmissionWebhook
    configuration:
      apiVersion: apiserver.config.k8s.io/v1
      kind: WebhookAdmissionConfiguration
      kubeConfigFile: /etc/webhook-pki/webhook.kubeconfig
EOF
clusters+=("$cert_cluster")
kind create cluster --name "$cert_cluster" --kubeconfig "$KUBECONFIG" --wait 180s --config - <<EOF
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraMounts:
      - hostPath: $tmp/pki
        containerPath: /etc/webhook-pki
    kubeadmConfigPatches:
      - |
        kind: ClusterConfiguration
        apiServer:
          extraArgs:
            admission-control-config-file: /etc/webhook-pki/admission.yaml
          extraVolumes:
            - name: webhook-pki
              hostPath: /etc/webhook-pki
              mountPath: /etc/webhook-pki
              readOnly: true
              pathType: Directory
EOF
kind load docker-image --name "$cert_cluster" "$IMG"
kind load docker-image --name "$cert_cluster" "$PROBE_IMG"
# The API server in the kind node must be able to read the mounted kubeconfig material.
chmod 644 "$tmp/pki/apiserver.crt" "$tmp/pki/apiserver.key" "$tmp/pki/client-ca.crt" "$tmp/pki/webhook.kubeconfig" "$tmp/pki/admission.yaml"
kubectl create namespace webhooks
serve_webhook webhooks --client-ca-path=/ca/ca.crt --client-names=kube-apiserver
cat <<EOF | kubectl apply -f -
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: cronjobs.batch.example.io
spec:
  group: batch.example.io
  names: {kind: CronJob, listKind: CronJobList, plural: cronjobs, singular: cronjob, shortNames: [cj]}
  scope: Namespaced
  versions:
    - name: v1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingWebhookConfiguration
metadata:
  name: client-cert
webhooks:
  - name: vcronjob.batch.example.io
    admissionReviewVersions: ["v1"]
    sideEffects: None
    failurePolicy: Fail
    timeoutSeconds: 5
    clientConfig:
      service: {name: webhook, namespace: webhooks, path: /validate-batch-v1-cronjob, port: 443}
      caBundle: $(base64 < "$tmp/ca.crt" | tr -d '\n')
    rules:
      - apiGroups: ["batch.example.io"]
        apiVersions: ["v1"]
        operations: ["CREATE"]
        resources: ["cronjobs"]
EOF
kubectl wait --for=condition=Established crd/cronjobs.batch.example.io --timeout=60s
kubectl apply -f - <<'EOF'
apiVersion: batch.example.io/v1
kind: CronJob
metadata:
  name: allowed
  namespace: webhooks
spec:
  schedule: "*/5 * * * *"
  jobCommand: ["true"]
EOF
# TLS 1.3 refuses a client only after its side of the handshake is done. Closing the input at once can
# end s_client before the alert arrives, so keep it open for a moment.
address=$(kubectl -n webhooks get service webhook -o jsonpath='{.spec.clusterIP}')
kubectl -n webhooks run probe --image="$PROBE_IMG" --image-pull-policy=Never --restart=Never --command -- \
    /bin/sh -c "sleep 3 | openssl s_client -connect ${address}:443 -servername webhook.webhooks.svc"
kubectl -n webhooks wait --for=jsonpath='{.status.containerStatuses[0].state.terminated}' pod/probe --timeout=40s >/dev/null
probe_log=$(kubectl -n webhooks logs probe || true)
if grep -E 'HTTP/|allowed' <<< "$probe_log" >/dev/null; then
    die "a Pod without a client certificate reached the webhook: $probe_log"
fi
# Without a connection, nothing was refused.
grep -q '^CONNECTED' <<< "$probe_log" || die "the Pod could not connect to the webhook: $probe_log"
if ! grep -Eiq 'alert|handshake failure|certificate required|errno' <<< "$probe_log"; then
    die "a Pod without a client certificate did not fail the handshake: $probe_log"
fi
echo "client certificate accepted from the API server and refused from a Pod"
echo "package 1 kind checks passed"
