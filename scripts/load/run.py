"""Load and soak runs for the CronJob manager against scripts/load/fake_api.py.

  make manager
  python3 scripts/load/run.py scale --objects 5000 --max-cpu-secs 10
  python3 scripts/load/run.py soak --minutes 5
  python3 scripts/load/run.py tls
  python3 scripts/load/run.py one-cpu

No cluster is needed. The manager and the fake API talk over real HTTPS on loopback.
Exit status: 0 passed, 1 a limit was exceeded or the manager failed, 2 wrong usage.
"""

import argparse
import atexit
import collections
import concurrent.futures
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import ssl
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

    def __init__(self, binary, kubeconfig, log_path, tls="libcurl", cpus=None):
        self.probe = "127.0.0.1:%d" % free_port()
        self.log_path = log_path
        self.usage = None
        self.status = None
        with open(log_path, "wb") as log:
            self.process = subprocess.Popen(
                [str(binary), {"libcurl": "--ffi-tls", "blood": "--blood-tls"}[tls], "--ns", "default", "--probe-addr", self.probe],
                env=dict(os.environ, KUBECONFIG=str(kubeconfig)), stdout=log, stderr=log,
                # Before the program starts, because it sizes its thread pool then.
                preexec_fn=(lambda: os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:cpus])) if cpus else None,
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


def one_cpu(args):
    """With one CPU the manager takes at most 2.5 times as long as with all of them. It mostly waits for
    the API server, so a larger factor means that something keeps the CPU while it waits."""
    def ready_after(cpus):
        with tempfile.TemporaryDirectory(prefix="marrow-cpu-") as tmp:
            directory = Path(tmp)
            cluster, server, kubeconfig = fake_api.start(directory)
            for i in range(args.objects):
                fake_api.create_cronjob(cluster, "cj-%05d" % i, args.jobs_per_object)
            started = time.monotonic()
            manager = Manager(args.manager.resolve(), kubeconfig, directory / "manager.log", args.tls, cpus)
            try:
                wait_converged(cluster, manager, 120)
                return time.monotonic() - started
            finally:
                manager.stop()
                server.shutdown()

    # The best of three, because other programs can only make a run slower.
    every, one = (min(ready_after(cpus) for _ in range(3)) for cpus in (None, 1))
    print("%d objects Ready after %.1f s with all CPUs and %.1f s with one" % (args.objects, every, one))
    if one > 2.5 * every:
        raise Failed("one CPU takes %.1f times as long" % (one / every))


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
        # Something that leaks raises the highest reading too, not only the one in the middle.
        highest = (max(s[field] for s in part) for part in (samples[quarter:2 * quarter], samples[-quarter:]))
        if after > before * (1 + allowed) and next(highest) < next(highest):
            problems.append("%s grew from %.1f to %.1f" % (name, before, after))
        print("%-12s second quarter %.1f, last quarter %.1f" % (name, before, after))
    return problems


def idle_descriptors(read, first):
    """The fewest open files in a few quick readings. Requests in flight only add to the number, and a
    client that opens a connection for each request adds a different amount every time. A leak stays."""
    fewest = first
    for _ in range(7):
        time.sleep(0.025)
        fewest = min(fewest, read())
    return fewest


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
                    "fds": idle_descriptors(lambda: manager.metrics()["process_open_fds"], metrics["process_open_fds"]),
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


