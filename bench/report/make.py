#!/usr/bin/env python3
"""Make the report from the results of a benchmark run.

  bench/report/make.py series bench/results/<time>/results.json   read the time series from Prometheus, into results.json
  bench/report/make.py page   bench/RESULTS.json FILE.html        write the page
  bench/report/make.py test                                       check, lint and test the Blood code

text.json holds the words and the marks in the screenshots. They belong to one run, so check them after a new one.
Blood draws the page: `view` as WebAssembly for the browser, and `page` as a program on this computer.
"page" needs Blood and Docker. "series" needs the cluster of the run, before `bench.py down`.
"""

import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
OPERATORS = ("marrow", "kubebuilder")
STEP = 2  # seconds, as often as Prometheus reads the operators
# Prometheus repeats the last value of a stopped container for 5 minutes, but not in max_over_time.
LINES = [  # tab, title, unit, decimals, query, divisor
    ("CPU", "CPUs in use by the operator. The limit is half a CPU.", "CPU", 3, 'sum(rate(process_cpu_seconds_total{job="operators",operator="%s"}[8s]))', 1),
    ("Memory", "Memory of the process", "MiB", 0, 'max(process_resident_memory_bytes{job="operators",operator="%s"})', 2**20),
    ("Container", "Memory of the container, which also counts cached files", "MiB", 0, 'max(max_over_time(container_memory_working_set_bytes{operator="%s"}[20s]))', 2**20),
    ("Reconciles", "Reconciles per second", "per second", 0, 'sum(rate(controller_runtime_reconcile_total{operator="%s"}[8s]))', 1),
    ("API requests", "Requests to the Kubernetes API per second", "per second", 0, 'sum(rate(rest_client_requests_total{operator="%s"}[8s]))', 1),
]


def phases(info):
    """Without the start, which lasts two seconds."""
    return [("idle", "Idle")] + [("update-%d" % r, "%d changes/s" % r) for r in info["rates"]] + [("churn", "Come and go"), ("outage", "Outage")]


def series(path):
    results = json.loads(path.read_text())
    out = {}
    for _, _, _, _, query, _ in LINES:
        out[query] = {}
        for operator in OPERATORS:
            for run, data in enumerate(results["runs"][operator]):
                for phase, _ in phases(results["info"]):
                    if phase not in data:
                        continue
                    url = "http://127.0.0.1:19090/api/v1/query_range?" + urllib.parse.urlencode(
                        {"query": query % operator, "start": data[phase]["start"], "end": data[phase]["end"], "step": STEP})
                    with urllib.request.urlopen(url, timeout=30) as reply:
                        found = json.load(reply)["data"]["result"]
                    if not found:
                        sys.exit("Prometheus has nothing for %s in %s" % (query % operator, phase))
                    values = {round((float(t) - data[phase]["start"]) / STEP): float(v) for t, v in found[0]["values"]}
                    out[query]["%s/%d/%s" % (operator, run, phase)] = [round(values[i], 5) if i in values else -1 for i in range(max(values) + 1)]
    results["series"] = out
    path.write_text(json.dumps(results, indent=1))


def timeline(results):
    """The median of all runs at each moment since a phase began. A phase is as long as its shortest run."""
    marks, length, begin = [], {}, 0
    names = phases(results["info"])
    count = len(results["runs"]["marrow"])
    some = next(iter(results["series"].values()))
    for phase, name in names:
        length[phase] = min(len(some["%s/%d/%s" % (o, run, phase)]) for o in OPERATORS for run in range(count))
        marks.append({"name": name, "begin": begin, "end": begin + length[phase]})
        begin += length[phase]
    lines = []
    for tab, title, unit, digits, query, divisor in LINES:
        line = {"tab": tab, "title": title, "unit": unit, "digits": digits}
        for operator in OPERATORS:
            values = []
            for phase, _ in names:
                runs = [results["series"][query]["%s/%d/%s" % (operator, run, phase)] for run in range(count)]
                for i in range(length[phase]):
                    known = [r[i] for r in runs if i < len(r) and r[i] >= 0]
                    values.append(round(statistics.median(known) / divisor, digits + 1) if known else -1)
            line[operator] = values
        lines.append(line)
    return marks, lines


