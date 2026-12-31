#!/usr/bin/env bash
# Test a local, explicitly tagged Linux image on disposable kind clusters, without a registry.
#   scripts/e2e-kind.sh [installer|helm|webhook|all]   (default: all, one after another)
# installer  dist/install.yaml: one Job per tick, retry after a rejected write, high availability
# helm       the chart (RELEASE_CHART or a fresh package): the same, plus upgrades and one replica
# webhook    the chart with admission webhooks: rejection, defaults, certificate rotation, outage
# Each scenario uses its own cluster, so they can run in parallel.
set -euo pipefail
cd "$(dirname "$0")/.."
export IMG=${IMG:-ghcr.io/tinashe-mundangepfupfu/marrow-cronjob:0.5.0}
case ${1:-all} in
    all) for part in installer helm webhook; do scripts/e2e-kind.sh "$part"; done; exit ;;
    installer|helm|webhook) scenario=$1 ;;
    *) echo "usage: scripts/e2e-kind.sh [installer|helm|webhook|all]" >&2; exit 2 ;;
esac
name=marrow-cronjob
hook=$name-webhook
crd=cronjobs.batch.example.io
chart=charts/$name
[[ "$IMG" =~ ^[a-z0-9._:/-]+:[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ && "${IMG##*:}" != latest ]] ||
    { echo "IMG must be a local image with an explicit non-latest tag" >&2; exit 1; }
docker image inspect "$IMG" --format '{{.Id}} {{.Os}}/{{.Architecture}} user={{.Config.User}}'

# Never depend on or write the developer's current context (including Helm overrides).
tmp=$(mktemp -d)
export KUBECONFIG="$tmp/config"
unset HELM_KUBECONTEXT HELM_KUBEAPISERVER HELM_KUBETOKEN HELM_KUBECAFILE
suffix=$(python3 -c 'import secrets; print(secrets.token_hex(8))')
cluster="marrow-e2e-$suffix"
next="$IMG-next-$suffix"
probe="marrow-e2e-probe:$suffix"  # The image of the operator has no shell and no openssl.
ns=marrow-system
sampler=
k() { kubectl --context "kind-$cluster" --request-timeout=20s -n "$ns" "$@"; }
step() { echo "== [$scenario ${SECONDS}s] $*"; }
die() { echo "FAIL: $*" >&2; exit 1; }
cleanup() {
    rc=$?
    trap - EXIT
    [[ -z "$sampler" ]] || kill "$sampler" 2>/dev/null || true
    # A paused node would make everything below hang.
    docker unpause "$cluster-control-plane" >/dev/null 2>&1 || true
    if (( rc != 0 )); then
        k get pods,deployments,jobs.batch,leases,"$crd" -o wide || true
        for app in "$name" "$hook"; do
            k logs -l "app.kubernetes.io/name=$app" --prefix --tail=60 --pod-running-timeout=5s || true
        done
        k get events --sort-by=.metadata.creationTimestamp | tail -40 || true
    fi
    kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" || rc=1
    docker image rm "$next" "$probe" >/dev/null 2>&1 || true
    rm -rf "$tmp"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Poll a command until it succeeds, for conditions that kubectl wait cannot express.
eventually() {
    local limit=$1 deadline=$((SECONDS + $1))
    shift
    until "$@"; do
        (( SECONDS < deadline )) || { echo "Timed out after ${limit}s: $*" >&2; return 1; }
        sleep 1
    done
}
check_access() {
    local expected=$1 target=$2 answer
    shift 2
    answer=$(kubectl --context "kind-$cluster" --request-timeout=10s auth can-i \
        --as="system:serviceaccount:$ns:$name" -n "$target" "$@") || [[ "$answer" == no ]]
    [[ "$answer" == "$expected" ]] || die "expected $expected for $* in $target, got $answer"
}

# ---- The manager: pods, leadership and ticks --------------------------------------------------

pods() { k get pods -l "app.kubernetes.io/name=$name" -o name | sed 's#^pod/##'; }
# Read each Pod itself. The Service would answer for a random one.
pod_metrics() {
    k --request-timeout=3s get --raw "/api/v1/namespaces/$ns/pods/$1:8081/proxy/metrics" 2>/dev/null
}
leader_pods() {
    local pod
    for pod in $(pods); do
        if pod_metrics "$pod" | grep -Eq '^leader_election_master_status\{.*\} 1$'; then echo "$pod"; fi
    done
}
lease_holder() { k get lease "$name-leader" -o jsonpath='{.spec.holderIdentity}' 2>/dev/null; }
held_by_other_than() {
    local holder
    holder=$(lease_holder) && [[ -n "$holder" && "$holder" != "$1" ]]
}
one_leader_holds_lease() {
    local leaders
    leaders=$(leader_pods) && [[ -n "$leaders" && "$leaders" == "$(lease_holder)" ]]
}
restarts() { k get pod "$1" -o jsonpath='{.status.containerStatuses[0].restartCount}'; }
restarted_since() { (( $(restarts "$1") > $2 )); }
other_pod() { pods | grep -vx "$1"; }
# Records two Pods that both say they lead. The second read excludes a handover between the reads.
sample_leaders() {
    local first
    while true; do
        first=$(leader_pods || true)
        if (( $(grep -c . <<< "$first") > 1 )) && [[ "$first" == "$(leader_pods || true)" ]]; then
            echo "$first" >> "$tmp/two-leaders"
        fi
        echo >> "$tmp/samples"
        sleep 0.5
    done
}
job_count() { k get jobs.batch -l "cronjob=$1" -o name | wc -l | tr -d ' '; }
more_jobs_than() { (( $(job_count "$1") > $2 )); }
wait_next_tick() { eventually 80 more_jobs_than tick "$(job_count tick)"; }
# Every minute since the first Job must have exactly one, up to now.
check_ticks() {
    k get jobs.batch -l cronjob=tick -o json > "$tmp/jobs.json"
    python3 -I - "$tmp/jobs.json" <<'PY'
import datetime, json, sys, time
parse = lambda text: int(datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
rows = sorted((parse(j["metadata"]["annotations"]["batch.example.io/scheduled-at"]),
               parse(j["metadata"]["creationTimestamp"])) for j in json.load(open(sys.argv[1]))["items"])
ticks = [tick for tick, _ in rows]
if ticks != list(range(ticks[0], ticks[0] + 60 * len(ticks), 60)):
    sys.exit(f"FAIL: missed or duplicate ticks, offsets in minutes: {[(t - ticks[0]) / 60 for t in ticks]}")
if time.time() - ticks[-1] > 90:
    sys.exit("FAIL: the last tick has no Job")
print(f"{len(ticks)} consecutive ticks, one Job each, latest start {max(c - t for t, c in rows)}s after its tick")
PY
}

check_installed() {
    local path
    k wait --for=condition=Established "crd/$crd" --timeout=45s
    k rollout status "deployment/$name" --timeout=120s
    [[ "$(k get deployment "$name" -o jsonpath='{.spec.template.spec.containers[0].image}')" == "$IMG" ]]
    check_access yes "$ns" watch "$crd"
    check_access yes "$ns" update "$crd" --subresource=status
    check_access no "$ns" create "$crd"
    check_access no "$ns" update jobs.batch
    check_access yes "$ns" create jobs.batch
    check_access yes "$ns" create events
    check_access yes "$ns" update "leases.coordination.k8s.io/$name-leader"
    check_access no "$ns" update leases.coordination.k8s.io/other
    check_access no "$ns" delete leases.coordination.k8s.io
    check_access no "$ns" get secrets
    check_access no default create jobs.batch
    for path in healthz readyz; do
        k get --raw "/api/v1/namespaces/$ns/services/$name:metrics/proxy/$path" > /dev/null
    done
}
failure_logged() {
    [[ "$(k logs -l "app.kubernetes.io/name=$name" --tail=-1)" == *'reconcile failed'*"$ns/blocked"*'exceeded quota'* ]]
}
# Before check_scheduling, because the quota would also block the Jobs that check_ticks counts.
check_recovery() {
    step 'Recovery from a rejected write without another event'
    k create quota block-jobs --hard=count/jobs.batch=0
    k wait --for=jsonpath='{.status.hard}' quota/block-jobs --timeout=30s
    k create -f - <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: blocked}
spec:
  schedule: "* * * * *"
  jobImage: "$IMG"
  jobCommand: ["/manager", "--version"]
YAML
    eventually 90 failure_logged
    [[ "$(job_count blocked)" == 0 ]]
    k delete quota block-jobs
    eventually 60 more_jobs_than blocked 0
    # The manager must be running to process the finalizer.
    k delete "$crd/blocked" --timeout=60s
}
check_scheduling() {
    local uid job leader pod
    step 'Schema rejection, a real Job and metrics'
    # Server-side schema rejection, not a local client validation failure.
    if k create --validate=false --dry-run=server -f - >"$tmp/invalid" 2>&1 <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: invalid}
spec: {schedule: "* * * * *", failedJobsHistoryLimit: -1}
YAML
    then die "invalid CronJob accepted"; fi
    grep -q 'failedJobsHistoryLimit' "$tmp/invalid"

    # The API server stores the defaults of the type, and accepts a status without times.
    k create -f - <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: sparse}
spec: {schedule: "0 0 1 1 *"}
YAML
    k wait --for=condition=Ready "$crd/sparse" --timeout=60s
    k get "$crd/sparse" -o json | python3 -I -c '
import json, sys
found = json.load(sys.stdin)
wanted = {"schedule": "0 0 1 1 *", "concurrencyPolicy": "Allow", "suspend": False, "successfulJobsHistoryLimit": 3,
          "failedJobsHistoryLimit": 1, "jobImage": "busybox:latest"}
if found["spec"] != wanted: sys.exit("FAIL: defaults " + str(found["spec"]))
if "lastScheduleTime" in found["status"]: sys.exit("FAIL: status " + str(found["status"]))'
    k delete "$crd/sparse" --timeout=60s

    # Use the already loaded runtime image for the child too. No registry pull. Keep every Job, so
    # that check_ticks can count them.
    k create -f - <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: tick}
