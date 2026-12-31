#!/usr/bin/env python3
"""Compare the same CronJob operator written with Marrow and with Kubebuilder.

  bench/bench.py up       create the kind cluster with Prometheus, Loki, Grafana and both operators
  bench/bench.py run      run the benchmark and write bench/results/<time>/report.md
  bench/bench.py down     delete the cluster

Needs Docker, kind, kubectl and Go. The operators have the same manifests, limits, concurrency and
leader election, and only one runs at a time. See bench/README.md.
"""

import argparse
import collections
import datetime
import gzip
import json
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import tarfile
import time
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CLUSTER = "marrow-benchmark"
WORK = HERE / ".work"  # kubeconfig and binaries, not in git
KUBECONFIG = WORK / "kubeconfig"
PROMETHEUS, LOKI, GRAFANA = ("http://127.0.0.1:%d" % port for port in (19090, 13100, 13000))
IMAGES = {"marrow": "marrow-cronjob:bench", "kubebuilder": "kubebuilder-cronjob:bench"}
OPERATORS = tuple(IMAGES)


def sh(*args, stdin=None, capture=False):
    done = subprocess.run([str(a) for a in args], input=stdin, text=True, check=False,
                          stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE if capture else None)
    if done.returncode:
        sys.exit("failed: %s\n%s" % (" ".join(map(str, args)), done.stderr or ""))
    return done.stdout


def kubectl(*args, **kw):
    return sh("kubectl", "--kubeconfig", KUBECONFIG, *args, **kw)


def namespace(operator):
    return "bench-" + operator


def manifests(operator, args):
    """Marrow's own manifests for both, so that everything but the program is the same."""
    rendered = sh("kubectl", "kustomize", ROOT / "config/default", capture=True)
    docs, rest = [], kubectl("create", "--dry-run=client", "-o", "json", "-f", "-", stdin=rendered, capture=True)
    while rest := rest.lstrip():  # One JSON document after the other.
        doc, end = json.JSONDecoder().raw_decode(rest)
        docs.append(doc)
        rest = rest[end:]
    text = json.dumps([d for d in docs if d["kind"] not in ("Namespace", "CustomResourceDefinition", "PodDisruptionBudget")])
    docs = json.loads(text.replace("marrow-system", namespace(operator)))
    for doc in docs:
        if doc["kind"] == "Role" and operator == "kubebuilder":
            # client-go updates objects where Marrow patches them, and uses the newer events API.
            doc["rules"] = [
                {"apiGroups": ["batch.example.io"], "resources": ["cronjobs", "cronjobs/status", "cronjobs/finalizers"],
                 "verbs": ["get", "list", "watch", "update", "patch"]},
                {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["get", "list", "watch", "create", "delete"]},
                {"apiGroups": ["", "events.k8s.io"], "resources": ["events"], "verbs": ["create", "patch"]},
                {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"], "verbs": ["get", "create", "update"]},
            ]
        if doc["kind"] != "Deployment":
            continue
        doc["spec"]["replicas"] = 0
        pod = doc["spec"]["template"]
        pod["metadata"]["labels"]["operator"] = operator
        pod["spec"]["nodeSelector"] = {"bench": "operator"}
        box = pod["spec"]["containers"][0]
        box["image"] = IMAGES[operator]
        box["resources"] = {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"cpu": args.cpu, "memory": args.memory}}
        if operator == "kubebuilder":
            box["args"] = ["--metrics-bind-address=0.0.0.0:8081", "--health-probe-bind-address=0.0.0.0:8082",
                           "--namespace=$(WATCH_NAMESPACE)", "--leader-elect"]
            box["ports"].append({"name": "health", "containerPort": 8082})
            for probe in ("readinessProbe", "livenessProbe"):
                box[probe]["httpGet"]["port"] = "health"
        box["args"].append("--concurrency=%d" % args.concurrency)
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": docs})


