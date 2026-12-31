"""In-memory Kubernetes API over HTTPS for load tests. Python standard library only.

It implements what a Marrow manager uses: LIST with paging, WATCH with history and bookmarks,
create, update, merge patch, status writes and delete with finalizers. It has no admission,
no garbage collector and no selectors. Never expose it: it listens on loopback only.

Run it alone with:  python3 scripts/load/fake_api.py --dir /tmp/fake --cronjobs 100
"""

import argparse
import base64
import binascii
import collections
import copy
import datetime
import http.server
import json
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

CRONJOBS = ("batch.example.io", "cronjobs")
JOBS = ("batch", "jobs")
LEASES = ("coordination.k8s.io", "leases")
EVENTS = ("", "events")
HISTORY = 50_000


class ApiError(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.reason = reason


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_patch(target, patch):
    """RFC 7396."""
    if not isinstance(patch, dict):
        return patch
    out = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = merge_patch(out.get(key), value)
    return out


def is_ready(obj):
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        and c.get("observedGeneration", obj["metadata"]["generation"]) == obj["metadata"]["generation"]
        for c in obj.get("status", {}).get("conditions", [])
    )


class Table:
    """One resource type: current objects plus the recent events a watch can resume from."""

    def __init__(self):
        self.objects = {}
        self.encoded = {}
        self.events = collections.deque()
        self.first = 0  # Position of events[0] since the table was created.
        self.compacted_rv = 0


