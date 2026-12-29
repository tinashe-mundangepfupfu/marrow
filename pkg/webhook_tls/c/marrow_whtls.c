/*
 * TLS terminator for Marrow webhooks (Linux, OpenSSL 3).
 *
 * Accepts TLS connections and relays the decrypted bytes to a plain HTTP server on 127.0.0.1.
 * It never looks at the HTTP bytes and never calls into Blood.
 *
 * Threads: one acceptor plus one thread per connection. Every thread is joined, so none outlives
 * the handle. Only the owning connection thread ever touches an SSL object.
 *
 * What the caller must guarantee (pkg/webhook_tls/server.blood does):
 *   1. A handle comes from marrow_whtls_start and is not used during or after marrow_whtls_free.
 *   2. marrow_whtls_stop_accept and marrow_whtls_free are not called at the same time as each
 *      other. marrow_whtls_reload may run concurrently with stop_accept and with all traffic.
 *   3. The upstream loopback listener stays open until marrow_whtls_free has returned, so its port
 *      cannot be taken over by another process while connections are still relayed.
 *
 * Buffers are borrowed for the duration of one call. The private key buffer is wiped before the
 * call returns, whatever the result; the parsed key lives inside the SSL_CTX.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <limits.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <openssl/bio.h>
#include <openssl/crypto.h>
#include <openssl/err.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include <openssl/x509.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#if OPENSSL_VERSION_NUMBER < 0x30000000L
#error "marrow_whtls needs OpenSSL 3.0 or newer"
#endif

/* One TLS record. SSL_write of at most this much succeeds completely or not at all. */
#define CHUNK 16384
#define MAX_PEM (1024 * 1024)
#define MAX_CONNECTIONS 4096u
#define LISTEN_BACKLOG 512
/* A connection uses at most three descriptors: client, relay end, and the HTTP server's end. */
#define FDS_PER_CONNECTION 3u
#define FDS_RESERVED 64u
#define UPSTREAM_CONNECT_MS 5000
/* A peer that takes longer than this to accept one record is dropped, however slowly it reads. */
#define WRITE_MS 30000
#define LINGER_MS 2000
#define REAP_MS 1000
#define ACCEPT_PAUSE_MS 100

#if defined(__SANITIZE_ADDRESS__) || defined(__SANITIZE_THREAD__)
#define SANITIZED 1
#elif defined(__has_feature)
#if __has_feature(address_sanitizer) || __has_feature(thread_sanitizer)
#define SANITIZED 1
#endif
#endif
#ifdef SANITIZED
#define STACK_BYTES (2048 * 1024) /* Instrumented frames are several times larger. */
#else
#define STACK_BYTES (256 * 1024)
#endif

/* What a failure is about, so the caller can name the right file or address. Kept in step with
 * the SUBJECT_* constants in server.blood. */
enum subject { SUBJECT_SYSTEM = 0, SUBJECT_CERT = 1, SUBJECT_KEY = 2, SUBJECT_PAIR = 3, SUBJECT_BIND = 4 };

struct server;

typedef struct conn {
    struct server *server;
    SSL_CTX *ctx; /* one reference, owned by the slot until the thread takes it over */
    int fd;
    pthread_t thread;
    struct conn *next; /* link in free_list or done_list; guarded by server->mu */
} conn_t;

typedef struct server {
    pthread_mutex_t mu;
    pthread_cond_t all_done; /* active became 0; CLOCK_MONOTONIC */
    SSL_CTX *ctx;            /* guarded by mu; the handle owns one reference */
    conn_t *slots;           /* fixed array; a slot is running, in free_list, or in done_list */
    conn_t *free_list;       /* guarded by mu */
    conn_t *done_list;       /* finished threads that still have to be joined; guarded by mu */
    uint32_t active;         /* running connection threads; guarded by mu */
    atomic_bool killed;      /* same meaning as kill_ev, for loops that never have to wait */
    int listen_fd;
    /* eventfds that are written once and never read, so every poller sees them from then on. */
    int stop_ev;    /* the acceptor exits */
    int quiesce_ev; /* connections that carry no request exit */
    int kill_ev;    /* every connection exits */
    uint16_t port;
    uint16_t upstream_port;
    int64_t handshake_ms;
    int64_t first_byte_ms;
    int64_t idle_ms;
    pthread_t acceptor;
    bool accepting;
} server_t;

typedef struct {
    uint8_t *text;
    size_t len;
    uint32_t *subject;
} report_t;

