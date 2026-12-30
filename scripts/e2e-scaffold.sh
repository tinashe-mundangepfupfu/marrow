#!/usr/bin/env bash
# Follow the README of a freshly generated project, from `marrow init` to a running operator, in a
# disposable kind cluster. The commands come from the README itself, so a broken README fails here.
# In the same cluster, compare CRDs made from Blood types with what an operator decodes.
# Then add webhooks and follow the README again in a second cluster, with a certificate in a Secret,
# and install the same project with its Helm chart in another namespace.
# Last, do both with cert-manager in a third cluster, and renew the certificates during writes.
#   scripts/e2e-scaffold.sh [marrow CLI]   (default: build one; 5 to 10 minutes)
# CERT_MANAGER is the cert-manager.yaml that ci-tools.sh pins (default: fetch it).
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
            k logs -l "app.kubernetes.io/name=$name-webhook" --prefix --tail=60 || true
            k get validatingwebhookconfigurations,mutatingwebhookconfigurations || true
            k get certificates.cert-manager.io,pods --all-namespaces || true
            k get events --sort-by=.metadata.creationTimestamp | tail -20 || true
        fi
        kind delete cluster --name "$name" --kubeconfig "$KUBECONFIG" || rc=1
    fi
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
if [[ -z ${CERT_MANAGER:-} ]]; then
    RUNNER_TEMP="$tmp" GITHUB_PATH=/dev/null GITHUB_ENV="$tmp/env" scripts/ci-tools.sh cert-manager
    CERT_MANAGER=$(sed -n 's/^CERT_MANAGER=//p' "$tmp/env")
fi
cert_manager_url=$(grep -o 'https://[^"]*/cert-manager.yaml' scripts/ci-tools.sh)