def measure(results, name, phase, value, form, why_not=""):
    """Names a better one only when no run of one operator reaches into the range of the other, and the
    difference is 5% or more. `why_not` says why a measurement is no contest at all."""
    cells, spans = {}, {}
    for operator in OPERATORS:
        values = [value(run[phase]) for run in results["runs"][operator]]
        low, high = form % min(values), form % max(values)
        cells[operator] = {"value": statistics.median(values), "text": form % statistics.median(values),
                           "range": "" if low == high else "%s to %s" % (low.split()[0], high.split()[0])}
        spans[operator] = (float(low.split()[0]), float(high.split()[0]))
    better, ratio = "", "no clear difference"
    if why_not:
        ratio = why_not
    elif cells["marrow"]["text"] == cells["kubebuilder"]["text"]:
        ratio = "the same"
    else:
        for one, other in (OPERATORS, OPERATORS[::-1]):
            part = 100 * (1 - cells[one]["value"] / (cells[other]["value"] or 1))
            if spans[one][1] < spans[other][0] and part >= 5:
                better, ratio = one, "%s: %.0f%% less" % (one.capitalize(), part)
    return dict(cells, name=name, better=better, ratio=ratio)


def groups(results):
    info = results["info"]
    secs = lambda p: p["end"] - p["start"]
    per_1000 = lambda p: 1000 * p["cpu_secs"] / p["latency"]["count"]
    memory = ("Memory of the process, peak", lambda p: p["rss_peak_mb"], "%.0f MiB")
    out = [("Start", "start", "%d CronJobs exist already. The operator starts and works through all of them." % info["objects"], [
        ("Until all are Ready", secs, "%.1f s"), ("CPU time for that", lambda p: p["cpu_secs"], "%.2f s"), memory]),
        ("Idle", "idle", "Nothing changes. What does it cost to wait?", [
            ("CPU, in thousandths of one", lambda p: 1000 * p["cpu_secs"] / secs(p), "%.1f"), memory,
            ("API requests per minute", lambda p: 60 * p["api_requests"] / secs(p), "%.0f")])]
    for rate in info["rates"]:
        out.append(("%d/s" % rate, "update-%d" % rate, "%d of the objects change each second. Live means that the status shows the change." % rate, [
            ("Half of the changes are live after", lambda p: 1000 * p["latency"]["p50"], "%.1f ms"),
            ("99% of the changes are live after", lambda p: 1000 * p["latency"]["p99"], "%.0f ms"),
            ("CPU time for 1,000 changes", per_1000, "%.2f s"), memory,
            ("Memory of the container, peak", lambda p: p["memory_peak_mb"], "%.0f MiB")]))
    out.append(("Come and go", "churn", "%d changes each second. Half replace an object and its Jobs." % info["churn_rate"], [
        ("99% of the changes are live after", lambda p: 1000 * p["latency"]["p99"], "%.0f ms"),
        ("99% of the deleted objects are gone after", lambda p: 1000 * p["delete_latency"]["p99"], "%.0f ms"),
        ("CPU time for 1,000 changes", per_1000, "%.2f s"),
        ("API requests per change", lambda p: p["api_requests"] / p["latency"]["count"], "%.1f"),
        ("Failed reconciles, retried", lambda p: p["reconcile_errors"], "%.0f", "harmless update conflicts"), memory]))
    out.append(("Outage", "outage", "All writes fail for %d seconds, while changes go on. Both use the same retry delays, which decide how fast all is live again." % (info["secs"] / 2), [
        ("CPU time, outage and recovery", lambda p: p["cpu_secs"], "%.2f s"),
        ("API requests", lambda p: p["api_requests"], "%.0f"), memory,
        ("Until everything is live again", lambda p: p["recovery_secs"], "%.1f s", "set by the retry delays"),
        ("Log lines", lambda p: p["log_lines"], "%.0f", "Kubebuilder's logger drops repeats")]))
    done = [{"tab": tab, "title": title, "measures": [measure(results, m[0], phase, *m[1:]) for m in rows]} for tab, phase, title, rows in out]
    sizes = []
    for i, name in ((0, "To download"), (3, "Unpacked on the node")):
        size = {o: float(info["size_" + o].replace(",", "").split()[0 if i == 0 else 4]) for o in OPERATORS}
        one = min(OPERATORS, key=size.get)
        other = OPERATORS[1 - OPERATORS.index(one)]
        sizes.append(dict({o: {"value": size[o], "text": "%g MB" % size[o], "range": ""} for o in OPERATORS}, name=name, better=one,
                          ratio="%s: %.0f%% less" % (one.capitalize(), 100 * (1 - size[one] / size[other]))))
    return done + [{"tab": "Image", "title": "The container image, for %s." % info["machine"].split(",")[0], "measures": sizes}]