class Cluster:
    """Thread-safe object store with resourceVersion history and switchable faults."""

    def __init__(self, token, latency=0.0, bookmark_secs=5.0):
        self.changed = threading.Condition(threading.RLock())
        self.tables = {}
        self.rv = 1000
        self.token = token
        self.latency = latency
        self.bookmark_secs = bookmark_secs
        self.unavailable_until = 0.0
        self.watch_epoch = 0
        self.unready = set()
        self.stats = collections.Counter()
        self.errors = collections.Counter()

    def table(self, resource):
        return self.tables.setdefault(resource, Table())

    def count(self, name):
        with self.changed:
            self.stats[name] += 1

    # Faults.

    def fail_for(self, seconds):
        self.unavailable_until = time.monotonic() + seconds

    def drop_watches(self):
        with self.changed:
            self.watch_epoch += 1
            self.changed.notify_all()

    def rotate(self, token):
        """Reject the old token from now on, for new requests and new watches."""
        with self.changed:
            self.token = token

    # Storage. Callers hold no lock.

    def _commit(self, resource, key, kind, obj):
        table = self.table(resource)
        self.rv += 1
        obj["metadata"]["resourceVersion"] = str(self.rv)
        raw = json.dumps(obj, separators=(",", ":")).encode()
        if kind == "DELETED":
            table.objects.pop(key, None)
            table.encoded.pop(key, None)
        else:
            table.objects[key] = obj
            table.encoded[key] = raw
        if resource == CRONJOBS:
            if kind == "DELETED" or is_ready(obj):
                self.unready.discard(key)
            else:
                self.unready.add(key)
        table.events.append((self.rv, key[0], b'{"type":"%s","object":%s}\n' % (kind.encode(), raw)))
        if len(table.events) > HISTORY:
            table.compacted_rv = table.events.popleft()[0]
            table.first += 1
        self.changed.notify_all()
        return raw

    def _get(self, resource, key):
        obj = self.table(resource).objects.get(key)
        if obj is None:
            raise ApiError(404, "NotFound")
        return obj

    def get(self, resource, key):
        with self.changed:
            self._get(resource, key)
            return self.table(resource).encoded[key]

    def list(self, resource, ns, limit, after):
        with self.changed:
            table = self.table(resource)
            keys = sorted(k for k in table.objects if (not ns or k[0] == ns) and (after is None or k > after))
            page = keys[:limit] if limit else keys
            meta = {"resourceVersion": str(self.rv)}
            if len(page) < len(keys):
                meta["continue"] = base64.urlsafe_b64encode(json.dumps(page[-1]).encode()).decode()
                meta["remainingItemCount"] = len(keys) - len(page)
            head = json.dumps({"kind": "List", "apiVersion": "v1", "metadata": meta})[:-1].encode()
            return head + b',"items":[' + b",".join(table.encoded[k] for k in page) + b"]}"

    def create(self, resource, ns, body):
        with self.changed:
            obj = copy.deepcopy(body)
            meta = obj.setdefault("metadata", {})
            if not meta.get("name"):
                if not meta.get("generateName"):
                    raise ApiError(422, "Invalid")
                meta["name"] = meta["generateName"] + secrets.token_hex(4)
            if ns:
                meta["namespace"] = ns
            key = (ns, meta["name"])
            if resource == EVENTS:
                # A real server expires these. Keeping them would only grow this process.
                self.rv += 1
                meta["resourceVersion"] = str(self.rv)
                return json.dumps(obj).encode()
            if key in self.table(resource).objects:
                raise ApiError(409, "AlreadyExists")
            meta["uid"] = "uid-%d" % (self.rv + 1)
            meta["generation"] = 1
            meta["creationTimestamp"] = now()
            return self._commit(resource, key, "ADDED", obj)

    def write(self, resource, key, change, status_only):
        """Apply change(old) -> new with the server's rules for status, generation and finalizers."""
        with self.changed:
            old = self._get(resource, key)
            wanted = change(old)
            sent = wanted.get("metadata", {}).get("resourceVersion")
            if sent and sent != old["metadata"]["resourceVersion"]:
                raise ApiError(409, "Conflict")
            if status_only:
                new = dict(old, status=wanted.get("status", {}))
                new["metadata"] = dict(old["metadata"])
            else:
                new = copy.deepcopy(wanted)
                if resource != LEASES:
                    new["status"] = old.get("status", {})
                for field in ("uid", "creationTimestamp", "generation", "deletionTimestamp"):
                    new["metadata"].pop(field, None)
                    if field in old["metadata"]:
                        new["metadata"][field] = old["metadata"][field]
                if new.get("spec") != old.get("spec"):
                    new["metadata"]["generation"] = old["metadata"]["generation"] + 1
            new["metadata"]["resourceVersion"] = old["metadata"]["resourceVersion"]
            if new == old:
                return self.table(resource).encoded[key]
            if new["metadata"].get("deletionTimestamp") and not new["metadata"].get("finalizers"):
                return self._commit(resource, key, "DELETED", new)
            return self._commit(resource, key, "MODIFIED", new)

    def set_status(self, resource, key, status):
        """Act as another controller, for example the one that finishes Jobs."""
        self.write(resource, key, lambda old: dict(old, status=status), True)

    def delete(self, resource, key, preconditions=None):
        with self.changed:
            old = self._get(resource, key)
            for field, value in (preconditions or {}).items():
                if value and old["metadata"].get(field) != value:
                    raise ApiError(409, "Conflict")
            new = dict(old, metadata=dict(old["metadata"]))
            if not old["metadata"].get("finalizers"):
                self._commit(resource, key, "DELETED", new)
            elif not old["metadata"].get("deletionTimestamp"):
                new["metadata"]["deletionTimestamp"] = now()
                self._commit(resource, key, "MODIFIED", new)

    def watch_start(self, resource, rv):
        """Return the position of the first event after rv."""
        with self.changed:
            table = self.table(resource)
            if rv and rv < table.compacted_rv:
                raise ApiError(410, "Expired")
            skipped = 0
            if rv:
                for event in reversed(table.events):
                    if event[0] <= rv:
                        break
                    skipped += 1
            return table.first + len(table.events) - skipped, self.watch_epoch

    def watch_wait(self, resource, ns, position, epoch, timeout):
        """Return (new position, chunk, current rv, dropped) after an event or the timeout."""
        with self.changed:
            table = self.table(resource)
            end = lambda: table.first + len(table.events)
            self.changed.wait_for(lambda: end() > position or self.watch_epoch != epoch, timeout)
            if self.watch_epoch != epoch or position < table.first:
                return position, b"", self.rv, True
            fresh = []
            for i in range(position - table.first, len(table.events)):
                _, event_ns, line = table.events[i]
                if not ns or event_ns == ns:
                    fresh.append(line)
            return end(), b"".join(fresh), self.rv, False


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Headers and body go out in two writes. Without this each reply waits for a delayed ACK.
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_error(self, code, reason):
        with self.server.cluster.changed:
            self.server.cluster.errors[code] += 1
        self.reply(code, json.dumps({
            "kind": "Status", "apiVersion": "v1", "status": "Failure",
            "reason": reason, "code": code, "message": reason,
        }).encode())

    def handle_request(self):
        cluster = self.server.cluster
        # Always consume the body first, or the next request on this connection is misread.
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            if cluster.latency:
                time.sleep(cluster.latency)
            if time.monotonic() < cluster.unavailable_until:
                raise ApiError(503, "ServiceUnavailable")
            if not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + cluster.token):
                raise ApiError(401, "Unauthorized")
            self.route(cluster, body)
        except ApiError as err:
            self.reply_error(err.code, err.reason)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_request

    def route(self, cluster, body):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.strip("/").split("/")
        if parts[0] == "api":
            group, rest = "", parts[2:]
        elif parts[0] == "apis" and len(parts) > 3:
            group, rest = parts[1], parts[3:]
        else:
            raise ApiError(404, "NotFound")
        ns = ""
        if len(rest) > 2 and rest[0] == "namespaces":
            ns, rest = rest[1], rest[2:]
        if not rest or len(rest) > 3 or (len(rest) == 3 and rest[2] != "status"):
            raise ApiError(404, "NotFound")
        if "labelSelector" in query or "fieldSelector" in query:
            raise ApiError(400, "BadRequest")
        resource = (group, rest[0])
        name = rest[1] if len(rest) > 1 else ""
        status = len(rest) == 3
        verb = self.command
        if verb == "GET" and not name:
            verb = "WATCH" if query.get("watch") == "true" else "LIST"
        cluster.count("%s %s%s" % (verb, rest[0], "/status" if status else ""))

        if verb == "WATCH":
            return self.watch(cluster, resource, ns, query)
        if verb == "LIST":
            after = None
            if query.get("continue"):
                try:
                    after = tuple(json.loads(base64.urlsafe_b64decode(query["continue"])))
                except (ValueError, binascii.Error):
                    raise ApiError(400, "BadRequest") from None
            return self.reply(200, cluster.list(resource, ns, int(query.get("limit", 0)), after))
        key = (ns, name)
        if verb == "GET":
            return self.reply(200, cluster.get(resource, key))
        try:
            doc = json.loads(body) if body else {}
        except ValueError:
            raise ApiError(400, "BadRequest") from None
        if verb == "POST" and not name:
            return self.reply(201, cluster.create(resource, ns, doc))
        if verb == "PUT" and name:
            return self.reply(200, cluster.write(resource, key, lambda old: doc, status))
        if verb == "PATCH" and name:
            if "merge-patch" not in self.headers.get("Content-Type", ""):
                raise ApiError(415, "UnsupportedMediaType")
            return self.reply(200, cluster.write(resource, key, lambda old: merge_patch(old, doc), status))
        if verb == "DELETE" and name:
            cluster.delete(resource, key, doc.get("preconditions"))
            return self.reply(200, b'{"kind":"Status","apiVersion":"v1","status":"Success"}')
        raise ApiError(405, "MethodNotAllowed")

    def watch(self, cluster, resource, ns, query):
        position, epoch = cluster.watch_start(resource, int(query.get("resourceVersion") or 0))
        deadline = time.monotonic() + float(query.get("timeoutSeconds", 300))
        bookmarks = query.get("allowWatchBookmarks") == "true"
        next_bookmark = time.monotonic() + cluster.bookmark_secs
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while time.monotonic() < deadline:
            wait = max(0.0, min(deadline, next_bookmark) - time.monotonic())
            position, data, rv, dropped = cluster.watch_wait(resource, ns, position, epoch, wait)
            if dropped:
                # Cut the connection inside the chunked body, as a dying load balancer does.
                self.close_connection = True
                return
            if bookmarks and time.monotonic() >= next_bookmark:
                next_bookmark = time.monotonic() + cluster.bookmark_secs
                data += json.dumps({
                    "type": "BOOKMARK", "object": {"metadata": {"resourceVersion": str(rv)}},
                }).encode() + b"\n"
            if data:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.write(b"0\r\n\r\n")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, cluster, cert, key, port=0):
        self.cluster = cluster
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(str(cert), str(key))
        super().__init__(("127.0.0.1", port), Handler)

    def get_request(self):
        sock, addr = super().get_request()
        # Handshake in the connection's own thread, so one slow client cannot block accept.
        return self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def shutdown_request(self, request):
        try:
            request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.close_request(request)

    def handle_error(self, request, client_address):
        self.cluster.count("connection errors")