spec:
  schedule: "* * * * *"
  successfulJobsHistoryLimit: 100
  failedJobsHistoryLimit: 100
  jobImage: "$IMG"
  jobCommand: ["/manager", "--version"]
YAML
    k wait --for=condition=Ready "$crd/tick" --timeout=60s
    uid=$(k get "$crd/tick" -o jsonpath='{.metadata.uid}')
    k wait --for=jsonpath='{.status.lastScheduleTime}' "$crd/tick" --timeout=100s
    job=$(k get jobs.batch -l cronjob=tick -o jsonpath='{.items[0].metadata.name}')
    [[ -n "$uid" && -n "$job" ]]
    [[ "$(k get job "$job" -o jsonpath='{.metadata.ownerReferences[?(@.controller==true)].uid}')" == "$uid" ]]
    k wait --for=condition=Complete "job/$job" --timeout=100s
    k wait --for=jsonpath='{.status.lastSuccessfulTime}' "$crd/tick" --timeout=90s

    eventually 30 one_leader_holds_lease
    leader=$(lease_holder)
    pod_metrics "$leader" > "$tmp/metrics"
    grep -E '^process_resident_memory_bytes |^controller_runtime_reconcile_total|^leader_election_master_status' "$tmp/metrics"
    grep -q '^process_resident_memory_bytes ' "$tmp/metrics"
    grep -q '^controller_runtime_reconcile_time_seconds_count' "$tmp/metrics"
    # An active CronJob ends each reconcile by asking for the next tick, so "success" alone misses it.
    grep -Eq '^controller_runtime_reconcile_total\{.*result="(success|requeue_after)".*\} [1-9]' "$tmp/metrics"
    grep -q '^marrow_informer_last_contact_age_seconds' "$tmp/metrics"
    for pod in $(other_pod "$leader"); do
        pod_metrics "$pod" | grep -E '^leader_election_master_status\{.*\} 0$'
    done
}

