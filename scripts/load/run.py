"""Load and soak runs for the CronJob manager against scripts/load/fake_api.py.

  make manager
  python3 scripts/load/run.py scale --objects 5000 --max-cpu-secs 10
  python3 scripts/load/run.py soak --minutes 5

No cluster is needed. The manager and the fake API talk over real HTTPS on loopback.
Exit status: 0 passed, 1 a limit was exceeded or the manager failed, 2 wrong usage.
"""

import argparse
import collections
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True  # Keep the source tree clean.
import fake_api  # noqa: E402

MB = 1024 * 1024
FAULT_SECS = 3.0


class Failed(Exception):
    pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Manager:
    """The manager process under test."""

    def __init__(self, binary, kubeconfig, log_path):
        self.probe = "127.0.0.1:%d" % free_port()
        self.log_path = log_path
        self.usage = None
        self.status = None
        with open(log_path, "wb") as log:
            self.process = subprocess.Popen(
                [str(binary), "--ffi-tls", "--ns", "default", "--probe-addr", self.probe],
                env=dict(os.environ, KUBECONFIG=str(kubeconfig)), stdout=log, stderr=log,
            )

    def _reap(self, flags):
        # wait4 reports exact CPU and peak RSS without scraping the process while it is measured.
        if self.usage is None:
            pid, status, usage = os.wait4(self.process.pid, flags)
            if pid:
                self.usage = usage
                self.status = self.process.returncode = (
                    -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status))
        return self.usage is not None

    def check_alive(self):
        if self._reap(os.WNOHANG):
            raise Failed("manager exited with status %d" % self.status)

    def get(self, path):
        with urllib.request.urlopen("http://%s%s" % (self.probe, path), timeout=10) as reply:
            return reply.read().decode()

    def wait_ready(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.check_alive()
            try:
                self.get("/readyz")
                return
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        raise Failed("manager was not ready after %d s" % timeout)

    def metrics(self):
        """Values by metric name, summed over labels."""
        out = collections.Counter()
        for line in self.get("/metrics").splitlines():
            match = re.fullmatch(r"([a-z_]+)(?:\{.*\})? (\S+)", line)
            if match:
                out[match.group(1)] += float(match.group(2))
        return out

    def stop(self):
        if not self._reap(os.WNOHANG):
            self.process.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 20
            while not self._reap(os.WNOHANG):
                if time.monotonic() > deadline:
                    self.process.kill()
                    self._reap(0)
                    break
                time.sleep(0.05)

    def cpu_secs(self):
        return self.usage.ru_utime + self.usage.ru_stime

    def peak_rss(self):
        # Darwin reports bytes, Linux kilobytes.
        return self.usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)


def wait_converged(cluster, manager, timeout):
    deadline = time.monotonic() + timeout
    while cluster.unready:
        manager.check_alive()
        if time.monotonic() > deadline:
            raise Failed("%d objects were not Ready after %d s" % (len(cluster.unready), timeout))
        time.sleep(0.05)


def scale(args, cluster, start_manager):
    def load():
        for i in range(args.objects):
            fake_api.create_cronjob(cluster, "cj-%05d" % i, args.jobs_per_object)

    if not args.live:
        load()
    started = time.monotonic()
    manager = start_manager()
    try:
        if args.live:
            manager.wait_ready(30)
            started = time.monotonic()
            load()
        wait_converged(cluster, manager, args.timeout)
        elapsed = time.monotonic() - started
        scrape_ms = []
        for _ in range(args.scrapes):
            before = time.monotonic()
            page = manager.get("/metrics")
            scrape_ms.append((time.monotonic() - before) * 1000)
    finally:
        manager.stop()
    if manager.status != 0:
        raise Failed("manager stopped with status %d" % manager.status)
    if scrape_ms:
        print("/metrics: %d bytes, %.1f ms median, %.1f ms at most" % (
            len(page), statistics.median(scrape_ms), max(scrape_ms)))
    cpu, rss = manager.cpu_secs(), manager.peak_rss() / MB
    print("CronJobs  Jobs    all Ready  manager CPU  peak RSS")
    print("%-9d %-7d %7.1f s  %9.2f s  %5.0f MB" % (
        args.objects, args.objects * args.jobs_per_object, elapsed, cpu, rss))
    print("requests:", ", ".join("%s=%d" % item for item in sorted(cluster.stats.items())))
    if args.max_cpu_secs is not None and cpu > args.max_cpu_secs:
        raise Failed("manager CPU %.2f s is above the limit of %.2f s" % (cpu, args.max_cpu_secs))
    if args.max_rss_mb is not None and rss > args.max_rss_mb:
        raise Failed("peak RSS %.0f MB is above the limit of %.0f MB" % (rss, args.max_rss_mb))


