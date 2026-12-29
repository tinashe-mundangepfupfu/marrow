#!/usr/bin/env bash
# Follow the README of a freshly generated project, from `marrow init` to a running operator, in a
# disposable kind cluster. The commands come from the README itself, so a broken README fails here.
# Then add a webhook and call its server in the rebuilt image over HTTPS, without a cluster.
#   scripts/e2e-scaffold.sh [marrow CLI]   (default: build one; 2 to 5 minutes)
set -euo pipefail
cd "$(dirname "$0")/.."
MARROW=$PWD
export MARROW
(( $# <= 1 )) || { echo "usage: scripts/e2e-scaffold.sh [marrow CLI]" >&2; exit 2; }

# The project name is also the cluster, image and namespace name, so it has to be unique.
name="marrow-scaffold-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
ns="$name-system"
crd=widgets.apps.acme.test
tmp=$(mktemp -d)
project="$tmp/project"
# Never depend on or write the developer's current context.
export KUBECONFIG="$tmp/kubeconfig"
k() { kubectl --context "kind-$name" --request-timeout=20s -n "$ns" "$@"; }
cleanup() {
    rc=$?
    trap - EXIT
    if kind get clusters 2>/dev/null | grep -qx "$name"; then
        if (( rc != 0 )); then
            k get pods,deployments,leases,"$crd" -o wide || true
            k logs -l "app.kubernetes.io/name=$name" --prefix --tail=60 || true
            k get events --sort-by=.metadata.creationTimestamp | tail -20 || true
        fi
        kind delete cluster --name "$name" --kubeconfig "$KUBECONFIG" || rc=1
    fi
    docker rm -f "$name-webhook" >/dev/null 2>&1 || true
    docker image rm "$name:dev" >/dev/null 2>&1 || true
    rm -rf "$tmp"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir "$tmp/bin"
if (( $# == 1 )); then cp "$1" "$tmp/bin/marrow"; else blood build marrow.cli.main -o "$tmp/bin/marrow"; fi
export PATH="$tmp/bin:$PATH"

# Run the one shell block of the project's README that contains $1, exactly as written.
steps=0
readme() {
    echo "== [${SECONDS}s] README: $1"
    python3 - "$project/README.md" "$1" > "$tmp/step.sh" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
found = [block for block in re.findall(r"^```sh\n(.*?)^```$", text, re.M | re.S) if sys.argv[2] in block]
if len(found) != 1:
    raise SystemExit(f"expected one README block with {sys.argv[2]!r}, found {len(found)}")
print(found[0], end="")
PY
    (cd "$project" && perl -e 'alarm shift; exec @ARGV' 600 bash -euo pipefail "$tmp/step.sh")
    steps=$((steps + 1))
}
check() { echo "== [${SECONDS}s] $1"; }
eventually() {
    local limit=$1 deadline=$((SECONDS + $1))
    shift
    until "$@"; do
        (( SECONDS < deadline )) || { echo "Timed out after ${limit}s: $*" >&2; return 1; }
        sleep 1
    done
}
widget() { # name, message
    k apply -f - <<YAML
apiVersion: apps.acme.test/v1
kind: Widget
metadata: {name: $1}
spec: {message: "$2", color: teal}
YAML
}
# The ConfigMap that the operator keeps for a Widget.
config_message() { k get "configmap/$1-widget" -o jsonpath='{.data.message}'; }
# Print one metric from every manager Pod. Only the leader reconciles, so the Service is no use here.
metric() {
    local pod
    for pod in $(k get pods -l "app.kubernetes.io/name=$name" --field-selector=status.phase=Running -o jsonpath='{.items[*].metadata.name}'); do
        k get --raw "/api/v1/namespaces/$ns/pods/$pod:8081/proxy/metrics" | grep "^$1" || true
    done
}
one_leader() { [[ "$(metric marrow_leader | grep -c ' 1$')" == 1 ]]; }
status_denied() {
    [[ "$(k auth can-i update "$crd" --subresource=status --as="system:serviceaccount:$ns:$name" || true)" == no ]]
}
failure_logged() {
    k logs -l "app.kubernetes.io/name=$name" --tail=-1 | grep 'reconcile failed' | grep -q "$ns/$1"
}

mkdir "$project"
marrow init --domain acme.test --name "$name" --dir "$project"
readme 'marrow create api'

check 'add a custom field'
python3 - "$project/pkg/reconciler/widget_types.blood" <<'PY'
import sys
path = sys.argv[1]
text = open(path).read()
for old, new in (
    ('    pub message: str = "",\n', '    pub message: str = "",\n    /// Color of the widget.\n    pub color: str = "",\n'),
    ('        .opt("message"', '        .opt("color", marrow.schema.Schema.string())\n        .opt("message"'),
):
    assert text.count(old) == 1, old
    text = text.replace(old, new)
open(path, "w").write(text)
PY
total=$(grep -c '^```sh$' "$project/README.md")

readme 'blood pkg lock'
readme 'marrow gen manifests'
readme 'docker build'
readme 'scaffold-deployment.py'
readme 'kind create cluster'
readme 'kind: Widget'

check 'read the custom field back and reach Ready=True'
widget first 'hello from the spec'
[[ "$(k get "$crd/first" -o jsonpath='{.spec.color}')" == teal ]]
k wait --for=condition=Ready "$crd/first" --timeout=60s
[[ "$(config_message first)" == 'hello from the spec' ]]
[[ -n "$(k get "$crd/first" -o jsonpath='{.metadata.finalizers[0]}')" ]]
[[ -n "$(k get events --field-selector=involvedObject.name=first,reason=Reconciled -o name)" ]]

check 'the operator repairs its ConfigMap and follows the spec'
k patch configmap/first-widget --type merge -p '{"data":{"message":"changed by hand"}}'
message_is() { [[ "$(config_message "$1")" == "$2" ]]; }
eventually 30 message_is first 'hello from the spec'
k delete configmap/first-widget
eventually 30 message_is first 'hello from the spec'
k patch "$crd/first" --type merge -p '{"spec":{"message":"a new message"}}'
eventually 30 message_is first 'a new message'

check 'one leader, and reconciles are counted'
eventually 30 one_leader
metric marrow_reconcile_total | grep -E ' [1-9][0-9]*$'

check 'lease rights end at the own lease'
can_i() { # expected answer, namespace, arguments
    local answer
    answer=$(kubectl --context "kind-$name" --request-timeout=20s auth can-i \
        --as="system:serviceaccount:$ns:$name" -n "$2" "${@:3}" 2>/dev/null || true)
    [[ "$answer" == "$1" ]] || { echo "expected $1, got '$answer' for ${*:3} in $2" >&2; return 1; }
}
for verb in get update; do
    can_i yes "$ns" "$verb" "leases.coordination.k8s.io/$name-leader"
    can_i no "$ns" "$verb" leases.coordination.k8s.io/other
    can_i no kube-system "$verb" "leases.coordination.k8s.io/$name-leader"
done
can_i no kube-system create leases.coordination.k8s.io

check 'a failed reconcile reaches the Pod log and recovers'
k get "role/$name" -o json | python3 -c '
import json, sys
role = json.load(sys.stdin)
role["rules"] = [rule for rule in role["rules"] if "widgets/status" not in rule["resources"]]
print(json.dumps(role))' | k replace -f -
# Otherwise the operator could still succeed before the API server applies the smaller role.
eventually 30 status_denied
widget blocked 'after the failure'
eventually 60 failure_logged blocked
kubectl --context "kind-$name" apply -k "$project/deploy/config" >/dev/null
k wait --for=condition=Ready "$crd/blocked" --timeout=90s

check 'restart every Pod and reconcile another object'
k delete pods -l "app.kubernetes.io/name=$name" --timeout=60s
k rollout status "deployment/$name" --timeout=120s
widget second 'after the restart'
k wait --for=condition=Ready "$crd/second" --timeout=60s
[[ "$(config_message second)" == 'after the restart' ]]

check 'delete: the operator removes its finalizers'
k delete "$crd/first" "$crd/blocked" "$crd/second" --timeout=60s
readme 'logs -l'
readme 'kind delete cluster'
(( steps == total + 1 )) || { echo "ran $((steps - 1)) of the $total README blocks" >&2; exit 1; }

check 'add a webhook, rebuild, and serve it over HTTPS'
marrow create webhook --group apps --version v1 --kind Widget --dir "$project"
readme 'blood pkg lock'
readme 'marrow gen manifests'
readme 'docker build'
mkdir "$tmp/tls"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$tmp/tls/tls.key" -out "$tmp/tls/tls.crt" -days 2 \
    -subj /CN=localhost -addext subjectAltName=DNS:localhost 2>/dev/null
# The server runs as another user, and this key is worthless.
chmod 755 "$tmp" "$tmp/tls"
chmod 644 "$tmp/tls/tls.key"
docker run -d --name "$name-webhook" --read-only --cap-drop ALL --security-opt no-new-privileges \
    -p 127.0.0.1::9443 -p 127.0.0.1::8081 -v "$tmp/tls:/tls:ro" --entrypoint /webhook "$name:dev" >/dev/null
port=$(docker port "$name-webhook" 9443/tcp | head -1 | sed 's/.*://')
health=$(docker port "$name-webhook" 8081/tcp | head -1 | sed 's/.*://')
call() { curl -4 -fsS --max-time 5 --cacert "$tmp/tls/tls.crt" "https://localhost:$port$1" "${@:2}"; }
eventually 20 curl -4 -fsS --max-time 5 "http://localhost:$health/healthz"
review() { # path, spec
    call "$1" -H 'Content-Type: application/json' -d '{"apiVersion":"admission.k8s.io/v1","kind":"AdmissionReview","request":{"uid":"r1","operation":"CREATE","object":{"apiVersion":"apps.acme.test/v1","kind":"Widget","metadata":{"name":"a"},"spec":'"$2"'}}}'
}
review /validate-apps-acme-test-v1-widget '{"message":"hi"}' | grep -q '"allowed":true'
review /validate-apps-acme-test-v1-widget '{"message":7}' | grep -q '"allowed":false'
review /mutate-apps-acme-test-v1-widget '{}' | grep -q '"patchType":"JSONPatch"'
docker stop --time 8 "$name-webhook" >/dev/null
[[ "$(docker inspect "$name-webhook" --format '{{.State.ExitCode}}')" == 0 ]]

echo "PASS: the generated README leads to a running operator (${SECONDS}s)"