# ---- High availability ------------------------------------------------------------------------

# Waits until another replica than pod $1 holds the lease, at most $2 seconds.
measure_takeover() {
    local started=$SECONDS
    eventually "$2" held_by_other_than "$1"
    echo "new leader after about $((SECONDS - started))s"
}
signal_manager() {
    local pod=$1 signal=$2 node id pid
    node=$(k get pod "$pod" -o jsonpath='{.spec.nodeName}')
    id=$(k get pod "$pod" -o jsonpath='{.status.containerStatuses[0].containerID}')
    pid=$(docker exec "$node" crictl inspect -o go-template --template '{{.info.pid}}' "${id#containerd://}")
    [[ "$pid" =~ ^[1-9][0-9]+$ ]]
    docker exec "$node" kill "-$signal" "$pid"
}
budget_allows_one() {
    [[ "$(k get poddisruptionbudget "$name" -o jsonpath='{.spec.minAvailable} {.status.disruptionsAllowed}')" == '1 1' ]]
}
start_ha_checks() {
    step 'Two ready replicas on two nodes, one leader'
    [[ "$(k get deployment "$name" -o jsonpath='{.spec.replicas} {.status.readyReplicas}')" == '2 2' ]]
    [[ "$(k get pods -l "app.kubernetes.io/name=$name" -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort -u | wc -l)" -eq 2 ]]
    eventually 20 budget_allows_one
    sample_leaders &
    sampler=$!
}
finish_ha_checks() {
    kill "$sampler"
    wait "$sampler" 2>/dev/null || true
    sampler=
    [[ ! -s "$tmp/two-leaders" ]] || die "two leaders at once: $(sort -u "$tmp/two-leaders" | xargs)"
    echo "never two leaders in $(wc -l < "$tmp/samples" | tr -d ' ') samples"
    check_ticks
}
check_handovers() {
    local leader standby before
    step 'Graceful stop of the leader'
    leader=$(lease_holder)
    # The finalizer keeps the finished Pod long enough to read its exit code.
    k patch pod "$leader" --type=merge -p '{"metadata":{"finalizers":["marrow.test/exit-code"]}}'
    k delete pod "$leader" --wait=false
    measure_takeover "$leader" 7
    k wait --for=jsonpath='{.status.containerStatuses[0].state.terminated}' "pod/$leader" --timeout=40s
    [[ "$(k get pod "$leader" -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}')" == 0 ]] ||
        die "the leader did not exit with status 0"
    k patch pod "$leader" --type=merge -p '{"metadata":{"finalizers":null}}'
    k rollout status "deployment/$name" --timeout=60s

    step 'Forced deletion of the leader'
    leader=$(lease_holder)
    k delete pod "$leader" --grace-period=0 --force
    measure_takeover "$leader" 60
    k rollout status "deployment/$name" --timeout=60s

    # Even a forced deletion sends SIGTERM first, so only a frozen process stands for a crash.
    step 'Frozen leader, which must stop when it wakes up without the lease'
    eventually 30 one_leader_holds_lease
    leader=$(lease_holder)
    before=$(restarts "$leader")
    signal_manager "$leader" STOP
    measure_takeover "$leader" 40
    signal_manager "$leader" CONT
    eventually 30 restarted_since "$leader" "$before"
    [[ "$(k logs "$leader" --previous)" == *'leadership lost'* ]] || die "no sign that the old leader stopped"
    k rollout status "deployment/$name" --timeout=90s
    eventually 30 one_leader_holds_lease

    step 'API server unreachable for 40 seconds'
    leader=$(lease_holder)
    standby=$(other_pod "$leader")
    before=$(restarts "$standby")
    pods | sort > "$tmp/pods-before"
    docker pause "$cluster-control-plane" > /dev/null
    sleep 40
    docker unpause "$cluster-control-plane" > /dev/null
    eventually 60 k get --raw /readyz > /dev/null
    eventually 60 one_leader_holds_lease
    k rollout status "deployment/$name" --timeout=60s
    pods | sort | diff "$tmp/pods-before" - || die "a Pod was replaced"
    # The leader ends its process when it cannot renew. A standby has nothing to give up.
    [[ "$(restarts "$standby")" == "$before" ]] || die "the standby restarted"
    echo "restarts now: former leader $(restarts "$leader"), former standby $before"
    wait_next_tick
}

