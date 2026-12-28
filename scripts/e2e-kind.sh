#!/usr/bin/env bash
# Test the locally built, explicitly tagged Linux image without a registry.
set -euo pipefail
cd "${GITHUB_WORKSPACE:-$(dirname "$0")/..}"
export IMG=${IMG:-ghcr.io/tinashe-mundangepfupfu/marrow-cronjob:0.3.0}
case ${1:-both} in
    both) scripts/e2e-kind.sh installer; exec scripts/e2e-kind.sh helm ;;
    installer|helm) ;;
    *) echo "usage: scripts/e2e-kind.sh [installer|helm]" >&2; exit 2 ;;
esac
name=marrow-cronjob
crd=cronjobs.batch.example.io
chart=charts/$name
[[ "$IMG" =~ ^[a-z0-9._:/-]+:[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && "${IMG##*:}" != latest ]] ||
    { echo "IMG must be a local image with an explicit non-latest tag" >&2; exit 1; }
docker image inspect "$IMG" --format '{{.Id}} {{.Os}}/{{.Architecture}} user={{.Config.User}}'
test -s dist/install.yaml

# Never depend on or write the developer's current context (including Helm overrides).
tmp=$(mktemp -d)
export KUBECONFIG="$tmp/config"
unset HELM_KUBECONTEXT HELM_KUBEAPISERVER HELM_KUBETOKEN HELM_KUBECAFILE
cluster="marrow-e2e-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
ns=marrow-system
k() { kubectl --context "kind-$cluster" --request-timeout=20s -n "$ns" "$@"; }
cleanup() {
    rc=$?
    trap - EXIT
    if (( rc != 0 )); then
        k get pods,deployments,jobs.batch,"$crd" -o wide || true
        k logs "deployment/$name" --tail=80 --pod-running-timeout=5s || true
        k get events --sort-by=.metadata.creationTimestamp | tail -30 || true
    fi
    kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" || rc=1
    rm -rf "$tmp"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 120s
k version
kind load docker-image --name "$cluster" "$IMG"

check_access() {
    local expected=$1 target=$2 answer
    shift 2
    answer=$(kubectl --context "kind-$cluster" --request-timeout=10s auth can-i \
        --as="system:serviceaccount:$ns:$name" -n "$target" "$@") || [[ "$answer" == no ]]
    [[ "$answer" == "$expected" ]] || { echo "Expected $expected for $* in $target, got $answer" >&2; exit 1; }
}
check_operator() {
    local proxy="/api/v1/namespaces/$ns/services/$name:metrics/proxy" uid job
    k wait --for=condition=Established "crd/$crd" --timeout=45s
    k rollout status "deployment/$name" --timeout=120s
    [[ "$(k get deployment "$name" -o jsonpath='{.spec.template.spec.containers[0].image}')" == "$IMG" ]]
    check_access yes "$ns" watch "$crd"
    check_access yes "$ns" patch "$crd" --subresource=status
    check_access yes "$ns" create jobs.batch
    check_access yes "$ns" create events
    check_access no "$ns" get secrets
    check_access no default create jobs.batch
    for path in healthz readyz; do
        k get --raw "$proxy/$path" > /dev/null
    done

    # Server-side schema rejection, not a local client validation failure.
    if k create --validate=false --dry-run=server -f - >"$tmp/invalid" 2>&1 <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: invalid}
spec: {schedule: "* * * * *", failedJobsHistoryLimit: -1}
YAML
    then echo "Invalid CronJob accepted" >&2; exit 1; fi
    grep -q 'failedJobsHistoryLimit' "$tmp/invalid"

    # Use the already loaded runtime image for the child too. No registry pull.
    k create -f - <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: tick}
spec:
  schedule: "* * * * *"
  jobImage: "$IMG"
  jobCommand: ["/bin/true"]
YAML
    k wait --for=condition=Ready "$crd/tick" --timeout=60s
    uid=$(k get "$crd/tick" -o jsonpath='{.metadata.uid}')
    k wait --for=jsonpath='{.status.lastScheduleTime}' "$crd/tick" --timeout=100s
    job=$(k get jobs.batch -l cronjob=tick -o jsonpath='{.items[0].metadata.name}')
    [[ -n "$uid" && -n "$job" ]]
    [[ "$(k get job "$job" -o jsonpath='{.metadata.ownerReferences[?(@.controller==true)].uid}')" == "$uid" ]]
    k wait --for=condition=Complete "job/$job" --timeout=100s
    k wait --for=jsonpath='{.status.lastSuccessfulTime}' "$crd/tick" --timeout=90s
    k get --raw "$proxy/metrics" > "$tmp/metrics"
    grep -E '^process_resident_memory_bytes |^marrow_reconcile_total' "$tmp/metrics"
    grep -q '^process_resident_memory_bytes ' "$tmp/metrics"
    grep -q '^marrow_reconcile_duration_seconds_count' "$tmp/metrics"
    k patch "$crd/tick" --type=merge -p '{"spec":{"suspend":true}}'
    k wait --for=jsonpath='{.status.conditions[?(@.type=="Ready")].reason}'=Suspended "$crd/tick" --timeout=45s
}
# Poll a command until it succeeds, for conditions that kubectl wait cannot express.
eventually() {
    local limit=$1 deadline=$((SECONDS + $1))
    shift
    until "$@"; do
        (( SECONDS < deadline )) || { echo "Timed out after ${limit}s: $*" >&2; return 1; }
        sleep 1
    done
}
blocked_job_count() { k get jobs.batch -l cronjob=blocked -o name | wc -l | tr -d ' '; }
more_blocked_jobs_than() { (( $(blocked_job_count) > $1 )); }
failure_logged() { [[ "$(k logs "deployment/$name")" == *'reconcile failed'*"$ns/blocked"*'exceeded quota'* ]]; }
lease_holder() { k get lease "$name-leader" -o jsonpath='{.spec.holderIdentity}' 2>/dev/null; }
lease_held_by_other_than() {
    local holder
    holder=$(lease_holder) && [[ -n "$holder" && "$holder" != "$1" ]]
}
check_recovery() {
    local before leader
    echo 'Testing recovery from a rejected write without another event'
    k create quota block-jobs --hard=count/jobs.batch=0
    k wait --for=jsonpath='{.status.hard}' quota/block-jobs --timeout=30s
    k create -f - <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: blocked}