def tls(args):
    """Each TLS client reaches a server it can verify, and sends nothing to one it cannot."""
    if not ssl.HAS_TLSv1_3:
        raise Failed("this Python has no TLS 1.3, which --blood-tls needs: " + ssl.OPENSSL_VERSION)
    # Each client words a refused certificate in its own way, which also shows that the flag chose it.
    reasons = {"libcurl": r"TLS error: libcurl\(60\)", "blood": r"TLS error: .*Error\.Cert"}

    def attempt(client, name, spoil=None, **certificate):
        with tempfile.TemporaryDirectory(prefix="marrow-tls-") as tmp:
            directory = Path(tmp)
            cluster, server, kubeconfig = fake_api.start(directory, **certificate)
            if spoil:
                spoil(directory)
            manager = Manager(args.manager.resolve(), kubeconfig, directory / "manager.log", client)
            try:
                try:
                    manager.wait_ready(20 if name == "valid" else 5)
                    ready = True
                except Failed:
                    ready = False
            finally:
                manager.stop()
                server.shutdown()
            asked = {key: count for key, count in cluster.stats.items() if key != "connection errors"}
            log = (directory / "manager.log").read_text(errors="replace")
        if name == "valid":
            good = ready and asked
        else:
            # The reason has to be the certificate, or the test would show nothing.
            good = not ready and not asked and re.search(reasons[client], log)
        print("%-8s %-11s %s" % (client, name, "ok" if good else "WRONG"))
        if not good:
            raise Failed("%s, %s certificate: ready=%s requests=%s\n%s" % (client, name, ready, asked, log[-2000:]))

    def other_ca(directory):
        with tempfile.TemporaryDirectory() as other:
            fake_api.write_certificate(Path(other))
            shutil.copy(Path(other) / "ca.crt", directory / "ca.crt")

    def refused_at_once(name, message, change):
        """--blood-tls says at startup what it cannot do, instead of failing at every request."""
        with tempfile.TemporaryDirectory(prefix="marrow-tls-") as tmp:
            directory = Path(tmp)
            fake_api.write_certificate(directory)
            fake_api.write_token(directory, "token")
            path = fake_api.write_kubeconfig(directory, 1)
            config = json.loads(path.read_text())
            change(config["clusters"][0]["cluster"], config["users"][0]["user"])
            path.write_text(json.dumps(config))
            done = subprocess.run([str(args.manager.resolve()), "--blood-tls", "--ns", "default"], timeout=20,
                                  env=dict(os.environ, KUBECONFIG=str(path)), capture_output=True, text=True)
        if done.returncode != 1 or message not in done.stderr:
            raise Failed("%s: exit status %d\n%s" % (name, done.returncode, done.stderr[-2000:]))
        print("%-8s %-11s ok" % ("blood", name))

    def client_certificate(cluster, user):
        del user["tokenFile"]
        user.update({"client-certificate": "tls.crt", "client-key": "tls.key"})

    def skip_verify(cluster, user):
        del cluster["certificate-authority"]
        cluster["insecure-skip-tls-verify"] = True

    refused_at_once("client cert", "does not support client certificates", client_certificate)
    refused_at_once("skip verify", "always verifies the server", skip_verify)
    refused_at_once("plain HTTP", "--blood-tls requires an HTTPS server",
                    lambda cluster, user: cluster.update(server="http://127.0.0.1:1"))

    def only_system_ca(directory):
        """The system trusts the server's CA, and the kubeconfig names another one. With the same name as the
        first, the other CA would be found before it, and the test would show nothing."""
        kept = directory / "ca.crt"
        digest = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", str(kept)], check=True, capture_output=True, text=True)
        trusted = Path(system_cas) / (digest.stdout.strip() + ".0")  # The name by which OpenSSL looks it up.
        with open(trusted, "xb") as f:
            f.write(kept.read_bytes())
        atexit.register(trusted.unlink)
        with tempfile.TemporaryDirectory() as other:
            fake_api.write_certificate(Path(other), ca_name="another-ca")
            shutil.copy(Path(other) / "ca.crt", kept)

    cases = [("valid", {}), ("wrong CA", {"spoil": other_ca}), ("wrong name", {"address": "127.0.0.2"}),
             ("expired", {"days": 0, "spoil": lambda directory: time.sleep(2)})]
    system_cas = ssl.get_default_verify_paths().openssl_capath
    if sys.platform == "linux" and os.access(system_cas, os.W_OK):
        cases.append(("system CA", {"spoil": only_system_ca}))
    else:
        print("not checked: a CA that only the system trusts, which needs root on Linux")
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        # Each CA has its own name, or the one in the system would vouch for the servers of other cases.
        for done in [pool.submit(attempt, client, name, **dict({"ca_name": "%s %s" % (client, name)}, **options))
                     for client in ("libcurl", "blood") for name, options in cases]:
            done.result()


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
    common.add_argument("--tls", choices=("libcurl", "blood"), default="libcurl", help="TLS client of the manager")
    common.add_argument("--cpus", type=positive(int), help="CPUs that the manager may use, like a CPU limit (Linux only)")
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
    modes.add_parser("tls", parents=[common], help="which servers each TLS client accepts")
    three = modes.add_parser("one-cpu", parents=[common], help="compare one CPU with all of them (Linux only)")
    three.add_argument("--objects", type=positive(int), default=2000)
    args = parser.parse_args()
    if not args.manager.is_file():
        parser.error("%s not found; run 'make manager' first" % args.manager)
    if (args.cpus or args.mode == "one-cpu") and not hasattr(os, "sched_setaffinity"):
        parser.error("limiting the CPUs needs Linux")
    if args.mode in ("tls", "one-cpu"):
        try:
            tls(args) if args.mode == "tls" else one_cpu(args)
        except (Failed, OSError) as err:
            print("FAIL: %s" % err, file=sys.stderr)
            return 1
        print("PASS")
        return 0

    with tempfile.TemporaryDirectory(prefix="marrow-load-") as tmp:
        directory = Path(tmp)
        cluster, server, kubeconfig = fake_api.start(directory, args.latency_ms / 1000)
        log = directory / "manager.log"
        start_manager = lambda: Manager(args.manager.resolve(), kubeconfig, log, args.tls, args.cpus)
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