class Churn:
    """Steady load: every step replaces one CronJob, edits one and finishes a Job of another."""

    def __init__(self, cluster, objects, jobs):
        self.cluster = cluster
        self.jobs = jobs
        self.serial = 0
        self.live = collections.deque()
        for _ in range(objects):
            self.add()

    def add(self):
        name = "cj-%06d" % self.serial
        self.serial += 1
        fake_api.create_cronjob(self.cluster, name, self.jobs)
        self.live.append(name)

    def step(self):
        self.cluster.delete(fake_api.CRONJOBS, ("default", self.live.popleft()))
        self.add()
        edited = self.live[self.serial * 7 % len(self.live)]
        self.cluster.write(
            fake_api.CRONJOBS, ("default", edited),
            lambda old: dict(old, spec=dict(old["spec"], startingDeadlineSeconds=self.serial)), False)
        if self.jobs:
            touched = self.live[self.serial * 11 % len(self.live)]
            self.cluster.set_status(
                fake_api.JOBS, ("default", touched + "-0"),
                {"succeeded": 1, "completionTime": fake_api.now()})


def growth_problems(samples):
    """Compare the last quarter with the second one. The first quarter is warm-up."""
    quarter = max(1, len(samples) // 4)
    problems = []
    for name, field, allowed in (("RSS", "rss", 0.10), ("descriptors", "fds", 0.0)):
        before = statistics.median(s[field] for s in samples[quarter:2 * quarter])
        after = statistics.median(s[field] for s in samples[-quarter:])
        if after > before * (1 + allowed):
            problems.append("%s grew from %.1f to %.1f" % (name, before, after))
        print("%-12s second quarter %.1f, last quarter %.1f" % (name, before, after))
    return problems


def soak_sample_secs(minutes, sample_secs):
    """A one-minute run at the default interval leaves one sample in each quarter.
    One extra open file then fails a steady process. Keep three samples in each quarter."""
    span = minutes * 60
    if span / sample_secs < 12:
        return span / 12
    return sample_secs


def soak(args, cluster, start_manager, directory):
    sample_secs = soak_sample_secs(args.minutes, args.sample_secs)
    if args.minutes * 60 < 4 * sample_secs:
        raise Failed("the run is too short: growth needs at least 4 samples")
    churn = Churn(cluster, args.objects, args.jobs_per_object)
    manager = start_manager()
    samples = []
    faults = collections.Counter()
    try:
        manager.wait_ready(30)
        wait_converged(cluster, manager, 60)
        started = time.monotonic()
        end = started + args.minutes * 60
        next_step = started
        next_fault = started + args.fault_secs
        next_sample = started + sample_secs
        print("   time  RSS MB  descriptors  threads  CPU s  reconciles  fault", flush=True)
        last_fault = "-"
        while next_sample <= end + 0.001:
            clock = time.monotonic()
            manager.check_alive()
            if clock >= next_step:
                churn.step()
                next_step += 1 / args.rate
            if clock >= next_fault:
                kind = ("503 burst", "dropped watches", "rotated token")[sum(faults.values()) % 3]
                faults[kind] += 1
                last_fault = kind
                if kind == "503 burst":
                    cluster.fail_for(FAULT_SECS)
                elif kind == "dropped watches":
                    cluster.drop_watches()
                else:
                    token = secrets.token_hex(16)
                    fake_api.write_token(directory, token)
                    cluster.rotate(token)
                next_fault += args.fault_secs
            if clock >= next_sample:
                metrics = manager.metrics()
                sample = {
                    "rss": metrics["process_resident_memory_bytes"] / MB,
                    "fds": metrics["process_open_fds"],
                    "threads": "%d" % metrics["blood_threads"] if "blood_threads" in metrics else "-",  # Linux only
                    "cpu": metrics["process_cpu_seconds_total"],
                }
                if not sample["rss"] or not sample["fds"]:
                    raise Failed("/metrics has no process figures")
                samples.append(sample)
                print("%5d s  %6.1f  %11d  %7s  %5.1f  %10d  %s" % (
                    clock - started, sample["rss"], sample["fds"], sample["threads"], sample["cpu"],
                    metrics["controller_runtime_reconcile_total"], last_fault), flush=True)
                last_fault = "-"
                next_sample += sample_secs
            time.sleep(max(0.0, min(next_step, next_fault, next_sample) - time.monotonic()))
        # Every change made under faults must still have been reconciled.
        wait_converged(cluster, manager, 60)
        with cluster.changed:
            left = len(cluster.table(fake_api.CRONJOBS).objects)
        deadline = time.monotonic() + 60
        while left != args.objects and time.monotonic() < deadline:
            time.sleep(0.1)
            left = len(cluster.table(fake_api.CRONJOBS).objects)
        if left != args.objects:
            raise Failed("%d deleted CronJobs were never cleaned up" % (left - args.objects))
    finally:
        manager.stop()
    print("faults:", ", ".join("%s=%d" % item for item in sorted(faults.items())))
    print("errors sent:", dict(sorted(cluster.errors.items())))
    if manager.status != 0:
        raise Failed("manager stopped with status %d" % manager.status)
    problems = growth_problems(samples)
    if problems:
        raise Failed("; ".join(problems))


def positive(kind):
    def parse(text):
        value = kind(text)
        if value <= 0:
            raise argparse.ArgumentTypeError("must be above 0")
        return value
    return parse


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--manager", type=Path, default=Path("bin/manager"))
    common.add_argument("--jobs-per-object", type=int, default=2)
    common.add_argument("--latency-ms", type=float, default=0.0, help="delay every API reply")
    modes = parser.add_subparsers(dest="mode", required=True)
    one = modes.add_parser("scale", parents=[common], help="time until every CronJob is Ready")
    one.add_argument("--objects", type=positive(int), default=500)
    one.add_argument("--live", action="store_true", help="create the objects after the manager is ready")
    one.add_argument("--timeout", type=positive(float), default=600.0)
    one.add_argument("--scrapes", type=int, default=0,
                     help="time this many reads of /metrics at the end (they add to the CPU figure)")
    one.add_argument("--max-cpu-secs", type=positive(float))
    one.add_argument("--max-rss-mb", type=positive(float))
    two = modes.add_parser("soak", parents=[common], help="steady load with faults, fails on growth")
    two.add_argument("--minutes", type=positive(float), default=5.0)
    two.add_argument("--objects", type=positive(int), default=200)
    two.add_argument("--rate", type=positive(float), default=5.0, help="changes per second")
    two.add_argument("--sample-secs", type=positive(float), default=10.0)
    two.add_argument("--fault-secs", type=positive(float), default=15.0, help="time between faults")
    args = parser.parse_args()
    if not args.manager.is_file():
        parser.error("%s not found; run 'make manager' first" % args.manager)

    with tempfile.TemporaryDirectory(prefix="marrow-load-") as tmp:
        directory = Path(tmp)
        cluster, server, kubeconfig = fake_api.start(directory, args.latency_ms / 1000)
        log = directory / "manager.log"
        start_manager = lambda: Manager(args.manager.resolve(), kubeconfig, log)
        try:
            if args.mode == "scale":
                scale(args, cluster, start_manager)
            else:
                soak(args, cluster, start_manager, directory)
        except (Failed, OSError) as err:
            print("FAIL: %s" % err, file=sys.stderr)
            if log.exists():
                print("\n".join(log.read_text(errors="replace").splitlines()[-20:]), file=sys.stderr)
            return 1
        finally:
            server.shutdown()
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