def write_certificate(directory, address="127.0.0.1", days=2, ca_name="marrow-fake-api"):
    """Create a throwaway CA and a server certificate from it. Returns the server's (cert, key) paths.
    With 0 `days` it expires at once."""
    ca, ca_key, cert, key = (directory / name for name in ("ca.crt", "ca.key", "tls.crt", "tls.key"))
    request, conf = directory / "tls.csr", directory / "openssl.cnf"
    conf.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=%s\n"
        "[ca]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\nsubjectKeyIdentifier=hash\n"
        "[server]\nsubjectAltName=IP:%s\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n" % (ca_name, address)
    )

    def openssl(*args):
        subprocess.run(["openssl", *map(str, args)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", 2, "-config", conf, "-extensions", "ca",
            "-keyout", ca_key, "-out", ca)
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-config", conf, "-keyout", key, "-out", request)
    openssl("x509", "-req", "-in", request, "-CA", ca, "-CAkey", ca_key, "-set_serial", secrets.randbits(63),
            "-days", days, "-extfile", conf, "-extensions", "server", "-out", cert)
    key.chmod(0o600)
    return cert, key


def write_token(directory, token):
    """Replace the token file atomically, as the kubelet does."""
    path, tmp = directory / "token", directory / "token.tmp"
    tmp.write_text(token)
    tmp.chmod(0o600)
    tmp.replace(path)


def write_kubeconfig(directory, port):
    """Relative file references check that the client resolves them against this directory."""
    path = directory / "kubeconfig"
    path.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "fake",
        "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
        "clusters": [{"name": "fake", "cluster": {
            "server": "https://127.0.0.1:%d" % port, "certificate-authority": "ca.crt"}}],
        "users": [{"name": "fake", "user": {"tokenFile": "token"}}],
    }))
    return path