# Run the one shell block of the project's README that contains $1, exactly as written. $section is
# "main" or the part about cert-manager. The file that ci-tools.sh checked stands for its URL.
steps=0
section=main
readme() {
    echo "== [${SECONDS}s] README: $1"
    python3 - "$project/README.md" "$1" "$section" "$cert_manager_url" "$CERT_MANAGER" > "$tmp/step.sh" <<'PY'
import re, sys
path, wanted, section, url, local = sys.argv[1:]
main, _, cert_manager = open(path).read().partition("\n## Webhooks with cert-manager\n")
text = main if section == "main" else cert_manager
found = [block for block in re.findall(r"^```sh\n(.*?)^```$", text, re.M | re.S) if wanted in block]
if len(found) != 1:
    raise SystemExit(f"expected one README block with {wanted!r}, found {len(found)}")
block = found[0].replace(url, local)
if "https://" in block:
    raise SystemExit("the README names another cert-manager than ci-tools.sh")
print(block, end="")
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
one_leader() { [[ "$(metric leader_election_master_status | grep -c ' 1$')" == 1 ]]; }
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

check 'CRDs made from Blood types, also that of this project'
(cd "$MARROW" && blood build marrow.e2e.schemas.main -o "$tmp/schemas")
python3 "$MARROW/scripts/e2e-schemas/check.py" "kind-$name" "$tmp/schemas"

check 'one leader, and reconciles are counted'
eventually 30 one_leader
metric controller_runtime_reconcile_total | grep -E ' [1-9][0-9]*$'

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

check 'add webhooks, with a rule that the CRD schema does not have'
marrow create webhook --group apps --version v1 --kind Widget --dir "$project"
python3 - "$project/pkg/reconciler/widget_webhook.blood" <<'PY'
import sys
path = sys.argv[1]
text = open(path).read()
old = "    marrow.webhook.handle_validate_with_schema(req_json, widget_spec_schema())?\n"
assert text.count(old) == 1
open(path, "w").write(text.replace(old, """    marrow.webhook.handle_validate<Widget>(req_json) { obj, _old, _op =>
        if obj.spec.message == "forbidden" {
            marrow.webhook.ValidationDecision.invalid("this message is forbidden")
        } else {
            marrow.webhook.ValidationDecision.allow()
        }
    }?
"""))
PY
readme 'blood pkg lock'
readme 'marrow gen manifests'
readme 'docker build'
mv "$project/deploy" "$project/deploy-without-webhooks"
readme 'scaffold-deployment.py'
readme 'kind create cluster'

configurations() { k get validatingwebhookconfigurations,mutatingwebhookconfigurations -o name | grep "$name" || true; }
# Submit a Widget without storing it. Arguments: message, namespace.
try_widget() {
    k --namespace "${2:-$ns}" create --dry-run=server -o jsonpath='{.spec.message}' -f - 2>&1 <<YAML
apiVersion: apps.acme.test/v1
kind: Widget
metadata: {name: trial}
spec: {message: "$1"}
YAML
}
defaulted() { [[ "$(try_widget '' "${1:-$ns}")" == 'Hello from trial' ]]; }
rejected() { # namespace
    local answer
    if answer=$(try_widget forbidden "${1:-$ns}"); then return 1; fi
    [[ "$answer" == *'"vwidget.apps.acme.test" denied the request'*'this message is forbidden'* ]]
}

check 'installed but not registered: writes pass unchanged'
[[ -z "$(configurations)" ]]
[[ "$(try_widget forbidden)" == forbidden ]]
if k apply -f "$project/deploy/registration/validating.yaml"; then
    echo 'the API server accepted a webhook without a CA' >&2; exit 1
fi
[[ -z "$(configurations)" ]]

# Submit Widgets without a pause until stop_writes, which fails when the API server refused one.
start_writes() { # namespace
    rm -f "$tmp/stop" "$tmp/written" "$tmp/blocked"
    (while [[ -d "$tmp" && ! -e "$tmp/stop" ]]; do
        if answer=$(try_widget hello "${1:-$ns}"); then echo >> "$tmp/written"; else echo "$answer" >> "$tmp/blocked"; fi
    done) &
    writer=$!
}
stop_writes() {
    sleep 3
    touch "$tmp/stop"
    wait "$writer"
    [[ ! -e "$tmp/blocked" ]] || { sort "$tmp/blocked" | uniq -c >&2; echo 'writes failed' >&2; exit 1; }
    echo "$(wc -l < "$tmp/written" | tr -d ' ') writes, none failed"
}

check 'registering blocks no write'
start_writes
readme 'apply -k deploy/registration'
eventually 30 defaulted
eventually 30 rejected
stop_writes

check 'reject and default stored objects, and leave other namespaces alone'
if answer=$(widget bad forbidden 2>&1); then echo 'accepted a forbidden Widget' >&2; exit 1; fi
grep 'this message is forbidden' <<< "$answer"
widget greeting ''
[[ "$(k get "$crd/greeting" -o jsonpath='{.spec.message}')" == 'Hello from greeting' ]]
k wait --for=condition=Ready "$crd/greeting" --timeout=60s
[[ "$(try_widget forbidden default)" == forbidden ]]

check 'webhook down: writes fail, deleting still works'
[[ -n "$(k get "$crd/greeting" -o jsonpath='{.metadata.finalizers[0]}')" ]]
k scale "deployment/$name-webhook" --replicas=0
k wait --for=delete pod -l "app.kubernetes.io/name=$name-webhook" --timeout=60s
if answer=$(try_widget hello); then echo 'accepted without a webhook' >&2; exit 1; fi
grep 'failed calling webhook' <<< "$answer"
k delete "$crd/greeting" --timeout=60s

check 'uninstall: once unregistered, writes no longer need the server'
kubectl --context "kind-$name" delete -k "$project/deploy/registration"
[[ -z "$(configurations)" ]]
writes_pass() { [[ "$(try_widget forbidden)" == forbidden ]]; }
eventually 30 writes_pass
k delete deployment "$name" "$name-webhook"

check 'the Helm chart in another namespace'
hns="$name-helm"
kubectl --context "kind-$name" create namespace "$hns"
chart() {
    helm upgrade --install "$name" "$project/deploy/chart" --kube-context "kind-$name" --namespace "$hns" \
        --skip-crds --wait --timeout 3m "$@"
}
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=$name-webhook" \
    -addext "subjectAltName=DNS:$name-webhook.$hns.svc" -keyout "$tmp/helm.key" -out "$tmp/helm.crt" 2>/dev/null
k --namespace "$hns" create secret tls "$name-webhook-tls" --cert="$tmp/helm.crt" --key="$tmp/helm.key"
registered=(--set webhook.register=true --set-string "webhook.caBundle=$(base64 < "$tmp/helm.crt" | tr -d '\n')")
if answer=$(chart "${registered[@]}" 2>&1); then echo 'registered before the server was ready' >&2; exit 1; fi
grep 'is ready, so registering the webhooks would block writes' <<< "$answer"
chart --set webhook.register=false
[[ "$(try_widget forbidden "$hns")" == forbidden ]]
chart "${registered[@]}"
eventually 30 defaulted "$hns"
eventually 30 rejected "$hns"
remove_chart() {
    helm uninstall "$name" --kube-context "kind-$name" --namespace "$hns" --wait --timeout 2m
    [[ -z "$(configurations)" ]]
    [[ "$(try_widget forbidden "$hns")" == forbidden ]]
}
remove_chart
kind delete cluster --name "$name" --kubeconfig "$KUBECONFIG"

section=cert-manager
steps=0
mv "$project/deploy" "$project/deploy-with-secret"
readme 'scaffold-deployment.py'
readme 'kind create cluster'
# The README says to try again. Here, wait until cert-manager answers, so that it is run once.
cert_manager_answers() {
    k --namespace default create --dry-run=server -f - >/dev/null 2>&1 <<'YAML'
apiVersion: cert-manager.io/v1
kind: Issuer
metadata: {name: trial}
spec: {selfSigned: {}}
YAML
}
eventually 60 cert_manager_answers
readme 'apply -k deploy/config'

check 'cert-manager: registering blocks no write'
[[ "$(try_widget forbidden)" == forbidden ]]
start_writes
readme 'apply -k deploy/registration'
eventually 30 defaulted
eventually 30 rejected
stop_writes
total=$(sed '1,/^## Webhooks with cert-manager$/d' "$project/README.md" | grep -c '^```sh$')
(( steps == total )) || { echo "ran $steps of the $total README blocks about cert-manager" >&2; exit 1; }
if answer=$(widget bad forbidden 2>&1); then echo 'accepted a forbidden Widget' >&2; exit 1; fi
widget greeting ''
[[ "$(k get "$crd/greeting" -o jsonpath='{.spec.message}')" == 'Hello from greeting' ]]
k wait --for=condition=Ready "$crd/greeting" --timeout=60s

check 'cert-manager: renew the serving certificate during writes'
# What `cmctl renew` does. Arguments: certificate, namespace.
renew() {
    local before
    before=$(k --namespace "$2" get secret "$(secret_of "$1")" -o jsonpath='{.data.tls\.crt}')
    k --namespace "$2" patch certificate "$1" --subresource=status --type=json -p "[{\"op\":\"add\",
        \"path\":\"/status/conditions/-\", \"value\":{\"type\":\"Issuing\",\"status\":\"True\",\"reason\":\"ManuallyTriggered\",
        \"message\":\"e2e\",\"lastTransitionTime\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}}]"
    eventually 60 renewed "$1" "$2" "$before"
}
secret_of() { if [[ "$1" == *-ca ]]; then echo "$1"; else echo "$1-tls"; fi; }
renewed() { [[ "$(k --namespace "$2" get secret "$(secret_of "$1")" -o jsonpath='{.data.tls\.crt}')" != "$3" ]]; }
every_server_reloaded() {
    local pod
    for pod in $(k get pods -l "app.kubernetes.io/name=$name-webhook" -o name); do
        k logs "$pod" | grep 'certificate reloaded' >/dev/null || return 1
    done
}
start_writes
renew "$name-webhook" "$ns"
# The kubelet needs up to a minute or two to update the mounted Secret.
eventually 240 every_server_reloaded
stop_writes
rejected

check 'cert-manager: uninstall'
k delete "$crd/greeting" --timeout=60s
kubectl --context "kind-$name" delete -k "$project/deploy/registration"
eventually 30 writes_pass
kubectl --context "kind-$name" delete -k "$project/deploy/config" --timeout=120s

check 'cert-manager: the Helm chart, also after a new CA'
kubectl --context "kind-$name" apply -f "$project/deploy/config/$crd.yaml"
kubectl --context "kind-$name" wait --for=condition=Established "crd/$crd" --timeout=60s
kubectl --context "kind-$name" create namespace "$hns"
chart --set webhook.register=false
helm_ca() { k --namespace "$hns" get secret "$name-webhook-tls" -o jsonpath='{.data.ca\.crt}'; }
registered=(--set webhook.register=true --set-string "webhook.caBundle=$(helm_ca)")
start_writes "$hns"
chart "${registered[@]}"
eventually 30 defaulted "$hns"
eventually 30 rejected "$hns"
renew "$name-webhook-ca" "$hns"
renew "$name-webhook" "$hns"
trusts_both() {
    [[ "$(k get "validatingwebhookconfiguration/$name-validating-webhook-configuration-$hns" \
        -o jsonpath='{.webhooks[0].clientConfig.caBundle}' | base64 -d | grep -c 'BEGIN CERTIFICATE')" == 2 ]]
}
eventually 60 trusts_both
chart "${registered[@]}"
trusts_both
stop_writes
remove_chart

echo "PASS: the generated README leads to a running operator with webhooks (${SECONDS}s)"
