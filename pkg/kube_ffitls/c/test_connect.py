"""Regression test for the native watch through an HTTPS CONNECT proxy."""

import os
from pathlib import Path
import socket
import subprocess
import tempfile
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


if __name__ == "__main__":
    unittest.main()