blind_pod() {
    k get pods --field-selector spec.serviceAccountName=blind,status.phase=Running \
        -o jsonpath='{.items[*].metadata.name}'
}
blind_pod_running() { [[ -n "$(blind_pod)" ]]; }
# A version that cannot list Jobs, although its Role would let it lead.
check_blind_version() {
    local blind before leader ready deadline
    step 'A version that cannot list Jobs stalls its rollout'
    k create serviceaccount blind
    k create -f - <<YAML
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: blind}
rules:
  - {apiGroups: [batch.example.io], resources: [cronjobs, cronjobs/status, cronjobs/finalizers], verbs: ["*"]}
  - {apiGroups: [coordination.k8s.io], resources: [leases], verbs: [get, create, update]}
  - {apiGroups: [batch], resources: [jobs], verbs: [get, create, delete]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: blind}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: blind}
subjects: [{kind: ServiceAccount, name: blind, namespace: $ns}]
YAML
    k patch deployment "$name" --type=merge -p '{"spec":{"template":{"spec":{"serviceAccountName":"blind"}}}}'
    eventually 60 blind_pod_running
    blind=$(blind_pod)
    # Offer it the lease as well: the replicas that work must take over from each other.
    leader=$(lease_holder)
    k delete pod "$leader" --wait=false
    measure_takeover "$leader" 7
    before=$(job_count tick)
    deadline=$((SECONDS + 150))
    until more_jobs_than tick $((before + 1)); do
        (( SECONDS < deadline )) || die "the working replicas stopped creating Jobs"
        ready=$(k get pod "$blind" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')
        [[ "$ready" == False ]] || die "a replica that cannot list Jobs is ready"
        [[ "$(lease_holder)" != "$blind" ]] || die "a replica that cannot list Jobs leads"
        sleep 1
    done
    if k rollout status "deployment/$name" --timeout=1s; then die "the rollout did not stall"; fi
    k logs "$blind" --tail=3
    k rollout undo "deployment/$name"
    k rollout status "deployment/$name" --timeout=90s
    eventually 30 one_leader_holds_lease
}