def up(args):
    WORK.mkdir(exist_ok=True)
    if CLUSTER in sh("kind", "get", "clusters", capture=True).split():
        print("cluster %s exists, updating it" % CLUSTER)
        sh("kind", "export", "kubeconfig", "--name", CLUSTER, "--kubeconfig", KUBECONFIG)
    else:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--config", HERE / "kind.yaml", "--kubeconfig", KUBECONFIG, "--wait", "120s")
    sh("docker", "build", "-t", IMAGES["marrow"], ROOT)
    sh("docker", "build", "-t", IMAGES["kubebuilder"], HERE / "go")
    sh("go", "build", "-C", HERE / "go", "-o", WORK / "loadgen", "./cmd/loadgen")
    for image in IMAGES.values():
        sh("kind", "load", "docker-image", "--name", CLUSTER, image)
    stack = HERE / "stack"
    kubectl("apply", "-f", stack / "stack.yaml")
    for name, files in (("prometheus", ["prometheus.yml"]), ("loki", ["loki.yaml"]), ("alloy", ["config.alloy"]),
                        ("grafana", ["datasources.yaml", "dashboards.yaml"]), ("dashboards", ["operators.json"])):
        config = kubectl("-n", "observability", "create", "configmap", name, "--dry-run=client", "-o", "json",
                         *("--from-file=%s" % (stack / f) for f in files), capture=True)
        kubectl("apply", "-f", "-", stdin=config)
    kubectl("apply", "-k", ROOT / "config/crd")
    kubectl("wait", "--for=condition=Established", "crd/cronjobs.batch.example.io", "--timeout=60s")
    for operator in OPERATORS:
        kubectl("apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace(operator)}}))
        kubectl("apply", "-f", "-", stdin=manifests(operator, args))
    for app in ("prometheus", "loki", "alloy", "grafana"):
        kubectl("-n", "observability", "rollout", "restart", "deploy/" + app)
        kubectl("-n", "observability", "rollout", "status", "deploy/" + app, "--timeout=300s")
    print("\nGrafana: %s   Prometheus: %s   Loki: %s" % (GRAFANA, PROMETHEUS, LOKI))


def get(url, **query):
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(query), timeout=30) as reply:
        return json.load(reply)["data"]["result"]


def number(url, query, at, required=True):
    result = get(url, query=query, time=at)
    if not result and required:
        sys.exit("no data for " + query)
    return float(result[0]["value"][1]) if result else 0.0


def scrape(operator):
    """The metrics of the operator at this moment: {(name, labels): value}. Counting from one scrape to the
    next is exact. The increase() of Prometheus estimates, and misses what happens before its first scrape."""
    pods = json.loads(kubectl("-n", namespace(operator), "get", "pods", "-l", "operator=" + operator, "-o", "json", capture=True))["items"]
    if not pods:
        return {}
    text = kubectl("get", "--raw", "/api/v1/namespaces/%s/pods/%s:8081/proxy/metrics" % (
        namespace(operator), pods[0]["metadata"]["name"]), capture=True)
    return {(m[1], m[2] or ""): float(m[3]) for m in re.finditer(r"^([a-z_:]+)(\{.*\})? (\S+)$", text, re.M)}


def quantile(grown, metric, q):
    """The upper bound of the bucket that holds the quantile, interpolated as Prometheus does."""
    buckets = collections.Counter()
    for (name, labels), value in grown.items():
        if name == metric + "_bucket":
            le = re.search(r'le="([^"]+)"', labels)[1]
            buckets[float("inf") if le == "+Inf" else float(le)] += value
    total, low, below = buckets.get(float("inf"), 0), 0.0, 0.0
    for le in sorted(buckets):
        if total and buckets[le] >= q * total:
            if le == float("inf") or buckets[le] == below:
                return low
            return low + (le - low) * (q * total - below) / (buckets[le] - below)
        low, below = le, buckets[le]
    return 0.0