static int64_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static void report(const report_t *r, enum subject subject, const char *message, const char *detail) {
    *r->subject = (uint32_t)subject;
    if (r->len == 0) return;
    bool has_detail = detail != NULL && detail[0] != '\0';
    snprintf((char *)r->text, r->len, "%s%s%s", message, has_detail ? ": " : "", has_detail ? detail : "");
}

/* OpenSSL reason strings are constants; they never contain key or certificate bytes. */
static void report_ssl(const report_t *r, enum subject subject, const char *message) {
    unsigned long code = ERR_peek_last_error();
    report(r, subject, message, code != 0 ? ERR_reason_error_string(code) : NULL);
    ERR_clear_error();
}

static void report_errno(const report_t *r, enum subject subject, const char *message, int err) {
    char buf[128];
    /* _GNU_SOURCE selects the variant that returns the string, thread-safe unlike strerror. */
    report(r, subject, message, strerror_r(err, buf, sizeof buf));
}

/* ---- Certificates --------------------------------------------------------------------------- */

/* Without this OpenSSL would prompt on the terminal for an encrypted key. */
static int refuse_passphrase(char *buf, int size, int rwflag, void *arg) {
    (void)buf; (void)size; (void)rwflag; (void)arg;
    return -1;
}

static int select_http11(SSL *ssl, const unsigned char **out, unsigned char *out_len,
                         const unsigned char *in, unsigned int in_len, void *arg) {
    static const unsigned char http11[] = {8, 'h', 't', 't', 'p', '/', '1', '.', '1'};
    (void)ssl; (void)arg;
    unsigned char *chosen = NULL;
    if (SSL_select_next_proto(&chosen, out_len, http11, sizeof http11, in, in_len) != OPENSSL_NPN_NEGOTIATED)
        return SSL_TLSEXT_ERR_ALERT_FATAL;
    *out = chosen; /* points into http11, which is static */
    return SSL_TLSEXT_ERR_OK;
}

static bool configure_protocol(SSL_CTX *ctx) {
    /* A system-wide openssl.cnf may already have changed ctx, so everything is set explicitly. */
    SSL_CTX_set_security_level(ctx, 2);
    if (SSL_CTX_set_min_proto_version(ctx, TLS1_2_VERSION) != 1) return false;
    if (SSL_CTX_set_max_proto_version(ctx, 0) != 1) return false;
    if (SSL_CTX_set_cipher_list(ctx, "ECDHE+AESGCM:ECDHE+CHACHA20") != 1) return false;
    if (SSL_CTX_set_ciphersuites(ctx, "TLS_AES_128_GCM_SHA256:TLS_AES_256_GCM_SHA384:"
                                      "TLS_CHACHA20_POLY1305_SHA256") != 1) return false;
    SSL_CTX_set_options(ctx, SSL_OP_NO_RENEGOTIATION | SSL_OP_NO_COMPRESSION | SSL_OP_NO_TICKET);
    /* No resumption: a session must never outlive the certificate it was made with. */
    SSL_CTX_set_session_cache_mode(ctx, SSL_SESS_CACHE_OFF);
    if (SSL_CTX_set_num_tickets(ctx, 0) != 1) return false;
    SSL_CTX_set_mode(ctx, SSL_MODE_RELEASE_BUFFERS);
    SSL_CTX_set_alpn_select_cb(ctx, select_http11, NULL);
    return true;
}

static void format_time(const ASN1_TIME *t, char *out, size_t len) {
    out[0] = '\0';
    BIO *bio = BIO_new(BIO_s_mem());
    if (bio == NULL) return;
    if (ASN1_TIME_print(bio, t) == 1) {
        int n = BIO_read(bio, out, (int)len - 1);
        out[n > 0 ? n : 0] = '\0';
    }
    BIO_free(bio);
}

static bool check_validity(X509 *leaf, const report_t *r) {
    char when[64];
    /* X509_cmp_current_time returns 0 for a time it cannot parse. */
    int before = X509_cmp_current_time(X509_get0_notBefore(leaf));
    int after = X509_cmp_current_time(X509_get0_notAfter(leaf));
    if (before == 0 || after == 0) {
        report(r, SUBJECT_CERT, "certificate has an unreadable validity period", NULL);
        return false;
    }
    if (after < 0) {
        format_time(X509_get0_notAfter(leaf), when, sizeof when);
        report(r, SUBJECT_CERT, "certificate has expired on", when);
        return false;
    }
    if (before > 0) {
        format_time(X509_get0_notBefore(leaf), when, sizeof when);
        report(r, SUBJECT_CERT, "certificate is not valid before", when);
        return false;
    }
    return true;
}

