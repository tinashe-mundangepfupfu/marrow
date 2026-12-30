/* Test client: sends TLS 1.3 key updates without pause. Arguments: port, seconds, send a byte first.
 * Prints how many whole seconds the server let the connection live. */
#include <arpa/inet.h>
#include <openssl/ssl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <time.h>

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    signal(SIGPIPE, SIG_IGN);
    SSL_CTX *ctx = SSL_CTX_new(TLS_client_method());
    SSL_CTX_set_min_proto_version(ctx, TLS1_3_VERSION);
    /* Set when the server under test requires a client certificate. */
    const char *cert = getenv("WHTLS_CLIENT_CERT"), *key = getenv("WHTLS_CLIENT_KEY");
    if (cert != NULL && key != NULL &&
        (SSL_CTX_use_certificate_file(ctx, cert, SSL_FILETYPE_PEM) != 1 ||
         SSL_CTX_use_PrivateKey_file(ctx, key, SSL_FILETYPE_PEM) != 1))
        return 1;
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons((uint16_t)atoi(argv[1])),
                               .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (connect(fd, (struct sockaddr *)&addr, sizeof addr) != 0) return 1;
    SSL *ssl = SSL_new(ctx);
    SSL_set_fd(ssl, fd);
    if (SSL_connect(ssl) != 1) return 1;
    if (atoi(argv[3]) != 0) SSL_write(ssl, "P", 1);
    time_t start = time(NULL);
    while (time(NULL) < start + atoi(argv[2]))
        if (SSL_key_update(ssl, SSL_KEY_UPDATE_NOT_REQUESTED) != 1 || SSL_do_handshake(ssl) != 1) break;
    printf("%ld\n", (long)(time(NULL) - start));
    return 0;
}