def measure(operator, start, end, before, after, required):
    """What the operator, Prometheus and Loki recorded between two times and two scrapes."""
    grown = {key: value - before.get(key, 0.0) for key, value in after.items()}
    count = lambda metric: sum(value for (name, _), value in grown.items() if name == metric)
    time.sleep(max(0.0, end + 6 - time.time()))  # Prometheus scrapes every 2 s and 5 s.
    span = "[%ds]" % max(30, round(end - start))
    # The kubelet updates the figures of a container only every 10 to 20 s, and an increase needs two. The
    # operator rests before each phase, so looking back further adds nothing.
    longer = "[%ds]" % (round(end - start) + 45)
    peak = lambda metric: number(PROMETHEUS + "/api/v1/query", 'max(max_over_time(%s{operator="%s"}%s))' % (metric, operator, span), end + 2, required)
    return {
        "reconciles": count("controller_runtime_reconcile_total"),
        "reconcile_errors": count("controller_runtime_reconcile_errors_total"),
        "queue_p99_secs": quantile(grown, "workqueue_queue_duration_seconds", 0.99),
        "queue_peak": peak("workqueue_depth"),
        "api_requests": count("rest_client_requests_total"),
        "cpu_secs": count("process_cpu_seconds_total"),
        "throttled_secs": number(PROMETHEUS + "/api/v1/query", 'sum(increase(container_cpu_cfs_throttled_seconds_total{operator="%s"}%s))' % (operator, longer), end + 2, required),
        "memory_peak_mb": peak("container_memory_working_set_bytes") / 2**20,
        "rss_peak_mb": max(peak("process_resident_memory_bytes"), after.get(("process_resident_memory_bytes", ""), 0)) / 2**20,
        "log_lines": number(LOKI + "/loki/api/v1/query", 'sum(count_over_time({operator="%s"}%s))' % (operator, span), end + 3, False),  # No lines, no result.
    }