/* Adds the certificates that follow the leaf. The end of the file is the only accepted stop. */
static bool add_chain(SSL_CTX *ctx, BIO *bio, const report_t *r) {
    for (;;) {
        ERR_clear_error();
        X509 *ca = PEM_read_bio_X509(bio, NULL, refuse_passphrase, NULL);
        if (ca == NULL) {
            unsigned long code = ERR_peek_last_error();
            if (ERR_GET_LIB(code) == ERR_LIB_PEM && ERR_GET_REASON(code) == PEM_R_NO_START_LINE) {
                ERR_clear_error();
                return true;
            }
            report_ssl(r, SUBJECT_CERT, "a certificate after the first one is malformed");
            return false;
        }
        if (SSL_CTX_add0_chain_cert(ctx, ca) != 1) {
            X509_free(ca);
            report_ssl(r, SUBJECT_CERT, "a certificate after the first one was rejected");
            return false;
        }
    }
}

/* Parses and checks a pair and wipes `key`. Returns a new reference, or NULL after a report. */
static SSL_CTX *load_pair(const uint8_t *cert, size_t cert_len, uint8_t *key, size_t key_len, const report_t *r) {
    SSL_CTX *ctx = NULL;
    BIO *cert_bio = NULL, *key_bio = NULL;
    X509 *leaf = NULL;
    EVP_PKEY *pkey = NULL;
    bool ok = false;

    ERR_clear_error();
    if (cert_len == 0 || cert_len > MAX_PEM) {
        report(r, SUBJECT_CERT, "certificate file is empty or larger than 1 MiB", NULL);
        goto done;
    }
    if (key_len == 0 || key_len > MAX_PEM) {
        report(r, SUBJECT_KEY, "private key file is empty or larger than 1 MiB", NULL);
        goto done;
    }
    ctx = SSL_CTX_new(TLS_server_method());
    /* Read-only views: neither BIO copies the PEM text. */
    cert_bio = BIO_new_mem_buf(cert, (int)cert_len);
    key_bio = BIO_new_mem_buf(key, (int)key_len);
    if (ctx == NULL || cert_bio == NULL || key_bio == NULL || !configure_protocol(ctx)) {
        report_ssl(r, SUBJECT_SYSTEM, "OpenSSL could not be configured");
        goto done;
    }
    leaf = PEM_read_bio_X509(cert_bio, NULL, refuse_passphrase, NULL);
    if (leaf == NULL) {
        report_ssl(r, SUBJECT_CERT, "certificate is not valid PEM");
        goto done;
    }
    pkey = PEM_read_bio_PrivateKey(key_bio, NULL, refuse_passphrase, NULL);
    if (pkey == NULL) {
        report_ssl(r, SUBJECT_KEY, "private key is not a valid unencrypted PEM key");
        goto done;
    }
    if (X509_check_private_key(leaf, pkey) != 1) {
        ERR_clear_error();
        report(r, SUBJECT_PAIR, "private key does not match the certificate", NULL);
        goto done;
    }
    if (!check_validity(leaf, r)) goto done;
    if (SSL_CTX_use_certificate(ctx, leaf) != 1) {
        report_ssl(r, SUBJECT_CERT, "certificate was rejected");
        goto done;
    }
    if (!add_chain(ctx, cert_bio, r)) goto done;
    if (SSL_CTX_use_PrivateKey(ctx, pkey) != 1) {
        report_ssl(r, SUBJECT_KEY, "private key was rejected");
        goto done;
    }
    ok = true;
done:
    X509_free(leaf);
    EVP_PKEY_free(pkey);
    BIO_free(cert_bio);
    BIO_free(key_bio);
    if (key_len > 0) OPENSSL_cleanse(key, key_len);
    if (!ok) {
        SSL_CTX_free(ctx);
        ctx = NULL;
    }
    return ctx;
}

/* ---- Waiting -------------------------------------------------------------------------------- */

static void raise_event(int fd) {
    uint64_t one = 1;
    while (write(fd, &one, sizeof one) < 0 && errno == EINTR) {}
}

static bool transient(int err) { return err == EAGAIN || err == EWOULDBLOCK || err == EINTR; }

enum wait_result { WAIT_READY, WAIT_TIMEOUT, WAIT_SHUTDOWN };

/*
 * Waits until one of `io` (at most two) is ready, `deadline` passes, or the server shuts down.
 * `idle` marks a connection that carries no request, which also ends when quiescing. Entries
 * without events are skipped: poll reports POLLHUP regardless of events, which would spin.
 */
