"""Regression tests for the native driver: CONNECT proxies and connection reuse."""

import http.server
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import unittest


class ConnectTest(unittest.TestCase):
    def test_tunnel_headers_do_not_open_watch(self):
        # Launch an isolated client so proxy environment variables stay local.
        client = r"""
#include "marrow_tls.c"
int main(void) {
    const uint8_t url[] = "https://cluster.invalid/watch";
    uint64_t stream = marrow_tls_stream_open(
        (const uint8_t *)"GET", 3, url, sizeof(url) - 1,
        NULL, 0, NULL, 0, NULL, 0, NULL, 0, NULL, 0,
        MARROW_TLS_FLAG_VERIFY_HOSTNAME, 3000);
    int code = marrow_tls_stream_curl_code(stream);
    int status = marrow_tls_stream_status(stream);
    marrow_tls_stream_close(stream);
    return code != CURLE_OK && status == 0 ? 0 : 1;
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
        client = r"""
#include "marrow_tls.c"
static int get(const char *url, const char *key) {
    uint64_t r = marrow_tls_request(
        (const uint8_t *)"GET", 3, (const uint8_t *)url, strlen(url),
        NULL, 0, NULL, 0, NULL, 0, NULL, 0, (const uint8_t *)key, strlen(key),
        MARROW_TLS_FLAG_VERIFY_HOSTNAME, 3000);
    int ok = marrow_tls_resp_curl_code(r) == CURLE_OK && marrow_tls_resp_status(r) == 200;
    marrow_tls_resp_free(r);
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


if __name__ == "__main__":
    unittest.main()