class Run:
    def __init__(self, operator, args):
        self.operator, self.args, self.phases, self.before = operator, args, {}, {}
        self.clocks = time.time() - time.monotonic()

    def loadgen(self, phase, *flags):
        done = subprocess.Popen([str(WORK / "loadgen"), phase, "-kubeconfig", str(KUBECONFIG), "-ns", namespace(self.operator),
                                 "-jobs", str(self.args.jobs), *map(str, flags)], stdout=subprocess.PIPE, text=True)
        return done

    def finish(self, process):
        text = process.communicate()[0]
        if process.returncode:
            sys.exit("the load generator failed")
        result = json.loads(text)
        if result.get("errors") or result.get("rate_reached", 1e9) < 0.95 * result.get("rate", 0):
            sys.exit("the load generator could not make all changes in time: %s" % text)
        return result

    def keep(self, name, result):
        # The monotonic clock of macOS and Linux stands still while the computer sleeps.
        if abs((time.time() - time.monotonic()) - self.clocks) > 2:
            sys.exit("the computer slept during %s" % name)
        after = scrape(self.operator)
        cpu = ("process_cpu_seconds_total", "")
        if after.get(cpu, 0) < self.before.get(cpu, 0):
            sys.exit("%s restarted during %s, so its counts mean nothing" % (self.operator, name))
        result.update(measure(self.operator, result["start"], result["end"], self.before, after,
                              required=name != "start"))  # That is too short for Prometheus. The report uses none of it.
        self.before = scrape(self.operator)  # Not `after`: waiting for Prometheus belongs to no phase.
        self.phases[name] = result
        latency = result.get("latency") or {}
        print("  %-10s p50 %6.0f ms  p99 %6.0f ms  left %4d  %5.0f reconciles/s  %4.2f CPU  %4.0f MB" % (
            name, 1000 * latency.get("p50", 0), 1000 * latency.get("p99", 0), result.get("never_done", 0),
            result["reconciles"] / (result["end"] - result["start"]), result["cpu_secs"] / (result["end"] - result["start"]), result["rss_peak_mb"]), flush=True)
        return result

    def settle(self):
        """Waits until nothing is reconciled any more: Kubernetes updates new Jobs for some time."""
        done = lambda: sum(v for (name, _), v in self.before.items() if name == "controller_runtime_reconcile_total")
        deadline = time.time() + 120
        while time.time() < deadline:
            last = done()
            time.sleep(4)
            self.before = scrape(self.operator)
            if done() == last:
                return
        sys.exit("%s keeps reconciling although nothing changes" % self.operator)

    def scale(self, replicas):
        kubectl("-n", namespace(self.operator), "scale", "deploy/marrow-cronjob", "--replicas=%d" % replicas, capture=True)
        if not replicas:
            kubectl("-n", namespace(self.operator), "wait", "--for=delete", "pod", "-l", "operator=" + self.operator,
                    "--timeout=60s", capture=True)

    def allow_writes(self, allowed):
        """Without them every write of the operator fails with 403. It keeps its watches and its lease:
        an operator that loses the lease stops, as it should, and then this would measure a restart."""
        kind = ("-n", namespace(self.operator), "role/marrow-cronjob")
        if not allowed:
            self.rules = json.loads(kubectl("get", *kind, "-o", "json", capture=True))["rules"]
        rules = self.rules if allowed else [
            dict(r, verbs=verbs) for r in self.rules
            if (verbs := [v for v in r["verbs"] if v in ("get", "list", "watch") or "leases" in r["resources"]])]
        kubectl("patch", *kind, "--type=merge", "-p", json.dumps({"rules": rules}), capture=True)

    def all(self):
        a = self.args
        print("%s:" % self.operator, flush=True)
        self.scale(0)
        self.before = {}  # The operator starts with this run, so its first phase counts from zero.
        # controller-runtime keeps its lease when it stops, and the next start would wait 15 seconds for it.
        kubectl("-n", namespace(self.operator), "delete", "lease", "--all", capture=True)
        self.finish(self.loadgen("clean"))
        self.finish(self.loadgen("seed", "-objects", a.objects))
        time.sleep(3)
        # Counts from the moment the Deployment is scaled up: scheduling, start, election, list, reconcile.
        waiting = self.loadgen("wait", "-drain", 180)
        self.scale(1)
        if self.keep("start", self.finish(waiting))["missing"]:
            sys.exit("%s never made every object Ready" % self.operator)
        self.settle()
        begin = time.time()
        time.sleep(a.secs)
        self.keep("idle", {"start": begin, "end": time.time()})
        for rate in a.rates:
            self.settle()
            result = self.keep("update-%d" % rate, self.finish(self.loadgen("update", "-rate", rate, "-secs", a.secs)))
            if result["never_done"]:
                break  # It cannot keep up, so a higher rate shows nothing new.
        self.settle()
        self.keep("churn", self.finish(self.loadgen("churn", "-rate", a.churn_rate, "-secs", a.secs)))
        self.settle()
        load = self.loadgen("update", "-rate", a.churn_rate, "-secs", a.secs, "-drain", 180)
        time.sleep(a.secs / 4)
        self.allow_writes(False)
        time.sleep(a.secs / 2)
        self.allow_writes(True)
        restored = time.time()
        outage = self.finish(load)
        outage["recovery_secs"] = max(0.0, outage["end"] - restored)
        self.keep("outage", outage)
        restarts = kubectl("-n", namespace(self.operator), "get", "pods", "-l", "operator=" + self.operator, "-o",
                           "jsonpath={.items[*].status.containerStatuses[*].restartCount}", capture=True)
        self.phases["restarts"] = sum(map(int, restarts.split()))
        self.scale(0)
        return self.phases


