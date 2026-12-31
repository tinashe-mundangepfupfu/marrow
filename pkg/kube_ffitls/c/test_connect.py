"""Regression tests for the native driver: CONNECT proxies, connection reuse and calls that never wait."""

import http.server
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest


# Steps a transfer until it is in `state`, and fails when one call takes longer than 50 ms. The C code
# must leave all waiting to its caller. poll() stands in for Blood.
RUN_UNTIL = r"""
#include "marrow_tls.c"
#include <poll.h>
static int64_t longest_us;
static int64_t now_us(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000000 + t.tv_nsec / 1000;
}
static int run_until(uint64_t h, int state) {
    int got;
    for (;;) {
        int64_t began = now_us();
        got = marrow_tls_step(h);
        int32_t fds[4];
        uint32_t events[4] = {0};
        int64_t ms = marrow_tls_wait_for(h, fds, 4, events, 4);
        int64_t took = now_us() - began;
        if (took > longest_us) longest_us = took;
        if (got >= state) return got;
        struct pollfd p[4];
        nfds_t n = 0;
        for (; n < 4 && fds[n] >= 0; n++) {
            p[n].fd = fds[n];
            p[n].events = (short)(((events[n] & 1) ? POLLIN : 0) | ((events[n] & 2) ? POLLOUT : 0));
        }
        poll(p, n, (int)ms);
    }
}
static uint64_t start(const char *url, const char *key, uint32_t stream, int64_t timeout_ms) {
    return marrow_tls_open(
        (const uint8_t *)"GET", 3, (const uint8_t *)url, strlen(url),
        NULL, 0, NULL, 0, NULL, 0, NULL, 0, (const uint8_t *)key, strlen(key),
        MARROW_TLS_FLAG_VERIFY_HOSTNAME, stream, timeout_ms);
}
"""