def quiet_schedule():
    """A yearly schedule about six months away, so a run never crosses a tick."""
    return "0 0 1 %d *" % ((datetime.datetime.now(datetime.timezone.utc).month + 5) % 12 + 1)


def create_cronjob(cluster, name, jobs, ns="default"):
    """Create one CronJob that already owns `jobs` finished Jobs."""
    owner = json.loads(cluster.create(CRONJOBS, ns, {
        "apiVersion": "batch.example.io/v1", "kind": "CronJob",
        "metadata": {"name": name}, "spec": {"schedule": quiet_schedule()},
    }))
    for i in range(jobs):
        cluster.create(JOBS, ns, {
            "apiVersion": "batch/v1", "kind": "Job",
            "metadata": {
                "name": "%s-%d" % (name, i), "labels": {"cronjob": name},
                "ownerReferences": [{
                    "apiVersion": "batch.example.io/v1", "kind": "CronJob", "name": name,
                    "uid": owner["metadata"]["uid"], "controller": True,
                }],
            },
            "spec": {}, "status": {"succeeded": 1, "completionTime": "2026-01-01T00:00:00Z"},
        })


def start(directory, latency=0.0, port=0, **certificate):
    """Start a server thread. Returns (cluster, server, kubeconfig path)."""
    cert, key = write_certificate(directory, **certificate)
    token = secrets.token_hex(16)
    write_token(directory, token)
    cluster = Cluster(token, latency)
    server = Server(cluster, cert, key, port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return cluster, server, write_kubeconfig(directory, server.server_port)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, required=True, help="where to write certificate, token and kubeconfig")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--cronjobs", type=int, default=0)
    parser.add_argument("--jobs-per-object", type=int, default=2)
    parser.add_argument("--latency-ms", type=float, default=0.0)
    args = parser.parse_args()
    args.dir.mkdir(parents=True, exist_ok=True)
    cluster, _, kubeconfig = start(args.dir.resolve(), args.latency_ms / 1000, args.port)
    for i in range(args.cronjobs):
        create_cronjob(cluster, "cj-%05d" % i, args.jobs_per_object)
    print("KUBECONFIG=%s" % kubeconfig, flush=True)
    try:
        while True:
            time.sleep(10)
            with cluster.changed:
                print(dict(cluster.stats), "errors", dict(cluster.errors), flush=True)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