static enum wait_result wait_io(server_t *s, const struct pollfd *io, size_t count, bool idle, int64_t deadline) {
    struct pollfd p[4] = {
        {.fd = s->kill_ev, .events = POLLIN},
        {.fd = idle ? s->quiesce_ev : -1, .events = POLLIN},
        {.fd = -1},
        {.fd = -1},
    };
    for (size_t i = 0; i < count && i < 2; i++)
        if (io[i].events != 0) p[2 + i] = (struct pollfd){.fd = io[i].fd, .events = io[i].events};
    for (;;) {
        int64_t left = deadline - now_ms();
        if (left <= 0) return WAIT_TIMEOUT;
        int n = poll(p, 4, left > INT_MAX ? INT_MAX : (int)left);
        if (n < 0) {
            if (errno == EINTR) continue;
            return WAIT_SHUTDOWN; /* out of memory: give up this connection only */
        }
        if (n == 0) continue;
        if (p[0].revents != 0 || p[1].revents != 0) return WAIT_SHUTDOWN;
        return WAIT_READY;
    }
}

static enum wait_result wait_one(server_t *s, int fd, short events, bool idle, int64_t deadline) {
    struct pollfd io = {.fd = fd, .events = events};
    return wait_io(s, &io, 1, idle, deadline);
}

/* ---- One connection ------------------------------------------------------------------------- */

/* poll events an unfinished SSL call is waiting for, or 0 when it failed for good. */
static short wanted_events(int ssl_error) {
    if (ssl_error == SSL_ERROR_WANT_READ) return POLLIN;
    if (ssl_error == SSL_ERROR_WANT_WRITE) return POLLOUT;
    return 0;
}

static bool handshake(server_t *s, SSL *ssl, int fd) {
    int64_t deadline = now_ms() + s->handshake_ms;
    for (;;) {
        ERR_clear_error();
        int n = SSL_accept(ssl);
        if (n == 1) return true;
        short events = wanted_events(SSL_get_error(ssl, n));
        if (events == 0 || wait_one(s, fd, events, true, deadline) != WAIT_READY) return false;
    }
}

/* Reads the first decrypted bytes. Returns 0 when the peer sent none in time or went away. */
static size_t first_bytes(server_t *s, SSL *ssl, int fd, uint8_t *in) {
    int64_t deadline = now_ms() + s->first_byte_ms;
    for (;;) {
        ERR_clear_error();
        int n = SSL_read(ssl, in, CHUNK);
        if (n > 0) return (size_t)n;
        int error = SSL_get_error(ssl, n);
        short events = wanted_events(error);
        if (events != 0 && wait_one(s, fd, events, true, deadline) == WAIT_READY) continue;
        /* SSL_shutdown is not allowed after a fatal error; here the session is still usable. */
        if (events != 0 || error == SSL_ERROR_ZERO_RETURN) SSL_shutdown(ssl);
        return 0;
    }
}

static int connect_upstream(server_t *s) {
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) return -1;
    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_port = htons(s->upstream_port),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    int one = 1;
    (void)setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (connect(fd, (struct sockaddr *)&addr, sizeof addr) == 0) return fd;
    if (errno == EINPROGRESS || errno == EINTR) {
        int err = 0;
        socklen_t len = sizeof err;
        if (wait_one(s, fd, POLLOUT, false, now_ms() + UPSTREAM_CONNECT_MS) == WAIT_READY &&
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &len) == 0 && err == 0)
            return fd;
    }
    close(fd);
    return -1;
}

/*
 * Copies bytes both ways until the HTTP server closes its side. `in` already holds `in_len` bytes.
 * Returns true when the response was delivered completely and the TLS session is still usable.
 *
 * Each direction has one buffer and is only refilled once empty, which gives backpressure. The
 * repeated SSL_write after WANT_WRITE passes the same buffer and length, as OpenSSL requires.
 */