suspend_tick() {
    k patch "$crd/tick" --type=merge -p '{"spec":{"suspend":true}}'
    k wait --for=jsonpath='{.status.conditions[?(@.type=="Ready")].reason}'=Suspended "$crd/tick" --timeout=45s
}
check_retained() {
    local resource remaining
    step 'Uninstalling keeps the CRD, custom resources and namespace'
    k get "crd/$crd" "$crd/tick" "namespace/$ns" -o name
    for resource in deployment service role rolebinding serviceaccount poddisruptionbudget; do
        remaining=$(k get "$resource/$name" --ignore-not-found -o name)
        [[ -z "$remaining" ]] || die "unexpected leftover $remaining"
    done
    check_access no "$ns" create jobs.batch
}

# ---- Admission webhooks -----------------------------------------------------------------------

make_certificate() {
    openssl req -x509 -newkey rsa:2048 -nodes -keyout "$tmp/$1.key" -out "$tmp/$1.crt" -days 2 \
        -subj "/CN=$hook.$ns.svc" -addext "subjectAltName=DNS:$hook.$ns.svc" 2>/dev/null
}
base64_line() { base64 < "$1" | tr -d '\n'; }
# Submits a CronJob without storing it. Arguments: name, schedule, namespace, history limit.
try_cronjob() {
    k --namespace "${3:-$ns}" create --dry-run=server -o json -f - 2>&1 <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: $1}