class ConnectTest(unittest.TestCase):
    def test_tunnel_headers_do_not_open_watch(self):
        # Launch an isolated client so proxy environment variables stay local.
        client = RUN_UNTIL + r"""
int main(void) {
    uint64_t stream = start("https://cluster.invalid/watch", "", 1, 3000);
    int state = run_until(stream, MARROW_TLS_HEADERS);
    int code = marrow_tls_curl_code(stream);
    int status = marrow_tls_status(stream);
    marrow_tls_close(stream);
    return state == MARROW_TLS_DONE && code != CURLE_OK && status == 0 ? 0 : 1;
}
"""
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as proxy:
            exe = Path(tmp) / "watch"
            subprocess.run(
                ["cc", "-I", str(Path(__file__).resolve().parent), "-x", "c",
                 "-", "-o", str(exe), "-lcurl", "-pthread"],
                input=client, text=True, check=True,
            )
            proxy.bind(("127.0.0.1", 0))
            proxy.listen()
            proxy.settimeout(5)
            url = f"http://127.0.0.1:{proxy.getsockname()[1]}"
            env = dict(os.environ, https_proxy=url, HTTPS_PROXY=url, no_proxy="", NO_PROXY="")
            with subprocess.Popen([exe], env=env) as process:
                conn, _ = proxy.accept()
                with conn:
                    conn.settimeout(5)
                    request = b""
                    while b"\r\n\r\n" not in request:
                        block = conn.recv(4096)
                        self.assertTrue(block)
                        request += block
                    self.assertTrue(request.startswith(b"CONNECT cluster.invalid:443 "))
                    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    # Abort the handshake after receiving the client's TLS hello.
                    self.assertTrue(conn.recv(4096))
                self.assertEqual(process.wait(timeout=5), 0)

    def test_connections_are_reused_only_for_the_same_credentials(self):
        client = RUN_UNTIL + r"""
static int get(const char *url, const char *key) {
    uint64_t r = start(url, key, 0, 3000);
    run_until(r, MARROW_TLS_DONE);
    int ok = marrow_tls_curl_code(r) == CURLE_OK && marrow_tls_status(r) == 200;
    marrow_tls_close(r);
    return ok;
}
int main(int argc, char **argv) {
    (void)argc;
    for (int i = 0; i < 5; i++) if (!get(argv[1], "first")) return 1;
    for (int i = 0; i < 5; i++) if (!get(argv[1], "second")) return 1;
    /* More identities than idle slots must evict handles, not overflow or fail. */
    for (int i = 0; i < 20; i++) {
        char key[8];
        snprintf(key, sizeof(key), "k%d", i);
        if (!get(argv[1], key)) return 1;
    }
    return 0;
}
"""
        peers = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                peers.append(self.client_address[1])
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp, \
                http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.daemon_threads = True
            server.block_on_close = False
            threading.Thread(target=server.serve_forever, daemon=True).start()
            exe = Path(tmp) / "reuse"
            subprocess.run(
                ["cc", "-fsanitize=address,undefined", "-I", str(Path(__file__).resolve().parent),
                 "-x", "c", "-", "-o", str(exe), "-lcurl", "-pthread"],
                input=client, text=True, check=True,
            )
            env = dict(os.environ, no_proxy="*", NO_PROXY="*")
            subprocess.run([exe, f"http://127.0.0.1:{server.server_port}/"],
                           env=env, check=True, timeout=30)
            server.shutdown()
        self.assertEqual(len(set(peers[:5])), 1)
        self.assertEqual(len(set(peers[5:10])), 1)
        self.assertNotEqual(peers[0], peers[5])
        self.assertEqual(len(set(peers)), 22)

    def run_client(self, main, handler=None, *flags, sanitize=True):
        """Builds RUN_UNTIL with `main` and runs it against a server that answers with `handler`."""
        with tempfile.TemporaryDirectory() as tmp, \
                http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler or http.server.BaseHTTPRequestHandler) as server:
            server.daemon_threads = True
            server.block_on_close = False
            threading.Thread(target=server.serve_forever, daemon=True).start()
            exe = Path(tmp) / "client"
            sanitizers = ["-fsanitize=address,undefined"] if sanitize else []
            subprocess.run(
                ["cc", *sanitizers, *flags, "-I", str(Path(__file__).resolve().parent),
                 "-x", "c", "-", "-o", str(exe), "-lcurl", "-pthread"],
                input=RUN_UNTIL + main, text=True, check=True,
            )
            done = subprocess.run([exe, f"http://127.0.0.1:{server.server_port}/"], timeout=60,
                                  env=dict(os.environ, no_proxy="*", NO_PROXY="*"), capture_output=True, text=True)
            server.shutdown()
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_only_a_watch_without_data_is_given_up(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(10):  # 2 s in all, and never 1 s without data
                        self.wfile.write(b"x")
                        time.sleep(0.2)
                    self.rfile.read(1)  # Then silence, until the client leaves.
                except OSError:
                    pass
                self.close_connection = True

            def log_message(self, *args):
                pass

        self.run_client(r"""
int main(int argc, char **argv) {
    (void)argc;
    uint64_t w = start(argv[1], "", 1, 3000);
    if (run_until(w, MARROW_TLS_HEADERS) != MARROW_TLS_HEADERS) return 1;
    size_t n = 0;
    int64_t began = now_us(), last = began;
    uint8_t byte[16];
    while (marrow_tls_step(w) != MARROW_TLS_DONE) {
        size_t got = marrow_tls_take(w, byte, sizeof(byte));
        if (got > 0) last = now_us();
        n += got;
        if (now_us() - began > 10000000) return 2;
        poll(NULL, 0, 10);
    }
    int64_t silent_ms = (now_us() - last) / 1000;
    fprintf(stderr, "%zu bytes, given up after %lld ms, code %d\n", n, (long long)silent_ms, marrow_tls_curl_code(w));
    if (n != 10 || marrow_tls_curl_code(w) != CURLE_OPERATION_TIMEDOUT) return 3;
    marrow_tls_close(w);
    return silent_ms >= 900 && silent_ms < 3000 ? 0 : 4;
}
""", Handler, "-DMARROW_TLS_STREAM_IDLE_MS=1000")

    @unittest.skipUnless(sys.platform == "linux", "only on Linux does a program replace getaddrinfo for libcurl too")
    def test_no_call_waits_for_a_silent_name_server(self):
        self.run_client(r"""
#include <netdb.h>
#include <unistd.h>
int getaddrinfo(const char *name, const char *service, const struct addrinfo *hints, struct addrinfo **out) {
    (void)name; (void)service; (void)hints; (void)out;
    sleep(5);
    return EAI_AGAIN;
}
int main(void) {
    uint64_t r = start("http://silent.invalid/", "", 0, 300);
    run_until(r, MARROW_TLS_DONE);
    int code = marrow_tls_curl_code(r);
    int64_t began = now_us();
    marrow_tls_close(r);
    if (now_us() - began > longest_us) longest_us = now_us() - began;
    fprintf(stderr, "code %d, longest call: %lld us\n", code, (long long)longest_us);
    _exit(code == CURLE_OPERATION_TIMEDOUT && longest_us < 50000 ? 0 : 1);
}
""", None, sanitize=False)

    def test_an_answer_that_never_ends_is_refused(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    while True:
                        self.wfile.write(b"x" * 1_000_000)
                except OSError:
                    self.close_connection = True

            def log_message(self, *args):
                pass

        self.run_client(r"""
int main(int argc, char **argv) {
    (void)argc;
    uint64_t r = start(argv[1], "", 0, 30000);
    run_until(r, MARROW_TLS_DONE);
    char text[256] = {0};
    marrow_tls_copy_err(r, (uint8_t *)text, sizeof(text) - 1);
    fprintf(stderr, "%d %s, %zu bytes\n", marrow_tls_curl_code(r), text, marrow_tls_available(r));
    if (marrow_tls_curl_code(r) != CURLE_FILESIZE_EXCEEDED || strstr(text, "64 MiB") == NULL) return 1;
    if (marrow_tls_available(r) > 64u * 1024 * 1024) return 2;
    marrow_tls_close(r);
    return 0;
}
""", Handler)

    def test_no_call_waits_for_a_slow_server(self):
        client = RUN_UNTIL + r"""
int main(int argc, char **argv) {
    (void)argc;
    char body[16] = {0};
    /* The headers, then the first and the second half, each come after 300 ms. */
    uint64_t w = start(argv[1], "", 1, 3000);
    if (run_until(w, MARROW_TLS_HEADERS) != MARROW_TLS_HEADERS) return 1;
    size_t n = 0;
    while (n < 6) {
        if (marrow_tls_available(w) == 0) {
            struct pollfd none;
            poll(&none, 0, 5);
            int64_t began = now_us();
            if (marrow_tls_step(w) == MARROW_TLS_DONE && marrow_tls_available(w) == 0) return 2;
            if (now_us() - began > longest_us) longest_us = now_us() - began;
        }
        n += marrow_tls_take(w, (uint8_t *)body + n, 2);
    }
    if (memcmp(body, "onetwo", 6) != 0 || run_until(w, MARROW_TLS_DONE) != MARROW_TLS_DONE) return 3;
    if (marrow_tls_curl_code(w) != CURLE_OK) return 4;
    marrow_tls_close(w);
    /* A request and a watch give up in time when no answer comes, and a watch can be left early. */
    for (uint32_t stream = 0; stream < 2; stream++) {
        uint64_t r = start(argv[1], "", stream, 100);
        run_until(r, MARROW_TLS_HEADERS);
        if (marrow_tls_curl_code(r) != CURLE_OPERATION_TIMEDOUT) return 5;
        marrow_tls_close(r);
    }
    uint64_t early = start(argv[1], "", 1, 3000);
    run_until(early, MARROW_TLS_HEADERS);
    marrow_tls_close(early);
    /* A connection with an unfinished answer must not serve another request. */
    if (g_marrow_idle_len != 0) return 6;
    fprintf(stderr, "longest call: %lld us\n", (long long)longest_us);
    return longest_us < 50000 ? 0 : 7;
}
"""

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                time.sleep(0.3)
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for part in (b"3\r\none\r\n", b"3\r\ntwo\r\n", b"0\r\n\r\n"):
                    self.wfile.flush()
                    time.sleep(0.3)
                    try:
                        self.wfile.write(part)
                    except OSError:
                        self.close_connection = True
                        return

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp, \
                http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.daemon_threads = True
            server.block_on_close = False
            threading.Thread(target=server.serve_forever, daemon=True).start()
            exe = Path(tmp) / "slow"
            subprocess.run(
                ["cc", "-fsanitize=address,undefined", "-I", str(Path(__file__).resolve().parent),
                 "-x", "c", "-", "-o", str(exe), "-lcurl", "-pthread"],
                input=client, text=True, check=True,
            )
            done = subprocess.run([exe, f"http://127.0.0.1:{server.server_port}/"], timeout=30,
                                  env=dict(os.environ, no_proxy="*", NO_PROXY="*"), capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