static bool relay(server_t *s, SSL *ssl, int fd, int up, uint8_t *in, size_t in_len, uint8_t *out) {
    size_t in_off = 0, out_off = 0, out_len = 0;
    bool client_done = false;  /* nothing more is read from the client */
    bool up_shut = false;      /* our write side towards the HTTP server is closed */
    bool up_done = false;      /* nothing more is read from the HTTP server */
    bool complete = true;      /* false when the HTTP server's side was reset */
    int64_t idle_deadline = now_ms() + s->idle_ms;
    int64_t write_deadline = 0;

    for (;;) {
        bool progress = false;
        short client_events = 0;
        if (atomic_load(&s->killed)) return false;

        if (!client_done && in_off == in_len) {
            ERR_clear_error();
            int n = SSL_read(ssl, in, CHUNK);
            if (n > 0) {
                in_off = 0;
                in_len = (size_t)n;
                progress = true;
            } else {
                int error = SSL_get_error(ssl, n);
                if (error == SSL_ERROR_ZERO_RETURN) {
                    client_done = true;
                } else {
                    /* A connection cut without close_notify also ends here, and is aborted. */
                    client_events = wanted_events(error);
                    if (client_events == 0) return false;
                }
            }
        }
        if (in_off < in_len) {
            ssize_t n = send(up, in + in_off, in_len - in_off, MSG_NOSIGNAL);
            if (n > 0) {
                in_off += (size_t)n;
                progress = true;
            } else if (n < 0 && !transient(errno)) {
                /* The server stopped reading, for example after answering 413. Its answer may
                 * still be waiting, so only this direction ends. */
                in_off = in_len;
                client_done = true;
                up_shut = true;
            }
        }
        if (client_done && in_off == in_len && !up_shut) {
            shutdown(up, SHUT_WR);
            up_shut = true;
        }
        if (!up_done && out_off == out_len) {
            ssize_t n = recv(up, out, CHUNK, 0);
            if (n > 0) {
                out_off = 0;
                out_len = (size_t)n;
                write_deadline = now_ms() + WRITE_MS;
                progress = true;
            } else if (n == 0) {
                up_done = true;
            } else if (!transient(errno)) {
                up_done = true;
                complete = false;
            }
        }
        if (out_off < out_len) {
            ERR_clear_error();
            int n = SSL_write(ssl, out + out_off, (int)(out_len - out_off));
            if (n > 0) {
                out_off += (size_t)n;
                progress = true;
            } else if (SSL_get_error(ssl, n) == SSL_ERROR_WANT_WRITE) {
                client_events |= POLLOUT;
            } else {
                /* WANT_READ cannot happen without renegotiation; waiting for it could spin. */
                return false;
            }
        }
        if (up_done && out_off == out_len) return complete;
        if (progress) {
            idle_deadline = now_ms() + s->idle_ms;
            continue;
        }

        short up_events = 0;
        if (!up_done && out_off == out_len) up_events |= POLLIN;
        if (in_off < in_len) up_events |= POLLOUT;
        struct pollfd io[2] = {{.fd = fd, .events = client_events}, {.fd = up, .events = up_events}};
        int64_t deadline = idle_deadline;
        if (out_off < out_len && write_deadline < deadline) deadline = write_deadline;
        if (wait_io(s, io, 2, false, deadline) != WAIT_READY) return false;
    }
}

/*
 * Closes the write side and discards input for a moment. Closing at once while the client is still
 * sending makes the kernel reset the connection, and the client would lose the answer (a 413).
 */
static void linger(server_t *s, int fd, uint8_t *scratch) {
    int64_t deadline = now_ms() + LINGER_MS;
    if (shutdown(fd, SHUT_WR) != 0) return;
    while (now_ms() < deadline && !atomic_load(&s->killed)) {
        ssize_t n = recv(fd, scratch, CHUNK, 0);
        if (n > 0) continue;
        if (n == 0 || !transient(errno)) return;
        if (wait_one(s, fd, POLLIN, true, deadline) != WAIT_READY) return;
    }
}

static void serve_connection(server_t *s, SSL *ssl, int fd) {
    if (SSL_set_fd(ssl, fd) != 1 || !handshake(s, ssl, fd)) return;
    uint8_t *buffers = malloc(2 * CHUNK);
    if (buffers == NULL) return;
    uint8_t *in = buffers, *out = buffers + CHUNK;
    /* The HTTP server only learns about a connection once a request arrives, so port scans and
     * idle clients never take one of its slots. */
    size_t in_len = first_bytes(s, ssl, fd, in);
    int up = in_len > 0 ? connect_upstream(s) : -1;
    if (up >= 0) {
        bool complete = relay(s, ssl, fd, up, in, in_len, out);
        close(up);
        if (complete) {
            ERR_clear_error();
            SSL_shutdown(ssl);
            linger(s, fd, in);
        }
    }
    /* Reviews can contain Secrets. */
    OPENSSL_cleanse(buffers, 2 * CHUNK);
    free(buffers);
}