spec: {schedule: "$2", jobImage: " ", successfulJobsHistoryLimit: ${4:-3}}
YAML
}
is_defaulted() { [[ "$(try_cronjob "$1" '0 0 1 1 *')" == *'"jobImage": "busybox:latest"'* ]]; }
is_rejected() {
    local answer
    if answer=$(try_cronjob bad '99 99 * * *'); then return 1; fi
    [[ "$answer" == *'vcronjob.batch.example.io'*"invalid cron expression '99 99 * * *'"* ]]
}
# Defaulting runs before the API server checks the CRD schema, so the webhook has to say what is wrong.
is_out_of_bounds() {
    local answer
    if answer=$(try_cronjob bad '0 0 1 1 *' "$ns" 101); then return 1; fi
    [[ "$answer" == *'"mcronjob.batch.example.io" denied the request'*'self <= 100'* ]]
}
webhooks_reloaded() {
    local pod
    for pod in $(k get pods -l "app.kubernetes.io/name=$hook" -o name); do
        k logs "$pod" | grep 'certificate reloaded' > /dev/null || return 1
    done
}
# Prints "connected" when another Pod reaches the webhook, else "blocked". It uses the address of the
# Service, because a name that does not resolve yet would look blocked too.
probe_webhook() {
    local address
    address=$(k get service "$hook" -o jsonpath='{.spec.clusterIP}')
    [[ -n "$address" ]] || die "the webhook Service has no address"
    k run "$1" --image="$probe" --image-pull-policy=Never --restart=Never --command -- \
        timeout 8 openssl s_client -connect "$address:443" >/dev/null
    k wait --for=jsonpath='{.status.containerStatuses[0].state.terminated}' "pod/$1" --timeout=40s >/dev/null
    if [[ "$(k logs "$1")" == *'BEGIN CERTIFICATE'* ]]; then echo connected; else echo blocked; fi
}
# Removing a NetworkPolicy takes effect a moment later, so try a few times.
probe_connects() {
    local i
    for i in 1 2 3 4 5; do
        [[ "$(probe_webhook "probe-control-$i")" != connected ]] || return 0
        sleep 2
    done
    return 1
}
hook_upgrade() {
    helm upgrade "$name" "${package[0]}" "${opts[@]}" --set-string "webhook.caBundle=$(base64_line "$1")"
}
check_webhooks() {
    local answer failed=0 i
    step 'Rejection and defaults through HTTPS'
    k rollout status "deployment/$hook" --timeout=60s
    eventually 20 is_defaulted sparse
    eventually 20 is_rejected
    is_out_of_bounds || die "no reason for a value outside its bounds: $(try_cronjob bad '0 0 1 1 *' "$ns" 101)"
    answer=$(try_cronjob elsewhere '99 99 * * *' default) || die "a CronJob in another namespace was rejected: $answer"

    step 'NetworkPolicy keeps other Pods out'
    [[ "$(probe_webhook probe-denied)" == blocked ]] || die "a Pod outside allowFrom reached the webhook"
    k delete networkpolicy "$hook"
    probe_connects || die "the probe cannot connect at all, so it proves nothing"

    step 'Rolling restart without a rejected write'
    k rollout restart "deployment/$hook"
    for i in $(seq 60); do
        is_defaulted "roll-$i" || failed=$((failed + 1))
        sleep 0.2
    done
    k rollout status "deployment/$hook" --timeout=90s
    (( failed == 0 )) || die "$failed of 60 writes failed during the restart"

    step 'Certificate and CA rotation'
    cat "$tmp/old.crt" "$tmp/new.crt" > "$tmp/both.crt"
    hook_upgrade "$tmp/both.crt"
    k get networkpolicy "$hook" -o name
    k create secret tls "$hook-tls" --cert="$tmp/new.crt" --key="$tmp/new.key" --dry-run=client -o yaml | k apply -f -
    eventually 180 webhooks_reloaded
    # Only the new certificate passes from here on.
    hook_upgrade "$tmp/new.crt"
    sleep 5
    is_defaulted after-rotation || die "no answer with the new certificate"
    is_rejected || die "no rejection with the new certificate"

    step 'Webhook down: writes fail closed, deletion still works'
    k create -f - <<YAML
apiVersion: batch.example.io/v1
kind: CronJob
metadata: {name: tick}
spec: {schedule: "0 0 1 1 *"}
YAML
    k wait --for=condition=Ready "$crd/tick" --timeout=60s
    [[ "$(k get "$crd/tick" -o jsonpath='{.metadata.finalizers}')" == *cleanup* ]]
    k scale "deployment/$hook" --replicas=0
    k wait --for=delete pod -l "app.kubernetes.io/name=$hook" --timeout=60s
    if answer=$(try_cronjob unchecked '0 0 1 1 *'); then die "accepted without a webhook"; fi
    grep 'failed calling webhook' <<< "$answer"
    k delete "$crd/tick" --timeout=60s
}

# ---- Scenarios --------------------------------------------------------------------------------

if [[ $scenario == webhook ]]; then
    kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 120s
else
    # The manager runs on workers, so the control plane can be paused without freezing it too.
    kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 120s --config - <<YAML
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes: [{role: control-plane}, {role: worker}, {role: worker}]
YAML
    # A second build of the same version: the same files with another image ID.
    container=$(docker create "$IMG")
    docker commit --change 'LABEL marrow.test.build=next' "$container" "$next" >/dev/null
    docker rm "$container" >/dev/null
    kind load docker-image --name "$cluster" "$next"