ROWS = [  # phase, what, value, format, better: -1 lower, 1 higher
    ("start", "From start until all objects are Ready", lambda p: p["end"] - p["start"], "%.1f s"),
    ("start", "CPU time for that", lambda p: p["cpu_secs"], "%.2f s"),
    ("start", "Peak memory", lambda p: p["rss_peak_mb"], "%.0f MiB"),
    ("idle", "CPU, in thousandths of one", lambda p: 1000 * p["cpu_secs"] / (p["end"] - p["start"]), "%.1f"),
    ("idle", "Memory", lambda p: p["rss_peak_mb"], "%.0f MiB"),
    ("idle", "API requests per minute", lambda p: 60 * p["api_requests"] / (p["end"] - p["start"]), "%.0f"),
]
LOADED = [
    ("Change is live, p50", lambda p: 1000 * p["latency"]["p50"], "%.0f ms"),
    ("Change is live, p99", lambda p: 1000 * p["latency"]["p99"], "%.0f ms"),
    ("Changes left behind", lambda p: p["never_done"], "%.0f"),
    ("API requests per change", lambda p: p["api_requests"] / max(1, p["latency"]["count"]), "%.1f"),
    ("CPU time per 1,000 changes", lambda p: 1000 * p["cpu_secs"] / max(1, p["latency"]["count"]), "%.2f s"),
    ("Peak memory", lambda p: p["rss_peak_mb"], "%.0f MiB"),
    ("Peak memory of the container", lambda p: p["memory_peak_mb"], "%.0f MiB"),
    ("CPU throttled", lambda p: p["throttled_secs"], "%.1f s"),
]


def cell(runs, phase, value, form):
    """The median of all runs, with the smallest and the largest when they differ."""
    values = [value(run[phase]) for run in runs if phase in run]
    if not values:
        return "not reached"
    text = form % statistics.median(values)
    low, high = form % min(values), form % max(values)
    return text if low == high else "%s (%s to %s)" % (text, low.split()[0], high.split()[0])


def report(results, directory):
    runs, info = results["runs"], results["info"]
    lines = ["# Marrow and Kubebuilder, %s" % info["date"], "",
             "The same CronJob operator, %(repeats)d runs each, with %(cpu)s CPU, %(memory)s memory and %(concurrency)d reconciles at a time. "
             "%(objects)d CronJobs with %(jobs)d Jobs each. Every number is the median, with the smallest and largest in brackets." % info, "",
             "Marrow `%(commit)s`, Blood %(blood)s, controller-runtime %(controller_runtime)s, %(go)s, Kubernetes %(kubernetes)s on kind, %(machine)s." % info, ""]

    if info.get("note"):
        lines += [info["note"], ""]

    def table(title, rows, note=""):
        lines.extend(["## " + title, ""] + ([note, ""] if note else []) + ["| | Marrow | Kubebuilder |", "|---|--:|--:|"])
        for phase, what, value, form in rows:
            lines.append("| %s | %s | %s |" % (what, *(cell(runs[o], phase, value, form) for o in OPERATORS)))
        lines.append("")

    table("Start", [r for r in ROWS if r[0] == "start"])
    table("Idle", [r for r in ROWS if r[0] == "idle"])
    for rate in info["rates"]:
        table("%d changes per second" % rate, [("update-%d" % rate, *row) for row in LOADED])
    table("Objects come and go", [("churn", *row) for row in LOADED] + [
        ("churn", "Object is gone, p99", lambda p: 1000 * p["delete_latency"]["p99"], "%.0f ms"),
        ("churn", "Failed reconciles, retried", lambda p: p["reconcile_errors"], "%.0f")],
        "%d per second: half replace an object and its Jobs, half change one." % info["churn_rate"])
    table("Outage", [("outage", "Until everything is live again", lambda p: p["recovery_secs"], "%.1f s"),
                     ("outage", "Failed reconciles", lambda p: p["reconcile_errors"], "%.0f"),
                     ("outage", "API requests", lambda p: p["api_requests"], "%.0f"),
                     ("outage", "Log lines", lambda p: p["log_lines"], "%.0f"),
                     ("outage", "CPU time", lambda p: p["cpu_secs"], "%.2f s"),
                     ("outage", "Peak memory", lambda p: p["rss_peak_mb"], "%.0f MiB")],
          "All writes of the operator fail for %d seconds while %d changes per second go on. Both retry an object after 5 ms, "
          "then after twice as long each time, so the last retry comes about 10 s after the outage, and Marrow's up to 10%% later. "
          "Kubebuilder's logger drops repeated lines, Marrow's does not." % (info["secs"] / 2, info["churn_rate"]))
    lines += ["Image: Marrow %(size_marrow)s. Kubebuilder %(size_kubebuilder)s." % info,
              "Restarts: Marrow %d, Kubebuilder %d." % tuple(sum(r["restarts"] for r in runs[o]) for o in OPERATORS), ""]
    (directory / "report.md").write_text("\n".join(lines))
    print("\n".join(lines))