static void *connection_main(void *arg) {
    conn_t *c = arg;
    server_t *s = c->server;
    int fd = c->fd;
    SSL *ssl = SSL_new(c->ctx); /* takes its own reference */
    SSL_CTX_free(c->ctx);
    c->ctx = NULL;
    if (ssl != NULL) {
        serve_connection(s, ssl, fd);
        SSL_free(ssl); /* does not close fd: SSL_set_fd uses BIO_NOCLOSE */
    }
    close(fd);
    OPENSSL_thread_stop();
    pthread_mutex_lock(&s->mu);
    c->next = s->done_list;
    s->done_list = c;
    s->active--;
    if (s->active == 0) pthread_cond_broadcast(&s->all_done);
    pthread_mutex_unlock(&s->mu);
    return NULL;
}

/* ---- Acceptor ------------------------------------------------------------------------------- */

/* Joins finished threads and frees their slots. They no longer hold or need the lock. */
static void reap(server_t *s) {
    pthread_mutex_lock(&s->mu);
    conn_t *done = s->done_list;
    s->done_list = NULL;
    pthread_mutex_unlock(&s->mu);
    while (done != NULL) {
        conn_t *next = done->next;
        pthread_join(done->thread, NULL);
        pthread_mutex_lock(&s->mu);
        done->next = s->free_list;
        s->free_list = done;
        pthread_mutex_unlock(&s->mu);
        done = next;
    }
}

/* Takes ownership of `fd`. */
static void start_connection(server_t *s, const pthread_attr_t *attr, int fd) {
    pthread_mutex_lock(&s->mu);
    conn_t *c = s->free_list;
    if (c != NULL) {
        s->free_list = c->next;
        s->active++;
        SSL_CTX_up_ref(s->ctx);
        c->ctx = s->ctx;
    }
    pthread_mutex_unlock(&s->mu);
    if (c == NULL) {
        close(fd);
        return;
    }
    c->next = NULL;
    c->server = s;
    c->fd = fd;
    int one = 1;
    (void)setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (pthread_create(&c->thread, attr, connection_main, c) == 0) return;
    close(fd);
    SSL_CTX_free(c->ctx);
    c->ctx = NULL;
    pthread_mutex_lock(&s->mu);
    c->next = s->free_list;
    s->free_list = c;
    s->active--;
    pthread_mutex_unlock(&s->mu);
}

static void *accept_main(void *arg) {
    server_t *s = arg;
    pthread_attr_t attr;
    /* On failure threads get the default, larger stack: wasteful but correct. */
    bool have_attr = pthread_attr_init(&attr) == 0;
    if (have_attr) (void)pthread_attr_setstacksize(&attr, STACK_BYTES);
    for (;;) {
        struct pollfd p[2] = {{.fd = s->stop_ev, .events = POLLIN}, {.fd = s->listen_fd, .events = POLLIN}};
        int n = poll(p, 2, REAP_MS);
        reap(s);
        if (n > 0 && p[0].revents != 0) break;
        if (n == 0) continue;
        bool pause = n < 0 && errno != EINTR;
        if (n > 0) {
            int fd = accept4(s->listen_fd, NULL, NULL, SOCK_CLOEXEC | SOCK_NONBLOCK);
            if (fd >= 0) {
                start_connection(s, have_attr ? &attr : NULL, fd);
                continue;
            }
            pause = !transient(errno) && errno != ECONNABORTED;
        }
        /* Out of descriptors or memory: the listener stays readable, so back off, do not spin. */
        if (pause) {
            struct pollfd stop = {.fd = s->stop_ev, .events = POLLIN};
            (void)poll(&stop, 1, ACCEPT_PAUSE_MS);
        }
    }
    if (have_attr) pthread_attr_destroy(&attr);
    return NULL;
}

/* ---- Interface ------------------------------------------------------------------------------ */

/*
 * Blocks asynchronous signals in the threads created next, so SIGTERM reaches the Blood signal
 * watcher and SIGPIPE from a TLS write to a closed socket becomes EPIPE. Signals raised by a
 * thread's own fault stay enabled, otherwise crash handlers could not report them.
 */
static int block_async_signals(sigset_t *previous) {
    sigset_t set;
    sigfillset(&set);
    sigdelset(&set, SIGSEGV);
    sigdelset(&set, SIGBUS);
    sigdelset(&set, SIGFPE);
    sigdelset(&set, SIGILL);
    sigdelset(&set, SIGTRAP);
    sigdelset(&set, SIGABRT);
    return pthread_sigmask(SIG_SETMASK, &set, previous);
}