fi
k version
# kind waits for the control plane only. Both replicas would land on the first worker that is ready.
k wait --for=condition=Ready nodes --all --timeout=120s
kind load docker-image --name "$cluster" "$IMG"
if [[ $scenario == webhook || $scenario == all ]]; then
    { grep -m1 '^FROM debian:' Dockerfile | sed 's/ AS .*//'
      echo 'RUN apt-get update && apt-get install -y --no-install-recommends openssl'; } | docker build --quiet -t "$probe" - >/dev/null
    kind load docker-image --name "$cluster" "$probe"
fi

if [[ $scenario != installer ]]; then
    ns=marrow-helm
    if [[ -n ${RELEASE_CHART:-} ]]; then
        package=("$RELEASE_CHART")
    else
        helm lint "$chart"
        helm package "$chart" --destination "$tmp"
        package=("$tmp"/*.tgz)
    fi
    opts=(--namespace "$ns" --set-string "image.repository=${IMG%:*}" --set-string "image.tag=${IMG##*:}" --set image.pullPolicy=IfNotPresent --wait --timeout 3m)
fi
case $scenario in
installer)
    test -s dist/install.yaml
    step 'Kustomize installer and reapply'
    k apply -f dist/install.yaml
    k apply -f dist/install.yaml
    check_installed
    # The optional webhook manifests share this image. The webhook scenario runs them through Helm.
    k apply --dry-run=server -f dist/webhook.yaml
    check_recovery
    check_scheduling
    start_ha_checks
    check_handovers
    step 'Rolling update to another build'
    k set image "deployment/$name" "manager=$next"
    k rollout status "deployment/$name" --timeout=120s
    wait_next_tick
    check_blind_version
    finish_ha_checks
    suspend_tick
    scripts/bundle.sh --uninstall | k delete --timeout=90s -f -
    check_retained
    ;;
helm)
    step 'Helm in an alternate namespace'
    helm install "$name" "${package[0]}" "${opts[@]}" --create-namespace
    helm upgrade "$name" "${package[0]}" "${opts[@]}" --set-string resources.requests.cpu=25m
    [[ "$(k get deployment "$name" -o jsonpath='{.spec.template.spec.containers[0].resources.requests.cpu}')" == 25m ]]
    check_installed
    check_scheduling
    start_ha_checks
    check_handovers
    step 'Rolling upgrade to another build'
    helm upgrade "$name" "${package[0]}" "${opts[@]}" --set-string "image.tag=${next##*:}"
    [[ "$(k get deployment "$name" -o jsonpath='{.spec.template.spec.containers[0].image}')" == "$next" ]]
    wait_next_tick
    step 'One replica'
    helm upgrade "$name" "${package[0]}" "${opts[@]}" --set replicaCount=1
    [[ -z "$(k get poddisruptionbudget -o name)" ]] || die "a budget would block node drains"
    eventually 60 one_leader_holds_lease
    wait_next_tick
    helm upgrade "$name" "${package[0]}" "${opts[@]}"
    check_blind_version
    finish_ha_checks
    suspend_tick
    helm uninstall "$name" --namespace "$ns" --wait --timeout 2m
    check_retained
    ;;
webhook)
    step 'Helm with admission webhooks'
    make_certificate old
    make_certificate new
    k create namespace "$ns"
    k create secret tls "$hook-tls" --cert="$tmp/old.crt" --key="$tmp/old.key" --save-config
    # The API server runs on this node's network.
    node_ip=$(k get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
    opts+=(--set webhook.enabled=true --set "webhook.allowFrom[0].ipBlock.cidr=$node_ip/32")
    helm install "$name" "${package[0]}" "${opts[@]}" --set-string "webhook.caBundle=$(base64_line "$tmp/old.crt")"
    check_webhooks
    helm uninstall "$name" --namespace "$ns" --wait --timeout 2m
    [[ -z "$(k get validatingwebhookconfigurations,mutatingwebhookconfigurations -o name | grep "$name")" ]] ||
        die "webhook configurations were left behind"
    ;;
esac
echo "PASS: $scenario in ${SECONDS}s"