def image_size(image):
    """What a node downloads and what it then stores. `docker image inspect` can give the sum of both."""
    container = sh("docker", "create", image, "-", capture=True).strip()
    count = lambda *args: subprocess.run(["sh", "-c", '"$@" | wc -c', "sh", *args], check=True, capture_output=True, text=True).stdout
    unpacked = int(count("docker", "export", container))
    sh("docker", "rm", container, capture=True)
    download = 0
    with subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE) as saved:
        for member in (archive := tarfile.open(fileobj=saved.stdout, mode="r|")):
            data = archive.extractfile(member).read() if member.isfile() else b""
            # Older Docker versions save the layers without compression.
            download += len(data if data[:2] == b"\x1f\x8b" else gzip.compress(data))
    return "%.1f MB to download, %.0f MB unpacked" % (download / 1e6, unpacked / 1e6)


def run(args):
    now = datetime.datetime.now()
    directory = HERE / "results" / now.strftime("%Y%m%d-%H%M%S")
    mod = (HERE / "go/go.mod").read_text()
    results = {"info": {
        "date": now.strftime("%Y-%m-%d"), "repeats": args.repeats, "cpu": args.cpu, "memory": args.memory, "jobs": args.jobs,
        "concurrency": args.concurrency, "objects": args.objects, "rates": args.rates, "churn_rate": args.churn_rate, "secs": args.secs,
        "commit": sh("git", "-C", ROOT, "describe", "--always", "--dirty", capture=True).strip(),
        "blood": (ROOT / "workspace.blood").read_text().split('toolchain: "')[1].split('"')[0],
        "controller_runtime": mod.split("sigs.k8s.io/controller-runtime ")[1].split()[0],
        "go": sh("go", "env", "GOVERSION", capture=True).strip(),
        "kubernetes": json.loads(kubectl("version", "-o", "json", capture=True))["serverVersion"]["gitVersion"],
        "machine": "%s, %s CPUs for Docker" % (platform.machine(), sh("docker", "info", "--format", "{{.NCPU}}", capture=True).strip()),
        **{"size_" + o: image_size(IMAGES[o]) for o in OPERATORS},
    }, "runs": {o: [] for o in OPERATORS}}
    for operator in OPERATORS:  # With this run's limits.
        kubectl("apply", "-f", "-", stdin=manifests(operator, args), capture=True)
    directory.mkdir(parents=True)
    for i in range(args.repeats):
        print("run %d of %d" % (i + 1, args.repeats))
        # Take turns at going first, so that a warm API server favours neither.
        for operator in OPERATORS if i % 2 == 0 else OPERATORS[::-1]:
            results["runs"][operator].append(Run(operator, args).all())
            (directory / "results.json").write_text(json.dumps(results, indent=1))
    report(results, directory)
    print("written to %s" % directory)


def down(_args):
    sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KUBECONFIG)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("up", "run", "down", "report"))
    parser.add_argument("results", nargs="?", type=Path, help="for report: a results.json to write again")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--objects", type=int, default=1000)
    parser.add_argument("--jobs", type=int, default=2, help="Jobs that each CronJob owns")
    parser.add_argument("--rates", type=lambda text: [int(r) for r in text.split(",")], default=[50, 100, 200, 400])
    parser.add_argument("--churn-rate", type=int, default=50)
    parser.add_argument("--secs", type=int, default=30, help="length of each phase")
    parser.add_argument("--cpu", default="500m")
    parser.add_argument("--memory", default="512Mi")
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args()
    if args.command == "report":
        report(json.loads(args.results.read_text()), args.results.parent)
    else:
        {"up": up, "run": run, "down": down}[args.command](args)


if __name__ == "__main__":
    main()