/* Lowers `wanted` so that a full server cannot run the process out of descriptors. */
static uint32_t limit_by_descriptors(uint32_t wanted) {
    struct rlimit limit;
    if (getrlimit(RLIMIT_NOFILE, &limit) != 0 || limit.rlim_cur == RLIM_INFINITY) return wanted;
    if (limit.rlim_cur <= FDS_RESERVED) return 0;
    rlim_t room = (limit.rlim_cur - FDS_RESERVED) / FDS_PER_CONNECTION;
    return room < wanted ? (uint32_t)room : wanted;
}

static bool open_listener(server_t *s, uint32_t ip, uint16_t port, const report_t *r) {
    s->listen_fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (s->listen_fd < 0) {
        report_errno(r, SUBJECT_BIND, "cannot create a socket", errno);
        return false;
    }
    int one = 1;
    (void)setsockopt(s->listen_fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = htonl(ip)};
    socklen_t len = sizeof addr;
    if (bind(s->listen_fd, (struct sockaddr *)&addr, sizeof addr) != 0 ||
        listen(s->listen_fd, LISTEN_BACKLOG) != 0 ||
        getsockname(s->listen_fd, (struct sockaddr *)&addr, &len) != 0) {
        report_errno(r, SUBJECT_BIND, "cannot listen", errno);
        return false;
    }
    s->port = ntohs(addr.sin_port);
    return true;
}

static bool init_sync(server_t *s) {
    pthread_condattr_t attr;
    if (pthread_mutex_init(&s->mu, NULL) != 0) return false;
    if (pthread_condattr_init(&attr) != 0) {
        pthread_mutex_destroy(&s->mu);
        return false;
    }
    bool ok = pthread_condattr_setclock(&attr, CLOCK_MONOTONIC) == 0 && pthread_cond_init(&s->all_done, &attr) == 0;
    pthread_condattr_destroy(&attr);
    if (!ok) pthread_mutex_destroy(&s->mu);
    return ok;
}

static void close_if_open(int fd) {
    if (fd >= 0) close(fd);
}

/* Releases everything. No thread may be running. */
static void destroy(server_t *s) {
    close_if_open(s->listen_fd);
    close_if_open(s->stop_ev);
    close_if_open(s->quiesce_ev);
    close_if_open(s->kill_ev);
    SSL_CTX_free(s->ctx);
    free(s->slots);
    pthread_cond_destroy(&s->all_done);
    pthread_mutex_destroy(&s->mu);
    free(s);
}

static server_t *from_handle(uint64_t handle) { return (server_t *)(uintptr_t)handle; }

/*
 * Starts serving. Returns a handle, or 0 with `subject` and a NUL-terminated `text`. On success
 * `text` is empty or holds a warning the caller should log.
 */
uint64_t marrow_whtls_start(uint32_t ip, uint32_t port, uint32_t upstream_port,
                            const uint8_t *cert, size_t cert_len, uint8_t *key, size_t key_len,
                            uint32_t max_connections, int64_t handshake_ms, int64_t first_byte_ms, int64_t idle_ms,
                            uint32_t *subject, uint8_t *text, size_t text_len) {
    report_t r = {.text = text, .len = text_len, .subject = subject};
    *subject = SUBJECT_SYSTEM;
    if (text_len > 0) text[0] = '\0';

    SSL_CTX *ctx = load_pair(cert, cert_len, key, key_len, &r); /* first, so the key is always wiped */
    if (ctx == NULL) return 0;
    if (port > UINT16_MAX || upstream_port == 0 || upstream_port > UINT16_MAX || max_connections == 0 ||
        max_connections > MAX_CONNECTIONS || handshake_ms <= 0 || first_byte_ms <= 0 || idle_ms <= 0) {
        report(&r, SUBJECT_SYSTEM, "invalid argument", NULL);
        SSL_CTX_free(ctx);
        return 0;
    }
    uint32_t slots = limit_by_descriptors(max_connections);
    if (slots == 0) {
        report(&r, SUBJECT_SYSTEM, "the open file limit is too low to serve connections", NULL);
        SSL_CTX_free(ctx);
        return 0;
    }
    server_t *s = calloc(1, sizeof *s);
    if (s == NULL || !init_sync(s)) {
        report(&r, SUBJECT_SYSTEM, "out of memory", NULL);
        free(s);
        SSL_CTX_free(ctx);
        return 0;
    }
    s->ctx = ctx;
    atomic_init(&s->killed, false);
    s->upstream_port = (uint16_t)upstream_port;
    s->handshake_ms = handshake_ms;
    s->first_byte_ms = first_byte_ms;
    s->idle_ms = idle_ms;
    s->listen_fd = -1;
    s->stop_ev = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    s->quiesce_ev = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    s->kill_ev = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    s->slots = calloc(slots, sizeof *s->slots);
    if (s->stop_ev < 0 || s->quiesce_ev < 0 || s->kill_ev < 0 || s->slots == NULL) {
        report(&r, SUBJECT_SYSTEM, "out of descriptors or memory", NULL);
        destroy(s);
        return 0;
    }
    for (uint32_t i = 0; i < slots; i++) {
        s->slots[i].next = s->free_list;
        s->free_list = &s->slots[i];
    }
    if (!open_listener(s, ip, (uint16_t)port, &r)) {
        destroy(s);
        return 0;
    }
    sigset_t previous;
    int err = block_async_signals(&previous);
    if (err == 0) {
        err = pthread_create(&s->acceptor, NULL, accept_main, s);
        (void)pthread_sigmask(SIG_SETMASK, &previous, NULL);
    }
    if (err != 0) {
        report_errno(&r, SUBJECT_SYSTEM, "cannot start a thread", err);
        destroy(s);
        return 0;
    }
    s->accepting = true;
    if (slots < max_connections && text_len > 0)
        snprintf((char *)text, text_len, "the open file limit allows only %u of %u connections", slots, max_connections);
    return (uint64_t)(uintptr_t)s;
}

