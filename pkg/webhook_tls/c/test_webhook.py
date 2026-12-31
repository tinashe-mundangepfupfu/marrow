"""End-to-end tests of the HTTPS webhook binary. Run through scripts/test-webhook-tls.sh.

Usage: test_webhook.py BINARY MODE [TEST...]    MODE: plain, asan, ubsan, or tsan (a label)
       test_webhook.py --attack PORT CA         memory exhaustion against a running server
Certificates and keys are generated in a temporary directory for every run.
"""
import base64
import ctypes
import http.client
import json
import os
import random
import re
import resource
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

BINARY, MODE = sys.argv[1], sys.argv[2]
CLIENT_AUTH = False  # set while the flood tests run again with client certificates required
KEY_UPDATE_FLOOD = "/key_update_flood"  # built from key_update_flood.c by the script
HOST = "127.0.0.1"
OTHER = "127.0.0.2"  # a second client address
VALIDATE = "/validate-batch-v1-cronjob"
MUTATE = "/mutate-batch-v1-cronjob"
TMP = tempfile.mkdtemp(prefix="whtls-")
FINDING = re.compile(r"Sanitizer|runtime error:|blood failure|panic", re.I)


def sh(*args, **kw):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kw)


def path(name):
    return os.path.join(TMP, name)


def make_pair(name, *extra, key=("-newkey", "rsa:2048")):
    sh("openssl", "req", "-x509", *key, "-noenc", "-keyout", path(name + ".key"), "-out", path(name + ".crt"),
       "-subj", "/CN=" + name, "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1", *(extra or ("-days", "2")))


def make_ca(name, *extra):
    sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-noenc", "-keyout", path(name + ".key"),
       "-out", path(name + ".crt"), "-subj", "/CN=" + name, *(extra or ("-days", "2")),
       "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")


def sign_client(name, ca, common_name, usage="clientAuth", dates=("-days", "2"), names=""):
    """A certificate for `common_name`, signed by `ca`, with the given extended key usage and alternative names."""
    sh("openssl", "req", "-new", "-newkey", "rsa:2048", "-noenc", "-keyout", path(name + ".key"),
       "-out", path(name + ".csr"), "-subj", "/CN=" + common_name)
    ext = path(name + ".ext")
    with open(ext, "w") as f:
        f.write("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=" + usage + "\n")
        if names:
            f.write("subjectAltName=" + names + "\n")
    sh("openssl", "x509", "-req", "-in", path(name + ".csr"), "-CA", path(ca + ".crt"), "-CAkey", path(ca + ".key"),
       "-CAcreateserial", "-out", path(name + ".crt"), "-extfile", ext, *dates)


def with_nul(name, source, common_name, ca):
    """Copies the certificate `source` with the "@" of its common name turned into a NUL byte, signed again by `ca`."""
    sh("openssl", "x509", "-in", path(source + ".crt"), "-outform", "DER", "-out", path(name + ".der"))
    with open(path(name + ".der"), "rb") as f:
        der = f.read()
    # SEQUENCE { tbsCertificate, algorithm, signature }, each with a two-byte length. RSA-2048 signs with 256 bytes.
    assert der[:2] == b"\x30\x82" and der[4:6] == b"\x30\x82"
    end = 8 + int.from_bytes(der[6:8], "big")
    name_bytes = common_name.encode()
    assert der[4:end].count(name_bytes) == 1
    tbs = der[4:end].replace(name_bytes, name_bytes.replace(b"@", b"\0"))
    with open(path(name + ".tbs"), "wb") as f:
        f.write(tbs)
    sh("openssl", "dgst", "-sha256", "-sign", path(ca + ".key"), "-out", path(name + ".sig"), path(name + ".tbs"))
    with open(path(name + ".sig"), "rb") as f:
        signature = f.read()
    with open(path(name + ".der"), "wb") as f:
        f.write(der[:4] + tbs + der[end:-256] + signature)
    sh("openssl", "x509", "-inform", "DER", "-in", path(name + ".der"), "-out", path(name + ".crt"))
    shutil.copy(path(source + ".key"), path(name + ".key"))


def install(directory, cert, key):
    """Replaces a file atomically, as the kubelet does for a mounted Secret."""
    for source, target in ((cert, "tls.crt"), (key, "tls.key")):
        if source:
            temporary = os.path.join(directory, "." + target)
            shutil.copy(path(source), temporary)
            os.replace(temporary, os.path.join(directory, target))


def wait_for(check, seconds, what):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out after {seconds} s waiting for {what}")


class ServerFault(Exception):
    """The server crashed, hung, or a sanitizer reported something. Never a matter of speed."""