spec:
  schedule: "* * * * *"
  jobImage: "$IMG"
  jobCommand: ["/bin/true"]
YAML
    eventually 90 failure_logged
    [[ "$(blocked_job_count)" == 0 ]]
    k delete quota block-jobs
    eventually 60 more_blocked_jobs_than 0

    echo 'Testing leader election and takeover after a crash'
    k create role "$name-leases" --verb=get,create,update --resource=leases.coordination.k8s.io
    k create rolebinding "$name-leases" --role="$name-leases" --serviceaccount="$ns:$name"
    k patch deployment "$name" --type=json \
        -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--leader-elect"}]'
    k rollout status "deployment/$name" --timeout=120s
    eventually 30 lease_held_by_other_than ''
    leader=$(lease_holder)
    k get "pod/$leader" -o name
    before=$(blocked_job_count)
    k delete "pod/$leader" --grace-period=0 --force
    eventually 60 lease_held_by_other_than "$leader"
    k rollout status "deployment/$name" --timeout=60s
    eventually 90 more_blocked_jobs_than "$before"
    # The manager must be running to process the finalizer.
    k delete "$crd/blocked" --timeout=60s
}
check_retained() {
    local resource
    k get "crd/$crd" "$crd/tick" "namespace/$ns" -o name
    for resource in deployment service role rolebinding serviceaccount; do
        local remaining
        remaining=$(k get "$resource/$name" --ignore-not-found -o name)
        [[ -z "$remaining" ]] || { echo "Unexpected leftover $remaining" >&2; exit 1; }
    done
    check_access no "$ns" create jobs.batch
}

if [[ $1 == installer ]]; then
    echo 'Testing Kustomize installer and reapply'
    kubectl apply -f dist/install.yaml
    kubectl apply -f dist/install.yaml
    check_operator
    check_recovery
    scripts/bundle.sh --uninstall | kubectl delete --timeout=90s -f -
    check_retained

else
    echo 'Testing Helm in an alternate namespace'
    ns=marrow-helm
    if [[ -n ${RELEASE_CHART:-} ]]; then
        package=("$RELEASE_CHART")
    else
        helm lint "$chart"
        helm package "$chart" --destination "$tmp"
        package=("$tmp"/*.tgz)
    fi
    opts=(--namespace "$ns" --set-string "image.repository=${IMG%:*}" --set-string "image.tag=${IMG##*:}" --set image.pullPolicy=IfNotPresent --wait --timeout 3m)
    helm template "$name" "${package[0]}" --namespace "$ns" > "$tmp/rendered.yaml"
    helm install "$name" "${package[0]}" "${opts[@]}" --create-namespace
    helm upgrade "$name" "${package[0]}" "${opts[@]}" --set-string resources.requests.cpu=25m
    [[ "$(k get deployment "$name" -o jsonpath='{.spec.template.spec.containers[0].resources.requests.cpu}')" == 25m ]]
    check_operator
    helm uninstall "$name" --namespace "$ns" --wait --timeout 2m
    check_retained
fi
echo "PASS: $1 reconciled an owned Job and retained user resources"