/* The bound TCP port, which differs from the requested one when that was 0. */
uint32_t marrow_whtls_port(uint64_t handle) {
    return handle != 0 ? from_handle(handle)->port : 0;
}

/*
 * Serves new connections with another pair. Returns 1, or 0 with a report and the old pair still
 * active. Open connections keep the SSL_CTX they started with through their own reference.
 */
uint32_t marrow_whtls_reload(uint64_t handle, const uint8_t *cert, size_t cert_len, uint8_t *key, size_t key_len,
                             uint32_t *subject, uint8_t *text, size_t text_len) {
    report_t r = {.text = text, .len = text_len, .subject = subject};
    *subject = SUBJECT_SYSTEM;
    if (text_len > 0) text[0] = '\0';
    SSL_CTX *fresh = load_pair(cert, cert_len, key, key_len, &r);
    if (fresh == NULL) return 0;
    if (handle == 0) {
        SSL_CTX_free(fresh);
        return 0;
    }
    server_t *s = from_handle(handle);
    pthread_mutex_lock(&s->mu);
    SSL_CTX *old = s->ctx;
    s->ctx = fresh;
    pthread_mutex_unlock(&s->mu);
    SSL_CTX_free(old);
    return 1;
}

/* Closes the listener. Accepted connections go on. Calling it again does nothing. */
void marrow_whtls_stop_accept(uint64_t handle) {
    if (handle == 0) return;
    server_t *s = from_handle(handle);
    if (!s->accepting) return;
    raise_event(s->stop_ev);
    pthread_join(s->acceptor, NULL);
    s->accepting = false;
    close(s->listen_fd);
    s->listen_fd = -1;
}

/*
 * Stops accepting, closes connections without a request, gives the others `grace_ms` to deliver
 * their last bytes, then ends them and releases the handle. Bounded: a connection thread only ever
 * blocks in poll, which kill_ev wakes.
 */
void marrow_whtls_free(uint64_t handle, int64_t grace_ms) {
    if (handle == 0) return;
    server_t *s = from_handle(handle);
    marrow_whtls_stop_accept(handle);
    raise_event(s->quiesce_ev);

    if (grace_ms < 0) grace_ms = 0;
    if (grace_ms > 60000) grace_ms = 60000;
    int64_t until = now_ms() + grace_ms;
    struct timespec deadline = {.tv_sec = until / 1000, .tv_nsec = (until % 1000) * 1000000};
    pthread_mutex_lock(&s->mu);
    while (s->active > 0 && pthread_cond_timedwait(&s->all_done, &s->mu, &deadline) != ETIMEDOUT) {}
    pthread_mutex_unlock(&s->mu);

    atomic_store(&s->killed, true);
    raise_event(s->kill_ev);
    pthread_mutex_lock(&s->mu);
    while (s->active > 0) pthread_cond_wait(&s->all_done, &s->mu);
    pthread_mutex_unlock(&s->mu);
    reap(s);
    destroy(s);
}