def workspace(directory):
    """The two packages as a workspace. Its Blood version comes from the workspace of Marrow, the only pin."""
    pin = (HERE.parent.parent / "workspace.blood").read_text().split('toolchain: "')[1].split('"')[0]
    for package in ("view", "page"):
        shutil.copytree(HERE / package, directory / package)
    (directory / "workspace.blood").write_text('Workspace {\n    toolchain: "%s"\n    members: ["view", "page"]\n}\n' % pin)


def test():
    with tempfile.TemporaryDirectory() as tmp:
        workspace(Path(tmp).resolve())
        for verb in ("check", "lint", "test"):
            subprocess.run(["blood", verb], cwd=tmp, check=True)


def page(path, target):
    results, text = json.loads(path.read_text()), json.loads((HERE / "text.json").read_text())
    marks, lines = timeline(results)
    info = results["info"]
    out = {
        "title": text["title"], "lead": text["lead"], "stamps": text["stamps"], "fair": text["fair"], "limits": text["limits"],
        "made": "%(date)s · Marrow %(commit)s, Blood %(blood)s · controller-runtime %(controller_runtime)s, %(go)s · Kubernetes %(kubernetes)s on kind · %(machine)s" % info,
        "data": {"groups": groups(results), "phases": marks, "step_secs": STEP, "lines": lines, "shots": text["shots"]},
    }
    with tempfile.TemporaryDirectory(dir=HERE.parent / ".work") as tmp:
        tmp = Path(tmp)
        workspace(tmp / "code")
        (tmp / "page.json").write_text(json.dumps(out, ensure_ascii=False))
        for name in ("style.css", "glue.js"):
            shutil.copy(HERE / name, tmp)
        for shot in text["shots"]:
            shutil.copy(HERE / "shots" / (shot["id"] + ".png"), tmp)
        # WebAssembly needs a Clang with that target and wasm-ld. The build stage of Marrow's image has Blood.
        blood, tools = "marrow-report:blood", "marrow-report:tools"
        subprocess.run(["docker", "build", "-q", "--target", "build", "-t", blood, str(HERE.parent.parent)], check=True)
        subprocess.run(["docker", "build", "-q", "-t", tools, "-"], check=True, text=True,
                       input="FROM %s\nRUN apt-get update && apt-get install -y --no-install-recommends lld\n" % blood)
        subprocess.run(["docker", "run", "--rm", "-v", "%s:/report:ro" % (tmp / "code"), "-v", "%s:/out" % tmp, tools, "sh", "-ec",
                        "cp -r /report /w; cd /w; blood build bench.view.root --cdylib --target wasm32-unknown-unknown --opt z -o /out/view.wasm"], check=True)
        subprocess.run(["blood", "run", "bench.report.main", "--", str(tmp), str(target.resolve())], cwd=tmp / "code", check=True)
    print("written to %s, %.1f MB" % (target, target.stat().st_size / 1e6))


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        test()
    elif len(sys.argv) == 3 and sys.argv[1] == "series":
        series(Path(sys.argv[2]))
    elif len(sys.argv) == 4 and sys.argv[1] == "page":
        page(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        sys.exit(__doc__)