def refused_start(*args):
    """Runs a server that has to refuse to start, and returns its output."""
    try:
        done = subprocess.run([BINARY, *args], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as error:
        raise ServerFault(f"did not refuse to start: {error}")
    output = done.stdout + done.stderr
    if done.returncode != 1 or FINDING.search(output):
        raise ServerFault(f"exit code {done.returncode} instead of a refusal:\n{output[-12000:]}")
    return output


class Server:
    def __init__(self, cert="a.crt", key="a.key", preexec=None, extra=()):
        self.dir = tempfile.mkdtemp(dir=TMP)
        install(self.dir, cert, key)
        self.log_path = os.path.join(self.dir, "log")
        self.log_file = open(self.log_path, "wb")
        args = [BINARY, "--cert-path", self.dir + "/tls.crt", "--key-path", self.dir + "/tls.key",
                "--bind-addr", HOST + ":0", "--health-addr", HOST + ":0", *extra]
        if CLIENT_AUTH and "--client-ca-path" not in extra:
            shutil.copy(path("client-ca.crt"), self.dir + "/client-ca.crt")
            args += ["--client-ca-path", self.dir + "/client-ca.crt", "--client-names", "apiserver"]
        self.process = subprocess.Popen(
            args, stdout=self.log_file, stderr=self.log_file, preexec_fn=preexec)
        try:
            self.port, self.health_port = map(int, wait_for(self._ports, 60 if MODE == "tsan" else 15, "the listening log line"))
        except AssertionError as error:
            self.process.kill()
            self.process.wait()
            raise ServerFault(f"{error}\n{self.log()}")

    def _ports(self):
        if self.process.poll() is not None:
            raise ServerFault("server exited: " + self.log())
        found = re.search(r"webhook server listening port=(\d+) health_port=(\d+)", self.log())
        return found and found.groups()

    def health(self, timeout=2, request=b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n"):
        """Status of the health port, or None when it does not answer in time."""
        try:
            with socket.create_connection((HOST, self.health_port), timeout=timeout) as sock:
                sock.sendall(request)
                return read_response(sock)[0]
        except (OSError, http.client.HTTPException):
            return None

    def log(self):
        with open(self.log_path, encoding="utf-8", errors="replace") as f:
            return f.read()

    def usage(self):
        base = f"/proc/{self.process.pid}/"
        return len(os.listdir(base + "fd")), len(os.listdir(base + "task"))

    def peak_mib(self):
        with open(f"/proc/{self.process.pid}/status") as f:
            return int(re.search(r"VmHWM:\s+(\d+)", f.read()).group(1)) // 1024

    def cpu_seconds(self):
        with open(f"/proc/{self.process.pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

    # The server gives requests in flight 5 s. The thread sanitizer needs more to wind down.
    def stop(self, limit=30.0 if MODE == "tsan" else 7.0):
        started = time.monotonic()
        self.process.send_signal(signal.SIGTERM)
        return self.finish(limit, started)

    def finish(self, limit, started):
        try:
            code = self.process.wait(timeout=max(0.1, started + limit - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise ServerFault(f"still running {limit} s after SIGTERM:\n{self.log()}")
        log = self.log()
        finding = FINDING.search(log)
        if finding:
            raise ServerFault("sanitizer or runtime finding:\n" + log[max(0, finding.start() - 200):][:12000])
        if code != 0:
            raise ServerFault(f"exit code {code}:\n{log[-3000:]}")
        return time.monotonic() - started

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        if kind is not None and MODE == "tsan" and kind is not ServerFault:
            # The test may only have been too slow. What the server did until then still counts.
            print(self.log()[-4000:], file=sys.stderr)
            self.stop(60)
        elif self.process.poll() is None:
            if kind is None:
                self.stop()
            else:
                print(self.log()[-4000:], file=sys.stderr)
                self.process.kill()
                self.process.wait()


def client_context(ca="a.crt", version=None, alpn=("h2", "http/1.1")):
    context = ssl.create_default_context(cafile=path(ca))
    if version:
        context.minimum_version = context.maximum_version = version
    if alpn:
        context.set_alpn_protocols(list(alpn))
    if CLIENT_AUTH:
        context.load_cert_chain(path("apiserver.crt"), path("apiserver.key"))
    return context


def connect(server, context=None, timeout=30, source=HOST):
    raw = socket.create_connection((HOST, server.port), timeout=timeout, source_address=(source, 0))
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        return (context or client_context()).wrap_socket(raw, server_hostname="localhost")
    except BaseException:
        raw.close()
        raise


def review(uid, schedule="*/5 * * * *", padding=0, **spec):
    cronjob = {
        "apiVersion": "batch.example.io/v1", "kind": "CronJob",
        "metadata": {"name": "demo", "namespace": "default"},
        "spec": {"schedule": schedule, "jobCommand": ["true"], **spec},
    }
    if padding:
        cronjob["metadata"]["annotations"] = {"padding": "x" * padding}
    return json.dumps({
        "apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview",
        "request": {"uid": uid, "operation": "CREATE", "object": cronjob},
    }).encode()


def request_bytes(body, target=VALIDATE):
    return (f"POST {target} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode() + body


def read_response(sock):
    response = http.client.HTTPResponse(sock)
    response.begin()
    return response.status, response.read()


def post(server, body, target=VALIDATE, context=None, timeout=30, source=HOST):
    with connect(server, context, timeout, source) as sock:
        sock.sendall(request_bytes(body, target))
        return read_response(sock)


def check_review(server, uid, context=None, timeout=30, source=HOST):
    status, body = post(server, review(uid), context=context, timeout=timeout, source=source)
    assert status == 200, (status, body[:300])
    answer = json.loads(body)["response"]
    assert answer["uid"] == uid and answer["allowed"] is True, answer


def served_name(server):
    """Common name of the certificate a new connection gets, without verifying it."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with connect(server, context) as sock:
        der = sock.getpeercert(binary_form=True)
    text = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-nameopt", "multiline"],
                          input=der, capture_output=True, check=True).stdout.decode()
    return re.search(r"commonName\s*=\s*(\S+)", text).group(1)


def closed_after(sock, limit):
    """Seconds until the server closes `sock`."""
    started = time.monotonic()
    sock.settimeout(limit)
    try:
        while sock.recv(65536):
            pass
    except (ConnectionError, ssl.SSLError):
        pass
    except TimeoutError:
        raise AssertionError(f"connection still open after {limit} s")
    return time.monotonic() - started


# ---- Tests ----------------------------------------------------------------------------------------

def startup_refusals():
    with open(path("junk"), "w") as f:
        f.write("junk\n")
    with open(path("badpem"), "w") as f:
        f.write("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    with open(path("badkey"), "w") as f:
        f.write("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
    with open(path("badchain.crt"), "w") as f, open(path("a.crt")) as good, open(path("badpem")) as bad:
        f.write(good.read() + bad.read())
    make_pair("expired", "-not_before", "20200101000000Z", "-not_after", "20200102000000Z")
    make_pair("future", "-not_before", "20990101000000Z", "-not_after", "20990102000000Z")
    make_pair("weak", key=("-newkey", "rsa:1024"))
    sh("openssl", "pkey", "-in", path("a.key"), "-aes256", "-passout", "pass:test", "-out", path("encrypted.key"))
    cases = [
        ("missing certificate", None, "a.key", "tls.crt"),
        ("missing key", "a.crt", None, "tls.key"),
        ("garbage certificate", "junk", "a.key", "tls.crt"),
        ("garbage key", "a.crt", "junk", "tls.key"),
        ("malformed certificate", "badpem", "a.key", "certificate is not valid PEM"),
        ("malformed key", "a.crt", "badkey", "not a valid unencrypted PEM key"),
        ("encrypted key", "a.crt", "encrypted.key", "not a valid unencrypted PEM key"),
        ("malformed chain", "badchain.crt", "a.key", "after the first one is malformed"),
        ("mismatched pair", "a.crt", "b.key", "private key does not match the certificate"),
        ("expired", "expired.crt", "expired.key", "certificate has expired on: Jan  2 00:00:00 2020"),
        ("not yet valid", "future.crt", "future.key", "certificate is not valid before: Jan  1"),
        ("weak key", "weak.crt", "weak.key", "key too small"),
    ]
    for name, cert, key, expected in cases:
        directory = tempfile.mkdtemp(dir=TMP)
        install(directory, cert, key)
        output = refused_start("--cert-path", directory + "/tls.crt", "--key-path", directory + "/tls.key",
                               "--bind-addr", HOST + ":0", "--health-addr", HOST + ":0")
        assert expected in output and directory in output, (name, output)
    with Server() as server:
        files = ("--cert-path", server.dir + "/tls.crt", "--key-path", server.dir + "/tls.key")
        output = refused_start(*files, "--bind-addr", f"{HOST}:{server.port}", "--health-addr", HOST + ":0")
        assert "Address already in use" in output, output
        output = refused_start(*files, "--bind-addr", HOST + ":0", "--health-addr", f"{HOST}:{server.health_port}")
        assert f"health address {HOST}:{server.health_port}" in output, output


def protocol():
    for cert, ca in (("a", "a.crt"), ("ec", "ec.crt")):
        with Server(cert + ".crt", cert + ".key") as server:
            for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
                context = client_context(ca, version)
                # The second time the request arrives in small records.
                for uid, step in (("one", 1 << 20), ("two", 50)):
                    with connect(server, context) as sock:
                        assert sock.selected_alpn_protocol() == "http/1.1", sock.selected_alpn_protocol()
                        assert sock.compression() is None
                        assert sock.version() == {771: "TLSv1.2", 772: "TLSv1.3"}[version.value]
                        raw = request_bytes(review(uid))
                        for i in range(0, len(raw), step):
                            sock.sendall(raw[i:i + step])
                        status, body = read_response(sock)
                        assert status == 200 and json.loads(body)["response"]["uid"] == uid
                        assert not sock.session or not sock.session.has_ticket
                check_review(server, "no-alpn", client_context(ca, version, alpn=()))

    with Server() as server:
        def refused(context):
            try:
                connect(server, context).close()
            except ssl.SSLError as error:
                return str(error)
            raise AssertionError("handshake was accepted")

        old = client_context()
        old.set_ciphers("ALL:@SECLEVEL=0")
        old.minimum_version = old.maximum_version = ssl.TLSVersion.TLSv1_1
        assert "PROTOCOL_VERSION" in refused(old).upper(), refused(old)
        static_rsa = client_context(version=ssl.TLSVersion.TLSv1_2)
        static_rsa.set_ciphers("AES128-GCM-SHA256:AES128-SHA")
        assert "HANDSHAKE_FAILURE" in refused(static_rsa).upper()
        assert "NO_APPLICATION_PROTOCOL" in refused(client_context(alpn=("h2",))).upper()

        renegotiate = subprocess.run(
            ["sh", "-c", f"(sleep 1; echo R; sleep 1) | openssl s_client -connect {HOST}:{server.port} -tls1_2"],
            capture_output=True, text=True, timeout=20)
        assert "no renegotiation" in renegotiate.stderr.lower(), renegotiate.stderr

        with socket.create_connection((HOST, server.port), timeout=5) as plain:
            plain.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
            answer = b""
            try:
                while chunk := plain.recv(4096):
                    answer += chunk
            except ConnectionError:
                pass
            assert b"HTTP" not in answer and b"ok" not in answer, answer
        check_review(server, "after-refusals")


def admission():
    with Server() as server:
        with connect(server) as sock:
            sock.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert read_response(sock)[0] == 404
        body = review("type")
        for name, status in (("application/json; charset=utf-8", 200), ("text/plain", 400)):
            with connect(server) as sock:
                sock.sendall(request_bytes(body).replace(b"application/json", name.encode(), 1))
                assert read_response(sock)[0] == status, name
        status, body = post(server, review("bad", schedule="not a schedule"))
        denied = json.loads(body)["response"]
        assert status == 200 and denied["allowed"] is False and denied["uid"] == "bad", denied
        status, body = post(server, review("mutate", jobImage=""), MUTATE)
        answer = json.loads(body)["response"]
        assert status == 200 and answer["allowed"] and answer["patchType"] == "JSONPatch", answer
        assert "busybox" in base64.b64decode(answer["patch"]).decode()


def deep_review():
    """A review nested past what the JSON parser reads still gets a refusal with a reason."""
    nested = "[" * 200 + "0" + "]" * 200
    body = ('{"apiVersion":"admission.k8s.io/v1","kind":"AdmissionReview","request":{"uid":"deep",'
            '"operation":"CREATE","object":{"spec":' + nested + "}}}").encode()
    with Server() as server:
        for target in (VALIDATE, MUTATE):
            status, answer = post(server, body, target)
            refused = json.loads(answer)["response"]
            assert status == 200 and refused["allowed"] is False and refused["uid"] == "deep", (status, answer[:300])
            assert "nesting exceeds maximum depth" in refused["status"]["message"], refused


def handshake_refused(server, context):
    """The TLS handshake fails, and the server sends no HTTP answer."""
    try:
        with connect(server, context) as sock:
            sock.sendall(request_bytes(review("refused-client")))
            answer = b""
            try:
                while chunk := sock.recv(4096):
                    answer += chunk
            except (ConnectionError, ssl.SSLError, TimeoutError):
                pass
            assert b"HTTP" not in answer and b"deep" not in answer and b"refused-client" not in answer, answer
    except (ssl.SSLError, ConnectionError, TimeoutError, OSError):
        pass


def client_context_with(cert, key, ca="a.crt"):
    context = client_context(ca)
    context.load_cert_chain(path(cert), path(key))
    return context


def client_certificates():
    make_ca("client-ca")
    make_ca("other-ca")
    sign_client("apiserver", "client-ca", "apiserver")
    sign_client("stranger", "other-ca", "apiserver")
    sign_client("expired-client", "client-ca", "apiserver",
                dates=("-not_before", "20200101000000Z", "-not_after", "20200102000000Z"))
    sign_client("server-only", "client-ca", "apiserver", usage="serverAuth")
    sign_client("other-name", "client-ca", "someone-else")
    # C reads this name as "apiserver", because a NUL byte ends a string there.
    sign_client("cut-source", "client-ca", "apiserver@evil.example")
    with_nul("cut-name", "cut-source", "apiserver@evil.example", "client-ca")
    sign_client("dns-name", "client-ca", "someone-else", names="DNS:api.example,DNS:apiserver")
    sign_client("second-name", "client-ca", "front-proxy")
    sign_client("email-name", "client-ca", "someone-else", names="email:apiserver,URI:apiserver")
    with open(path("junk-ca"), "w") as f:
        f.write("junk\n")

    directory = tempfile.mkdtemp(dir=TMP)
    install(directory, "a.crt", "a.key")
    output = refused_start("--cert-path", directory + "/tls.crt", "--key-path", directory + "/tls.key",
                           "--bind-addr", HOST + ":0", "--health-addr", HOST + ":0",
                           "--client-ca-path", path("junk-ca"))
    assert "client" in output.lower() or "PEM" in output, output
    # A file that could verify nobody would lock out every caller.
    make_ca("expired-ca", "-not_before", "20200101000000Z", "-not_after", "20200102000000Z")
    with open(path("client-ca.crt")) as f:
        whole = f.read()
    lines = whole.splitlines(keepends=True)
    with open(path("half-broken-ca.crt"), "w") as f:
        f.write(whole + "".join(lines[:2] + lines[4:]))  # the second certificate lacks two lines
    for unusable, reason in (("expired-ca.crt", "has expired"), ("apiserver.crt", "not a CA"),
                             ("half-broken-ca.crt", "not valid PEM")):
        output = refused_start("--cert-path", directory + "/tls.crt", "--key-path", directory + "/tls.key",
                               "--bind-addr", HOST + ":0", "--health-addr", HOST + ":0",
                               "--client-ca-path", path(unusable))
        assert reason in output and "CA certificates that issue" in output, output
    # Names alone check nobody, so the server must not start as if they did.
    output = refused_start("--cert-path", directory + "/tls.crt", "--key-path", directory + "/tls.key",
                           "--bind-addr", HOST + ":0", "--health-addr", HOST + ":0",
                           "--client-names", "apiserver")
    assert "client names need a client CA" in output, output

    ca_copy = tempfile.mkdtemp(dir=TMP)
    shutil.copy(path("client-ca.crt"), ca_copy + "/client-ca.crt")
    metrics_port = free_port()
    with Server(extra=("--client-ca-path", ca_copy + "/client-ca.crt", "--client-names", "apiserver, front-proxy",
                       "--metrics-addr", f"{HOST}:{metrics_port}")) as server:
        assert "client_certificates=\"required\"" in server.log(), server.log()
        wait_for(lambda: server.health() == 200, 2, "health without a client certificate")
        good = client_context_with("apiserver.crt", "apiserver.key")
        check_review(server, "with-cert", context=good)
        for name in ("dns-name", "second-name"):
            check_review(server, name, context=client_context_with(name + ".crt", name + ".key"))

        handshake_refused(server, client_context())  # no certificate
        handshake_refused(server, client_context_with("stranger.crt", "stranger.key"))
        handshake_refused(server, client_context_with("expired-client.crt", "expired-client.key"))
        handshake_refused(server, client_context_with("server-only.crt", "server-only.key"))
        handshake_refused(server, client_context_with("other-name.crt", "other-name.key"))
        handshake_refused(server, client_context_with("cut-name.crt", "cut-name.key"))
        handshake_refused(server, client_context_with("email-name.crt", "email-name.key"))
        # A refusal by name happens after the handshake, and has to show up all the same.
        wait_for(lambda: "client certificate refused from 127.0.0.1" in server.log(), 25, "the refusal in the log")
        check_review(server, "still-good", context=good)

        # A CA the server cannot read leaves the previous one in service and is counted.
        before = metric(metrics_port, "certwatcher_read_certificate_errors_total")
        with open(ca_copy + "/client-ca.crt", "w") as f:
            f.write("not a certificate\n")
        wait_for(lambda: metric(metrics_port, "certwatcher_read_certificate_errors_total") > before, 25,
                 "the bad CA counted as a read error")
        check_review(server, "after-bad-ca", context=good)
        # An expired CA parses, but in place of the working one it would shut out the API server.
        before = metric(metrics_port, "certwatcher_read_certificate_errors_total")
        shutil.copy(path("expired-ca.crt"), ca_copy + "/client-ca.crt")
        wait_for(lambda: "client CA has expired" in server.log(), 25, "the expired CA in the log")
        assert metric(metrics_port, "certwatcher_read_certificate_errors_total") > before
        check_review(server, "after-expired-ca", context=good)

        # The same clients stay valid when the CA file grows by another CA.
        with open(path("client-ca.crt")) as first, open(path("other-ca.crt")) as second:
            bundle = first.read() + second.read()
        stop = threading.Event()
        failed = []

        def load():
            while not stop.is_set():
                try:
                    check_review(server, "during-ca", context=good, timeout=10)
                except Exception as error:
                    failed.append(error)
                    return

        worker = threading.Thread(target=load)
        worker.start()
        with open(ca_copy + "/client-ca.crt", "w") as f:
            f.write(bundle)
        time.sleep(12)
        stop.set()
        worker.join()
        assert not failed, failed
        check_review(server, "after-ca", context=good)
        sign_client("from-other", "other-ca", "apiserver")
        other = client_context_with("from-other.crt", "from-other.key")
        wait_for(lambda: review_allowed(server, other), 20, "a client of the added CA")
        handshake_refused(server, client_context_with("other-name.crt", "other-name.key"))

        # A CA that is taken out of the file is no longer trusted. That is how a leaked one is revoked.
        shutil.copy(path("other-ca.crt"), ca_copy + "/client-ca.crt")
        wait_for(lambda: not review_allowed(server, good), 20, "the removed CA to be refused")
        handshake_refused(server, good)
        check_review(server, "after-removal", context=other)

    # An intermediate CA alone is enough, and trusts nothing else that its root issued.
    sh("openssl", "req", "-new", "-newkey", "rsa:2048", "-noenc", "-keyout", path("middle.key"),
       "-out", path("middle.csr"), "-subj", "/CN=middle")
    with open(path("middle.ext"), "w") as f:
        f.write("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n")
    sh("openssl", "x509", "-req", "-in", path("middle.csr"), "-CA", path("client-ca.crt"), "-CAkey", path("client-ca.key"),
       "-CAcreateserial", "-out", path("middle.crt"), "-extfile", path("middle.ext"), "-days", "2")
    sign_client("from-middle", "middle", "apiserver")
    with Server(extra=("--client-ca-path", path("middle.crt"))) as server:
        check_review(server, "from-middle", context=client_context_with("from-middle.crt", "from-middle.key"))
        handshake_refused(server, good)


def free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def metric(port, name):
    with socket.create_connection((HOST, port), timeout=5) as sock:
        sock.sendall(b"GET /metrics HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        body = b""
        while chunk := sock.recv(65536):
            body += chunk
    text = body.decode()
    found = re.search(rf"^{re.escape(name)} ([0-9.]+)$", text, re.M)
    assert found, text[-500:]
    return float(found.group(1))


def review_allowed(server, context):
    try:
        status, body = post(server, review("named"), context=context, timeout=5)
    except (ssl.SSLError, OSError):
        return False
    return status == 200 and json.loads(body)["response"]["allowed"] is True


def floods_with_client_certificates():
    """The flood tests, again, with every client presenting the certificate the server requires."""
    global CLIENT_AUTH
    if not os.path.exists(path("apiserver.crt")):
        make_ca("client-ca")
        sign_client("apiserver", "client-ca", "apiserver")
    CLIENT_AUTH = True
    try:
        for test in (key_update_flood, idle_clients_make_room, one_source_fills_the_connections, request_budget):
            test()
    finally:
        CLIENT_AUTH = False


class Frozen:
    """Stops one thread of the server, while the others run on."""
    SEIZE, INTERRUPT, DETACH = 0x4206, 0x4207, 17
    libc = ctypes.CDLL(None, use_errno=True)
    libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]

    def __init__(self, thread):
        self.thread = thread

    def call(self, request):
        if self.libc.ptrace(request, self.thread, None, None) != 0:
            raise OSError(ctypes.get_errno(), "ptrace")

    def __enter__(self):
        self.call(self.SEIZE)
        self.call(self.INTERRUPT)
        os.waitpid(self.thread, 0x40000000)  # __WALL, for threads

    def __exit__(self, *_):
        self.call(self.DETACH)


def threads(server):
    """Thread ids and names."""
    base = f"/proc/{server.process.pid}/task/"
    found = {}
    for thread in os.listdir(base):
        with open(f"{base}{thread}/comm") as f:
            found[int(thread)] = f.read().strip()
    return found


def health_port():
    with Server() as server:
        wait_for(lambda: server.health() == 200, 2, "200 once both halves have reported")
        assert server.health(request=b"GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n") == 404
        assert server.health(request=request_bytes(review("x"))) in (404, 413)
        acceptor = [thread for thread, name in threads(server).items() if name == "whtls-accept"]
        with Frozen(acceptor[0]):
            started = time.monotonic()
            wait_for(lambda: server.health() == 503, 14, "503 after the acceptor stopped")
            assert time.monotonic() - started > 8
        wait_for(lambda: server.health() == 200, 3, "200 after the acceptor went on")

        with Frozen(handler_loop(server)):
            wait_for(lambda: server.health() == 503, 14, "503 after the handler loop stopped")
        wait_for(lambda: server.health() == 200, 3, "200 after the handler loop went on")
        check_review(server, "after")


def bodies():
    with Server() as server:
        status, body = post(server, review("large", padding=12_000_000))
        assert status == 200 and json.loads(body)["response"]["uid"] == "large", (status, body[:300])
        # The client sends everything before it reads, so it only sees 413 if the server lingers.
        status, _ = post(server, review("too-large", padding=17_000_000))
        assert status == 413, status
        with open(path("big"), "wb") as f:
            f.write(review("curl", padding=17_000_000))
        done = sh("curl", "-s", "--cacert", path("a.crt"), "-H", "Content-Type: application/json",
                  "--data-binary", "@" + path("big"), "-o", "/dev/null",
                  "-w", "%{http_code}", f"https://localhost:{server.port}{VALIDATE}", "--resolve",
                  f"localhost:{server.port}:{HOST}")
        assert done.stdout == "413", done.stdout
        # curl waits for "100 Continue" before it sends a body of this size.
        with open(path("big"), "wb") as f:
            f.write(review("curl", padding=12_000_000))
        done = sh("curl", "-sv", "--cacert", path("a.crt"), "-H", "Content-Type: application/json",
                  "--data-binary", "@" + path("big"), "-o", "/dev/null",
                  "-H", "Expect: 100-continue", "--expect100-timeout", "20", "-m", "10", "-w", "%{http_code}",
                  f"https://localhost:{server.port}{VALIDATE}", "--resolve", f"localhost:{server.port}:{HOST}")
        assert done.stdout == "200" and "100 Continue" in done.stderr, done.stderr


def clients_that_reuse_connections():
    """The API server keeps connections for reuse unless told otherwise. One that ends without notice
    fails the write that was about to use it, so each answer has to announce it."""
    with Server() as server:
        for size in (0, 20_000, 40_000, 70_000, 300_000, 2_000_000):
            client = http.client.HTTPSConnection(HOST, server.port, context=client_context(), timeout=10)
            for i in range(20):
                client.request("POST", VALIDATE, review(f"reuse-{i}", padding=size),
                               {"Content-Type": "application/json"})
                response = client.getresponse()
                body = response.read()
                assert response.status == 200 and json.loads(body)["response"]["uid"] == f"reuse-{i}"
                if response.will_close:
                    client.close()  # as any HTTP client does; request() then connects again
                time.sleep(0.005)
            client.close()


def unread_client(server, size):
    """Asks for a response of about `size` bytes, which echoes the uid, and does not read it."""
    raw = socket.socket()
    raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    raw.settimeout(30)
    raw.connect((HOST, server.port))
    sock = client_context().wrap_socket(raw, server_hostname="localhost")
    sock.sendall(request_bytes(review("u" * size)))
    return sock


def backpressure():
    """A client that does not read its response must neither block others nor burn CPU."""
    size = 12_000_000
    with Server() as server:
        with unread_client(server, size) as sock:
            time.sleep(1)
            before = server.cpu_seconds()
            time.sleep(2)
            used = server.cpu_seconds() - before
            assert used < 0.5, f"{used} s of CPU in 2 s with a blocked client"
            check_review(server, "next-to-blocked")
            status, body = read_response(sock)
            assert status == 200 and len(json.loads(body)["response"]["uid"]) == size


def hung_up_upstream():
    """The HTTP side has answered and closed while the client still does not read. poll reports that
    hang-up whether asked or not. It takes responses that fill the client's side but fit into the
    loopback buffers; those sizes depend on the kernel, hence the range."""
    with Server() as server:
        baseline = server.usage()
        socks = [unread_client(server, n * 50_000) for n in range(1, 31)]
        time.sleep(1)
        before = server.cpu_seconds()
        time.sleep(2)
        used = server.cpu_seconds() - before
        assert server.usage()[1] > baseline[1], "no connection was left blocked"
        assert used < 0.5, f"{used} s of CPU in 2 s with hung-up peers"
        for sock in socks:
            sock.close()


def hold_bodies(port, context, count, size, stop, prefix=b""):
    """Starts `count` clients that send all but the end of a `size` byte body, again and again."""
    head = (f"POST {VALIDATE} HTTP/1.1\r\nHost: x\r\nContent-Length: {size}\r\n\r\n").encode()

    def attack():
        block = b"x" * 65536
        while not stop.is_set():
            try:
                raw = socket.create_connection((HOST, port), timeout=5)
                with context.wrap_socket(raw, server_hostname="localhost") as sock:
                    sock.sendall(prefix + head)
                    for _ in range(size // len(block) - 1):
                        sock.sendall(block)
                    while not stop.is_set():
                        sock.sendall(b"x")
                        time.sleep(1)
            except (OSError, ssl.SSLError):
                time.sleep(0.05)

    threads = [threading.Thread(target=attack, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    return threads


def small_reviews_during(port, context, seconds):
    """Sends an ordinary review several times a second and returns how many failed, out of how many."""
    class Target:
        pass
    target = Target()
    target.port = port
    failed = sent = 0
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        sent += 1
        try:
            check_review(target, f"small-{sent}", context)
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            failed += 1
            print(f"     small review failed: {error!r}")
        time.sleep(0.1)
    return failed, sent


ATTACKS = [
    ("40 unfinished 16 MiB bodies", 40, 16 << 20, b""),
    ("200 unfinished 7 MiB bodies", 200, 7 << 20, b""),
    # The answer to the small request must not hide the large one behind it.
    ("100 large bodies behind a small request", 100, 16 << 20, request_bytes(review("first"))),
]


def request_budget():
    for name, count, size, prefix in ATTACKS:
        with Server() as server:
            context = client_context()
            stop = threading.Event()
            threads = hold_bodies(server.port, context, count, size, stop, prefix)
            failed, sent = small_reviews_during(server.port, context, 12)
            peak = server.peak_mib()
            stop.set()
            for thread in threads:
                thread.join(20)
            print(f"     {name}: peak {peak} MiB, {failed} of {sent} small reviews failed")
            assert failed == 0
            # Clients of the last attack are closed after their first answer and never get that far.
            assert prefix or "request buffer exhausted" in server.log(), server.log()
            assert MODE != "plain" or peak < 400, f"{peak} MiB"
            status, _ = post(server, review("large-after", padding=12_000_000))
            assert status == 200, status
    # Bytes sent behind a request are dropped with the connection, which ends after one answer.
    with Server() as server:
        with connect(server) as sock:
            # The first one alone is over the free 32 KiB, so the outcome does not depend on timing.
            sock.sendall(request_bytes(review("first", padding=40_000)) +
                         request_bytes(review("second", padding=200_000))[:150_000])
            assert read_response(sock)[0] == 200
            assert closed_after(sock, 5) < 3
    # Reviews that are not hostile wait for each other instead of being closed.
    with Server() as server:
        def answer(size):
            try:
                return post(server, review("honest", padding=size))[0]
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                return repr(error)
        sizes = [15_000_000] * 24 + [12_000_000, 3_000_000, 900_000, 100_000] * 10
        # A request that waits over 10 s for its turn gets 408. Instrumented code is slow enough for
        # that with 20 clients; 6 still ask for more than the budget.
        with ThreadPoolExecutor(6 if MODE in ("asan", "tsan") else 20) as pool:
            answers = list(pool.map(answer, sizes))
        assert answers == [200] * len(sizes), answers
        assert "exhausted" not in server.log(), server.log()


def is_closed(sock):
    sock.settimeout(0.01)
    try:
        return sock.recv(1) == b""
    except (TimeoutError, ssl.SSLWantReadError):
        return False
    except OSError:
        return True
    finally:
        sock.settimeout(30)


def idle_clients_make_room():
    with Server() as server:
        idle = []
        for _ in range(512):
            idle.append(connect(server))
        for i in range(30):
            check_review(server, f"during-{i}")
        # Few had to go, and they are among the oldest. Times are kept in milliseconds, so not
        # necessarily in the exact order.
        gone = [i for i, sock in enumerate(idle) if is_closed(sock)]
        assert 1 <= len(gone) <= 5 and max(gone) < 20, gone
        idle[-1].sendall(request_bytes(review("still-here")))
        assert read_response(idle[-1])[0] == 200
        time.sleep(0.5)
        assert 1 <= server.log().count("oldest inactive connections closed") <= 2, server.log()
        for sock in idle:
            sock.close()
    # Clients that have had their answer but do not close must not hold their places either.
    with Server() as server:
        served = [connect(server) for _ in range(512)]
        for sock in served:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        for i in range(30):
            check_review(server, f"after-{i}")
        for sock in served:
            sock.close()


def handler_loop(server):
    """The thread that runs the handlers. It has no name: it is the one without which reviews stop."""
    def answers():
        try:
            check_review(server, "x", timeout=1.5)
            return True
        except (OSError, ssl.SSLError):
            return False
    for thread, name in threads(server).items():
        if not name.startswith("whtls"):
            with Frozen(thread):
                if not answers() and server.health() is not None:
                    return thread
    raise AssertionError("no thread runs the handlers")


UNFINISHED = request_bytes(review("unfinished"))[:-1]


def one_source_fills_the_connections():
    """600 clients of one address hold unfinished requests and come back whenever they are closed.
    Reviews get through from another address and from the same one, as behind a node's address."""
    with Server() as server:
        stop = threading.Event()
        context = client_context()

        def attack():
            while not stop.is_set():
                try:
                    with connect(server, context, 15, OTHER) as sock:
                        sock.sendall(UNFINISHED)
                        sock.recv(1)
                except (OSError, ssl.SSLError):
                    pass

        attackers = [threading.Thread(target=attack, daemon=True) for _ in range(600)]
        for attacker in attackers:
            attacker.start()
        time.sleep(3)
        reviews = probes = answered = probed = 0
        end = time.monotonic() + 12
        while time.monotonic() < end:
            reviews += 1
            probes += 1
            probed += server.health() == 200
            try:
                started = time.monotonic()
                check_review(server, f"honest-{reviews}", context, 5, (HOST, OTHER)[reviews % 2])
                answered += time.monotonic() - started < 5
            except (OSError, ssl.SSLError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        stop.set()
        print(f"     {answered} of {reviews} reviews and {probed} of {probes} probes answered")
        assert probed == probes
        assert answered >= 0.95 * reviews


def finished_requests_are_never_evicted():
    with Server() as server:
        loop = handler_loop(server)
        with Frozen(loop):  # so that finished requests stay in progress
            finished = []
            for i in range(100):
                # Half of them small, half over the free share and split into records.
                finished.append(connect(server, source=OTHER))
                finished[-1].sendall(request_bytes(review(f"f{i}", padding=i % 2 * 50_000)))
            time.sleep(1)
            unfinished = [connect(server, source=OTHER) for _ in range(412)]
            for sock in unfinished:
                sock.sendall(UNFINISHED)
            time.sleep(1)
            assert not any(is_closed(sock) for sock in unfinished), "there was room for all"
            # Another address takes every place it can get, twice over the limit of the server.
            taken = []
            for _ in range(600):
                try:
                    taken.append(connect(server, timeout=5))
                    taken[-1].sendall(UNFINISHED)
                except (OSError, ssl.SSLError):
                    pass
            # It ends up with a fair part, taken from unfinished requests only.
            gone = sum(is_closed(sock) for sock in unfinished)
            assert 150 <= gone <= 412, gone
        wait_for(lambda: "unfinished requests of the busiest client closed" in server.log(), 12, "the log line")
        for i, sock in enumerate(finished):
            status, body = read_response(sock)
            assert status == 200 and json.loads(body)["response"]["uid"] == f"f{i}", (i, status)
        for sock in finished + unfinished + taken:
            sock.close()


def small_server():
    """Room for 64 connections."""
    return Server(preexec=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256)))


def the_busiest_address_pays():
    """Slow clients of an address that holds little stay, even though they are the oldest."""
    with small_server() as server:
        slow = [connect(server) for _ in range(3)]
        for sock in slow:
            sock.sendall(UNFINISHED)
        crowd = []
        for _ in range(200):
            crowd.append(connect(server, source=OTHER))
            crowd[-1].sendall(UNFINISHED)
        for sock in slow:
            sock.sendall(request_bytes(review("unfinished"))[-1:])
            assert read_response(sock)[0] == 200
        assert 136 <= sum(is_closed(sock) for sock in crowd) <= 142
        for sock in slow + crowd:
            sock.close()
    # One that has had its answer goes before any that still waits, whoever holds more.
    with small_server() as server:
        waiting = [connect(server, source=OTHER) for _ in range(44)]
        for sock in waiting:
            sock.sendall(UNFINISHED)
        answered = [connect(server) for _ in range(20)]
        for sock in answered:
            sock.sendall(request_bytes(review("answered")))
            assert read_response(sock)[0] == 200
        for i in range(10):
            check_review(server, f"new-{i}")
        assert not any(is_closed(sock) for sock in waiting)
        for sock in waiting + answered:
            sock.close()


def nothing_holds_a_place_for_free():
    """Fills a small server with one kind of client from one address and lets others in from another.
    Finished requests are protected, so whatever only looks finished would lock the others out."""
    def head(*lines):
        return b"\r\n".join([b"POST " + VALIDATE.encode() + b" HTTP/1.1", b"Host: x", *lines, b"", b"{}"])
    kinds = {
        "chunked": head(b"Transfer-Encoding: chunked").replace(b"{}", b"5\r\nab"),
        "length and chunked": head(b"Content-Length: 2", b"Transfer-Encoding: chunked"),
        "chunked in capitals": head(b"TRANSFER-ENCODING:chunked").replace(b"{}", b"5\r\nab"),
        "two lengths": head(b"Content-Length: 2", b"Content-Length: 9"),
        "signed length": head(b"Content-Length: +2"),
        "length with rest": head(b"Content-Length: 2, 9"),
        "huge length": head(b"Content-Length: 18446744073709551618"),
        "one byte short": head(b"content-length:3"),
        "length in capitals": head(b"CONTENT-LENGTH:  3  "),
        "folded length": head(b"Content-Length: 2", b" 9"),
        "blank before colon": head(b"Content-Length : 9"),
        "waits for 100": head(b"Expect: 100-continue", b"Content-Length: 9"),
        "leading empty lines": b"\r\n\r\n",
        "empty line, then a request": b"\r\n" + head(b"Content-Length: 9"),
        "bare line feeds": head(b"Content-Length: 9").replace(b"\r\n", b"\n"),
        "HTTP/2 preface": b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
        "upgrade": head(b"Connection: Upgrade", b"Upgrade: h2c", b"Content-Length: 9"),
        "unread answer": None,
    }

    with small_server() as server:
        for name, data in kinds.items():
            holders = []
            for _ in range(64):
                holders.append(connect(server, source=OTHER))
                if data is None:
                    holders[-1].setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                holders[-1].sendall(data or request_bytes(review("u" * 700_000)))
            time.sleep(2.5 if data is None else 0.3)
            try:
                others = [connect(server, timeout=5) for _ in range(20)]
                for sock in others:
                    sock.close()
            except (OSError, ssl.SSLError) as error:
                raise AssertionError(f"{name}: others are locked out: {error!r}")
            for sock in holders:
                sock.close()
            time.sleep(0.2)


def handshake_failures_are_logged():
    with Server() as server:
        for _ in range(5):
            socket.create_connection((HOST, server.port)).close()  # a TCP health check
        time.sleep(0.5)
        assert "handshakes failed" not in server.log(), server.log()
        for _ in range(200):
            with socket.create_connection((HOST, server.port)) as raw:
                raw.sendall(b"GET /\n2026-01-01T00:00:00Z info forged HTTP/1.1\r\n\r\n")
        time.sleep(1)
        log = server.log()
        assert 1 <= log.count("webhook TLS handshakes failed") <= 2, log
        assert "from 127.0.0.1" in log and "forged" not in log, log


def expiry_is_logged():
    stamp = lambda offset: time.strftime("%Y%m%d%H%M%SZ", time.gmtime(time.time() + offset))
    make_pair("short", "-not_before", stamp(-90), "-not_after", stamp(10))
    with Server("short.crt", "short.key") as server:
        wait_for(lambda: "certificate has expired" in server.log(), 15, "the expiry message")
        time.sleep(1)
        assert server.log().count("expires soon") == 1, server.log()
        assert server.log().count("certificate has expired") == 1, server.log()


def key_update_flood():
    for first_byte in ("0", "1"):
        with Server() as server:
            env = os.environ.copy()
            if CLIENT_AUTH:
                env["WHTLS_CLIENT_CERT"] = path("apiserver.crt")
                env["WHTLS_CLIENT_KEY"] = path("apiserver.key")
            floods = [subprocess.Popen([KEY_UPDATE_FLOOD, str(server.port), "20", first_byte], env=env,
                                       stdout=subprocess.PIPE, text=True) for _ in range(8)]
            lived = [int(flood.communicate(timeout=30)[0]) for flood in floods]
            assert max(lived) <= 2, f"floods lived {lived} s"
            check_review(server, "after-flood")
            time.sleep(0.5)
            assert "too many TLS control messages" in server.log(), server.log()


def private_key_is_wiped():
    def copies(server, name):
        with open(path(name + ".key"), "rb") as f:
            needle = f.read().splitlines()[5]
        found = 0
        with open(f"/proc/{server.process.pid}/maps") as maps, open(f"/proc/{server.process.pid}/mem", "rb", 0) as mem:
            for line in maps:
                area = re.match(r"(\w+)-(\w+) r", line)
                if not area or "[v" in line:
                    continue
                start, end = int(area.group(1), 16), int(area.group(2), 16)
                if end - start > 1 << 32:  # sanitizer shadow memory
                    continue
                try:
                    mem.seek(start)
                    found += mem.read(end - start).count(needle)
                except (OSError, ValueError):
                    pass
        return found

    with Server() as server:
        assert copies(server, "a") == 0, "the PEM key is still in memory after startup"
        install(server.dir, "b.crt", "b.key")
        wait_for(lambda: "certificate reloaded" in server.log(), 15, "the reload")
        assert copies(server, "a") == 0 and copies(server, "b") == 0, "a PEM key is in memory after a reload"


def rotation():
    with Server() as server:
        install(server.dir, "b.crt", None)
        end = time.monotonic() + 21  # two looks at the files
        while time.monotonic() < end:
            assert served_name(server) == "a", "a half-rotated pair was served"
            check_review(server, "half")
            time.sleep(1)
        assert server.log().count("not reloaded") == 1, server.log()
        install(server.dir, None, "b.key")
        started = time.monotonic()
        # Requests that are still arriving while the certificate changes. A gap over 10 s ends one, so
        # they get a byte per second, and the last byte only after the reload.
        raw = request_bytes(review("across", padding=1000))
        kept = connect(server)
        sent = len(raw) - 40
        kept.sendall(raw[:sent])
        while served_name(server) != "b":
            assert time.monotonic() - started < 15, "the completed pair was not served within 15 s"
            kept.sendall(raw[sent:sent + 1])
            sent += 1
            time.sleep(0.5)
        kept.sendall(raw[sent:])
        status, body = read_response(kept)
        assert status == 200 and json.loads(body)["response"]["uid"] == "across"
        kept.close()
        check_review(server, "new", client_context("b.crt"))
        assert server.log().count("webhook certificate reloaded") == 1, server.log()
        os.remove(server.dir + "/tls.key")
        time.sleep(11)
        assert served_name(server) == "b"


def stalled_clients():
    with Server() as server:
        silent = connect(server)
        seconds = closed_after(silent, 20)
        assert 9 <= seconds <= 13, f"silent connection closed after {seconds:.1f} s"
    with Server() as server:
        baseline = server.usage()
        silent = connect(server)
        partial = connect(server, source=OTHER)  # an address that holds little, so it can stay
        partial.sendall(request_bytes(review("partial"))[:-20])
        times = {}
        watchers = [threading.Thread(target=lambda n=n, s=s: times.__setitem__(n, closed_after(s, 20)))
                    for n, s in (("silent", silent), ("partial", partial))]
        for watcher in watchers:
            watcher.start()
        idle = [socket.create_connection((HOST, server.port), timeout=5) for _ in range(600)]
        time.sleep(1.5)
        # 602 clients for 512 places: the oldest of the busiest address had to go, first `silent`.
        closed = 0
        for sock in idle:
            sock.setblocking(False)
            try:
                closed += sock.recv(1) == b""
            except BlockingIOError:
                pass
            except ConnectionError:
                closed += 1
        assert closed == 600 - 511, f"{closed} of 600 connections closed, expected 89 over the limit"
        time.sleep(10.5)
        check_review(server, "after-idle")
        for watcher in watchers:
            watcher.join()
        assert times["silent"] < 3, f"silent connection closed after {times['silent']:.1f} s"
        assert 9 <= times["partial"] <= 13, f"partial request closed after {times['partial']:.1f} s"
        for sock in idle:
            sock.close()
        wait_for(lambda: back_to(server, baseline), 10, f"usage {baseline}, now {server.usage()}")


def back_to(server, baseline):
    # The task pool may keep a few more of its own threads than at the start.
    fds, threads = server.usage()
    return fds <= baseline[0] and threads <= baseline[1] + 2


def load():
    with Server() as server:
        check_review(server, "warm-up")
        time.sleep(1.5)
        baseline = server.usage()
        with ThreadPoolExecutor(50) as pool:
            for result in [pool.submit(check_review, server, f"load-{i}") for i in range(2000)]:
                result.result()
        wait_for(lambda: back_to(server, baseline), 10, f"usage {baseline}, now {server.usage()}")


def drain():
    with Server() as server:
        silent = connect(server)
        handshaking = socket.create_connection((HOST, server.port))
        slow = connect(server)
        raw = request_bytes(review("slow", padding=200_000))
        slow.sendall(raw[:100_000])
        time.sleep(0.3)
        started = time.monotonic()
        server.process.send_signal(signal.SIGTERM)
        time.sleep(1)
        try:
            socket.create_connection((HOST, server.port), timeout=2).close()
            raise AssertionError("still accepting after SIGTERM")
        except ConnectionRefusedError:
            pass
        time.sleep(1)
        slow.sendall(raw[100_000:])
        status, body = read_response(slow)
        assert status == 200 and json.loads(body)["response"]["uid"] == "slow", (status, body[:200])
        seconds = server.finish(7.0, started)
        for sock in (silent, handshaking, slow):
            sock.close()
        print(f"     drained in {seconds:.1f} s")
    # A client that never finishes its request must not hold the process beyond the cap.
    with Server() as server:
        stuck = connect(server)
        stuck.sendall(raw[:100_000])
        time.sleep(0.3)
        print(f"     stuck request cut after {server.stop():.1f} s")
        stuck.close()
    with Server() as server:
        alone = server.stop()
    # Connections without a request must not delay the exit by the flush period.
    with Server() as server:
        silent = connect(server)
        handshaking = socket.create_connection((HOST, server.port))
        time.sleep(0.3)
        with_idle = server.stop()
        silent.close()
        handshaking.close()
    assert with_idle < alone + 0.6, f"{with_idle:.1f} s with idle clients, {alone:.1f} s without"
    # Neither must a client that does not read its responses.
    with Server() as server:
        sock = unread_client(server, 12_000_000)
        time.sleep(0.5)
        print(f"     unread client cut after {server.stop():.1f} s")
        sock.close()


def low_descriptor_limit():
    def limit():
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    with Server(preexec=limit) as server:
        assert "allows only 64 of 512 connections" in server.log(), server.log()
        idle = [socket.create_connection((HOST, server.port)) for _ in range(300)]
        time.sleep(1)
        for sock in idle:
            sock.close()
        time.sleep(1)
        check_review(server, "after-flood")


def first_connections():
    """OpenSSL fills shared tables lazily, so the first clients of a fresh process overlap there."""
    for _ in range(10):
        with Server() as server:
            with ThreadPoolExecutor(24) as pool:
                list(pool.map(lambda i: check_review(server, f"first-{i}"), range(48)))


def concurrent_reloads():
    """Good, aborted and hostile clients at the same time as certificate reloads."""
    with Server() as server:
        end = time.monotonic() + 45
        trusted = client_context()
        trusted.load_verify_locations(path("b.crt"))
        done = []

        def good(worker):
            count = 0
            while time.monotonic() < end:
                check_review(server, f"w{worker}-{count}", trusted, source=OTHER)
                count += 1
            done.append(count)

        def hostile(seed):
            chance = random.Random(seed)
            hello = b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03"
            while time.monotonic() < end:
                kind = chance.randrange(6)
                try:
                    if kind <= 1:
                        with socket.create_connection((HOST, server.port), timeout=5, source_address=(HOST, 0)) as raw:
                            raw.sendall((hello if kind else b"") + chance.randbytes(chance.randrange(1, 2000)))
                            time.sleep(chance.random() / 20)
                        continue
                    sock = connect(server, trusted, source=HOST)
                    data = request_bytes(review("cut", padding=chance.randrange(200_000)))
                    if kind == 2:
                        sock.sendall(data[:chance.randrange(1, len(data))])
                    elif kind == 3:
                        sock.sendall(data)  # leaves without reading the answer
                    elif kind == 4:
                        sock.sendall(data)
                        raw = socket.socket(fileno=sock.detach())  # corrupt records after a request
                        raw.sendall(chance.randbytes(500))
                        raw.close()
                        continue
                    if chance.random() < 0.5:  # reset instead of an orderly close
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")
                    sock.close()
                except (OSError, ssl.SSLError):
                    pass
                # Hostile clients do not wait for answers. Without a pause they fill all 512
                # connections on a slow machine, and the server then drops unfinished requests.
                time.sleep(0.02)

        def rotate():
            name = "b"
            while time.monotonic() < end:
                install(server.dir, name + ".crt", name + ".key")
                name = "a" if name == "b" else "b"
                time.sleep(11)

        with ThreadPoolExecutor(24) as pool:
            jobs = [pool.submit(good, i) for i in range(16)]
            jobs += [pool.submit(hostile, i) for i in range(6)] + [pool.submit(rotate)]
            for job in jobs:
                job.result()
        reloads = server.log().count("webhook certificate reloaded")
        assert reloads >= 3, server.log()
        print(f"     {sum(done)} good requests during {reloads} reloads")
        # Stop while clients are still busy, so the drain itself runs concurrently too.
        busy = [threading.Thread(target=lambda: swallow(lambda: check_review(server, "end", trusted, source=OTHER)))
                for _ in range(40)]
        for thread in busy:
            thread.start()
        server.stop()
        for thread in busy:
            thread.join()


def swallow(call):
    try:
        call()
    except (OSError, ssl.SSLError, http.client.HTTPException):
        pass


def attack_running_server(port, ca):
    """Used against the release image under its documented memory limit."""
    context = ssl.create_default_context(cafile=ca)
    for name, count, size, prefix in ATTACKS:
        stop = threading.Event()
        threads = hold_bodies(port, context, count, size, stop, prefix)
        failed, sent = small_reviews_during(port, context, 15)
        stop.set()
        for thread in threads:
            thread.join(20)
        print(f"     {name}: {failed} of {sent} small reviews failed")
        if failed:
            return 1
    return 0


def main():
    resource.setrlimit(resource.RLIMIT_NOFILE, (8192, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
    for name in ("a", "b"):
        make_pair(name)
    make_pair("ec", key=("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"))
    tests = [startup_refusals, protocol, admission, deep_review, client_certificates, health_port, bodies, clients_that_reuse_connections, backpressure, hung_up_upstream, request_budget,
             idle_clients_make_room, one_source_fills_the_connections, finished_requests_are_never_evicted,
             the_busiest_address_pays, nothing_holds_a_place_for_free, handshake_failures_are_logged, expiry_is_logged, key_update_flood,
             private_key_is_wiped, rotation, stalled_clients, load,
             low_descriptor_limit, drain, first_connections, concurrent_reloads, floods_with_client_certificates]
    chosen = sys.argv[3:]
    if chosen:
        tests = [test for test in tests if test.__name__ in chosen]
        assert len(tests) == len(chosen), f"unknown test in {chosen}"
    passed = failed = slow = 0
    for test in tests:
        started = time.monotonic()
        try:
            test()
            passed += 1
            print(f"ok   {test.__name__} ({time.monotonic() - started:.1f} s)", flush=True)
        except Exception as error:
            # The thread sanitizer makes the server many times slower, so on a small machine it misses
            # time limits and shares that the other modes check. This mode is here to find races.
            late = MODE == "tsan" and not isinstance(error, ServerFault)
            slow, failed = slow + late, failed + (not late)
            print(f"{'slow' if late else 'FAIL'} {test.__name__}: {type(error).__name__}: {error}", flush=True)
    total = len(tests)
    # Tests that give up early exercise little, so most of them have to get to their end.
    if slow > total // 3:
        failed += 1
        print(f"FAIL: {slow} of {total} tests were too slow to say much about races", flush=True)
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"{MODE}: {passed} passed, {failed} failed" + (f", {slow} too slow" if slow else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(attack_running_server(int(MODE), sys.argv[3]) if BINARY == "--attack" else main())
