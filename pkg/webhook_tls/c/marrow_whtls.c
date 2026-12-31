/*
 * TLS terminator for Marrow webhooks (Linux, OpenSSL 3).
 *
 * Accepts TLS connections and relays the decrypted bytes to a plain HTTP server on 127.0.0.1.
 * It never calls into Blood, and never changes or interprets the HTTP bytes it relays. It only
 * counts them against the request's Content-Length, to know which connections still wait for their
 * client. That is a hint for eviction and decides nothing else.
 *
 * One connection carries one request. The HTTP server announces that with "Connection: close", so
 * clients do not try to reuse a connection that is about to end, and everything a client sent is
 * freed with it.
 *
 * Memory: the HTTP server buffers whole requests, so this file bounds them. Each connection may have
 * FREE_BYTES without an answer; what exceeds that is charged to one budget for all connections.
 * Beyond MEDIUM_BYTES a request must first reserve room for one of the largest size. Without that,
 * several large requests could each hold a part of the budget and wait for the others forever.
 * Charges are given back only after the HTTP server has closed its side and freed the bytes.
 *
 * Slots: a connection occupies one of a fixed number of slots, and any thread may ask for it to end.
 *   - Between take_slot and the push onto done_list, the slot belongs to its connection thread. Only
 *     that thread closes fd, frees the SSL object and gives the slot back, each exactly once.
 *   - The acceptor alone takes slots from free_list and, through reap, returns joined ones to it.
 *     After the acceptor has ended, marrow_whtls_free reaps.
 *   - Everybody else only asks: evict_locked sets `evicted` and calls shutdown, which releases
 *     nothing. It holds mu and checks `open`, which the owner clears under mu before close, so it
 *     can never hit a descriptor number that was closed or used again.
 *   - An evicted slot is no candidate any more, so it is asked once.
 *   - A connection whose request has arrived completely is never evicted for another one until its
 *     answer has been on the way for ANSWER_GRACE_MS. Both sides decide under mu, so either the
 *     request is complete first, or it is evicted first and its last bytes are never passed on.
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
#include <openssl/x509v3.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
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
/* The kernel's own limit, 4096 by default, applies too. When this queue overflows, new clients only
 * try again after 1, then 3 seconds, which is long for a review. */
#define LISTEN_BACKLOG 4096
/* A connection uses at most three descriptors: client, relay end, and the HTTP server's end. */
#define FDS_PER_CONNECTION 3u
#define FDS_RESERVED 64u
#define UPSTREAM_CONNECT_MS 5000
/* A peer that takes longer than this to accept one record is dropped, however slowly it reads. */
#define WRITE_MS 30000
#define LINGER_MS 2000
#define REAP_MS 1000
#define ACCEPT_PAUSE_MS 100
/* Request bytes a connection may send without drawing on the budget. Most reviews fit, so they get
 * through while others exhaust it. */
#define FREE_BYTES (32 * 1024)
/* From the first request byte to the first answer byte, and again from there to the last one. The
 * API server never waits longer than 30 s for a webhook. */
#define REQUEST_MS 30000
#define MEDIUM_BYTES (1024 * 1024)
/* How long a connection waits for budget before the oldest request that holds some is closed. */
#define BUDGET_WAIT_MS 1000
/* How long a large request may keep its reservation while another one waits for it. */
#define LARGE_TURN_MS 5000
#define BUDGET_POLL_MS 20
#define EVICTION_POLL_MS 1000
#define EVICT_WAIT_MS 100
/* How long a complete request stays protected once its answer has begun. The handler is done then, and
 * a client that does not read must not hold a place for free. */
#define ANSWER_GRACE_MS 1000
/* Fixed sizes keep the kernel from growing buffers to megabytes per connection. */
#define SOCKET_BUFFER_BYTES (64 * 1024)
/* Key updates and the like. Real clients send next to none in the life of a connection. */
#define MAX_POST_HANDSHAKE_MESSAGES 32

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

/* Clang diagnoses a guarded field that is read or written without its mutex. In C, only version 19 and
   later can name a mutex of the same struct. Apple's 17 is based on it; Ubuntu 24.04 has 18. */
#if defined(__apple_build_version__) && __clang_major__ >= 17
#define THREAD_SAFETY 1
#elif defined(__clang__) && !defined(__apple_build_version__) && __clang_major__ >= 19
#define THREAD_SAFETY 1
#endif
#ifdef THREAD_SAFETY
#define CAPABILITY(x) __attribute__((capability(x)))
#define GUARDED_BY(x) __attribute__((guarded_by(x)))
#define REQUIRES(...) __attribute__((requires_capability(__VA_ARGS__)))
#define ACQUIRE(...) __attribute__((acquire_capability(__VA_ARGS__)))
#define RELEASE(...) __attribute__((release_capability(__VA_ARGS__)))
#define NO_ANALYSIS __attribute__((no_thread_safety_analysis))
#else
#define CAPABILITY(x)
#define GUARDED_BY(x)
#define REQUIRES(...)
#define ACQUIRE(...)
#define RELEASE(...)
#define NO_ANALYSIS
#endif

/* What a failure is about, so the caller can name the right file or address. Kept in step with
 * the SUBJECT_* constants in server.blood. */
enum subject { SUBJECT_SYSTEM = 0, SUBJECT_CERT = 1, SUBJECT_KEY = 2, SUBJECT_PAIR = 3, SUBJECT_BIND = 4,
               SUBJECT_CLIENT_CA = 5 };

struct server;
typedef struct conn conn_t;

/* Clang treats this as the mutex capability. The native mutex stays inside. */
typedef struct CAPABILITY("mutex") {
    pthread_mutex_t native;
} mutex_t;

/* Follows a request far enough to tell when it has arrived completely. */
typedef struct {
    enum { REQUEST_LINE, NAME, VALUE, BODY, COMPLETE, UNKNOWN } state;
    char name[20];       /* start of the current header name, in lower case */
    size_t name_len;     /* counts past the end of name; for the request line, only whether it has any */
    bool after_cr;       /* the last byte was a CR */
    bool has_length;
    int digits;          /* of the length; -1 once other characters followed them */
    uint64_t length;     /* Content-Length, then the body bytes still missing */
} framing_t;

/* Defined after server_t, so the guarded fields can name server->mu. */
struct conn;

/* How many connections of one address could be evicted. Rebuilt for each decision. */
typedef struct {
    uint32_t ip;
    uint32_t count; /* 0 marks an unused entry */
} source_t;

/* What happened to connections since the start. Kept in step with COUNT_* in server.blood. */
enum count {
    COUNT_EVICTED_IDLE,   /* closed to make room for a new connection */
    COUNT_REFUSED,        /* closed at once because nothing could make room */
    COUNT_EVICTED_BUDGET, /* closed because the request budget was exhausted */
    COUNT_TIMED_OUT,      /* requests not completed or not read in time */
    COUNT_HANDSHAKE,      /* failed handshakes */
    COUNT_ABUSE,          /* too many post-handshake messages */
    COUNT_EVICTED_SOURCE, /* unfinished requests closed because their address held the most */
    COUNTS
};

typedef struct server {
    mutex_t mu;
    pthread_cond_t finished; /* a connection thread is done; CLOCK_MONOTONIC */
    SSL_CTX *ctx GUARDED_BY(&mu); /* the handle owns one reference */
    conn_t *slots;           /* fixed array; a slot is running, in free_list, or in done_list */
    uint32_t slot_count;
    source_t *sources;       /* hash table for make_room; used by the acceptor only */
    uint32_t source_mask;    /* its size less one; the size is a power of 2, at least twice slot_count */
    conn_t *free_list GUARDED_BY(&mu);
    conn_t *done_list GUARDED_BY(&mu); /* finished threads that still have to be joined */
    uint32_t active GUARDED_BY(&mu);   /* running connection threads */
    size_t budget;           /* bytes all connections together may be charged */
    size_t large_bytes;      /* reservation of one large request */
    uint32_t large_max;      /* how many may hold one at a time */
    uint32_t large_active GUARDED_BY(&mu);
    size_t charged GUARDED_BY(&mu);          /* sum over the slots */
    uint64_t counts[COUNTS] GUARDED_BY(&mu);
    char last_failure[96] GUARDED_BY(&mu);   /* latest failed handshake */
    atomic_int_least64_t acceptor_seen; /* now_ms() when the acceptor last did its work */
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
    pthread_t acceptor;
    bool accepting;
    /* Set once before the acceptor starts, and read by connection threads without mu. */
    bool require_client;
    char *client_names; /* newline-separated; NULL or empty accepts any certificate from the CA */
} server_t;

struct conn {
    struct server *server;
    SSL_CTX *ctx; /* one reference, owned by the slot until the thread takes it over */
    int fd;
    uint32_t peer_ip; /* host byte order */
    pthread_t thread;
    struct conn *next GUARDED_BY(&server->mu); /* link in free_list or done_list */
    /* The acceptor and other connections read them to evict. */
    bool open GUARDED_BY(&server->mu);          /* fd is a live socket of a running thread */
    int64_t accepted_at GUARDED_BY(&server->mu);
    int64_t busy_since GUARDED_BY(&server->mu); /* when the request began, 0 before */
    bool answered GUARDED_BY(&server->mu);      /* the answer is out; it only waits for the client to close */
    bool complete GUARDED_BY(&server->mu);      /* the whole request has arrived, so the server owes the answer */
    size_t charged GUARDED_BY(&server->mu);     /* bytes of the budget this connection holds */
    int64_t large_since GUARDED_BY(&server->mu); /* when it reserved room for a large request, or 0 */
    atomic_bool evicted;
    /* Only used by the connection's own thread. */
    bool established;
    uint32_t post_handshake_messages;
    framing_t framing;
};

typedef struct {
    uint8_t *text;
    size_t len;
    uint32_t *subject;
} report_t;

static void mu_lock(mutex_t *mu) ACQUIRE(mu) NO_ANALYSIS { pthread_mutex_lock(&mu->native); }
static void mu_unlock(mutex_t *mu) RELEASE(mu) NO_ANALYSIS { pthread_mutex_unlock(&mu->native); }
static int mu_cond_wait(pthread_cond_t *cond, mutex_t *mu) REQUIRES(mu) NO_ANALYSIS {
    return pthread_cond_wait(cond, &mu->native);
}
static int mu_cond_timedwait(pthread_cond_t *cond, mutex_t *mu, const struct timespec *deadline) REQUIRES(mu) NO_ANALYSIS {
    return pthread_cond_timedwait(cond, &mu->native, deadline);
}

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
    /* With auto-retry SSL_read consumes records without application data in a loop of its own, so a
     * stream of key updates would keep it from ever returning to our deadlines and shutdown. It
     * returns after each one as long as nothing is buffered, hence no read-ahead. */
    SSL_CTX_clear_mode(ctx, SSL_MODE_AUTO_RETRY);
    SSL_CTX_set_read_ahead(ctx, 0);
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

static bool valid_now(X509 *cert) {
    return X509_cmp_current_time(X509_get0_notBefore(cert)) < 0 && X509_cmp_current_time(X509_get0_notAfter(cert)) > 0;
}

/* Loads every PEM certificate in `ca` as a trust anchor for client certificates. Refuses a file that
 * could verify no client, because the server would then lock out every caller. */
static bool add_client_cas(SSL_CTX *ctx, const uint8_t *ca, size_t ca_len, const report_t *r) {
    if (ca_len == 0 || ca_len > MAX_PEM) {
        report(r, SUBJECT_CLIENT_CA, "client CA file is empty or larger than 1 MiB", NULL);
        return false;
    }
    BIO *bio = BIO_new_mem_buf(ca, (int)ca_len);
    if (bio == NULL) {
        report_ssl(r, SUBJECT_SYSTEM, "OpenSSL could not be configured");
        return false;
    }
    X509_STORE *store = SSL_CTX_get_cert_store(ctx);
    int loaded = 0;
    bool ok = false, usable = false;
    for (;;) {
        ERR_clear_error();
        X509 *one = PEM_read_bio_X509(bio, NULL, refuse_passphrase, NULL);
        if (one == NULL) {
            unsigned long code = ERR_peek_last_error();
            if (loaded > 0 && ERR_GET_LIB(code) == ERR_LIB_PEM && ERR_GET_REASON(code) == PEM_R_NO_START_LINE) {
                ERR_clear_error();
                ok = true;
            } else {
                report_ssl(r, SUBJECT_CLIENT_CA, "client CA is not valid PEM");
            }
            break;
        }
        /* Needed for the partial chains below: without it, any certificate in the file would vouch for itself. */
        if (X509_check_ca(one) == 0) {
            X509_free(one);
            report(r, SUBJECT_CLIENT_CA, "client CA file holds a certificate that is not a CA", NULL);
            break;
        }
        usable = usable || valid_now(one);
        int added = X509_STORE_add_cert(store, one);
        X509_free(one);
        if (added != 1) {
            report_ssl(r, SUBJECT_CLIENT_CA, "client CA was rejected");
            break;
        }
        loaded++;
    }
    BIO_free(bio);
    if (!ok) return false;
    if (!usable) {
        report(r, SUBJECT_CLIENT_CA, "client CA has expired or is not valid yet", NULL);
        return false;
    }
    X509_VERIFY_PARAM *param = SSL_CTX_get0_param(ctx);
    /* An intermediate CA in the file is trusted without its root, as in Go and so in Kubernetes. */
    if (X509_VERIFY_PARAM_set_purpose(param, X509_PURPOSE_SSL_CLIENT) != 1 ||
        X509_VERIFY_PARAM_set_flags(param, X509_V_FLAG_PARTIAL_CHAIN) != 1) {
        report_ssl(r, SUBJECT_CLIENT_CA, "client certificates could not be required");
        return false;
    }
    SSL_CTX_set_verify(ctx, SSL_VERIFY_PEER | SSL_VERIFY_FAIL_IF_NO_PEER_CERT, NULL);
    SSL_CTX_set_verify_depth(ctx, 4);
    return true;
}

/* True when the certificate carries `want` as its common name or as a DNS subject alternative name. */
static bool cert_named(X509 *cert, const char *want) {
    /* `want` has at most 255 bytes, so a longer name that was cut to 256 never has the same length.
     * The length also rules out a name that only looks equal because a NUL byte ends it early. */
    char cn[257];
    int n = X509_NAME_get_text_by_NID(X509_get_subject_name(cert), NID_commonName, cn, (int)sizeof cn);
    if (n > 0 && (size_t)n == strlen(want) && strncasecmp(cn, want, (size_t)n) == 0) return true;
    GENERAL_NAMES *sans = X509_get_ext_d2i(cert, NID_subject_alt_name, NULL, NULL);
    if (sans == NULL) return false;
    bool found = false;
    for (int i = 0; i < sk_GENERAL_NAME_num(sans) && !found; i++) {
        const GENERAL_NAME *san = sk_GENERAL_NAME_value(sans, i);
        if (san->type != GEN_DNS) continue;
        const unsigned char *dns = ASN1_STRING_get0_data(san->d.dNSName);
        int len = ASN1_STRING_length(san->d.dNSName);
        if (dns != NULL && len == (int)strlen(want) && strncasecmp((const char *)dns, want, (size_t)len) == 0)
            found = true;
    }
    GENERAL_NAMES_free(sans);
    return found;
}

/* After the handshake: the certificate must allow client use, and match a listed name when there is one. */
static bool client_allowed(server_t *s, SSL *ssl) {
    if (!s->require_client) return true;
    X509 *peer = SSL_get1_peer_certificate(ssl);
    if (peer == NULL) return false;
    bool ok = (X509_get_extended_key_usage(peer) & XKU_SSL_CLIENT) != 0;
    if (ok && s->client_names != NULL && s->client_names[0] != '\0') {
        ok = false;
        const char *at = s->client_names;
        while (*at != '\0' && !ok) {
            const char *end = strchr(at, '\n');
            size_t len = end != NULL ? (size_t)(end - at) : strlen(at);
            if (len > 0 && len < 256) {
                char want[256];
                memcpy(want, at, len);
                want[len] = '\0';
                if (cert_named(peer, want)) ok = true;
            }
            at = end != NULL ? end + 1 : at + len;
        }
    }
    X509_free(peer);
    return ok;
}

/* Parses and checks a pair and wipes `key`. Returns a new reference, or NULL after a report.
 * A non-empty `ca` makes the context require a client certificate from that CA. */
static SSL_CTX *load_pair(const uint8_t *cert, size_t cert_len, uint8_t *key, size_t key_len,
                          const uint8_t *ca, size_t ca_len, const report_t *r) {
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
    if (ca_len > 0 && !add_client_cas(ctx, ca, ca_len, r)) goto done;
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

static bool is_readable(int fd) {
    struct pollfd p = {.fd = fd, .events = POLLIN};
    return poll(&p, 1, 0) > 0;
}

/* ---- Accounting and eviction ---------------------------------------------------------------- */

static void add_count(server_t *s, enum count which) {
    mu_lock(&s->mu);
    s->counts[which]++;
    mu_unlock(&s->mu);
}

/* Ends `victim` from another thread; needs mu. Its thread sees the closed socket or the flag and
 * cleans up itself, so nothing is freed or closed here. */
static void evict_locked(conn_t *victim) REQUIRES(victim->server->mu) {
    atomic_store(&victim->evicted, true);
    if (victim->open) shutdown(victim->fd, SHUT_RDWR);
}

static bool ending(conn_t *c) { return atomic_load(&c->server->killed) || atomic_load(&c->evicted); }

/* From now on the connection carries a request. */
static void set_busy(conn_t *c) {
    server_t *s = c->server;
    mu_lock(&s->mu);
    c->busy_since = now_ms();
    mu_unlock(&s->mu);
}

enum charge_result { CHARGED, NO_ROOM, NO_LARGE_TURN };

/* The answer is out, so nothing is lost when the connection has to make room. */
static void set_finished(conn_t *c) {
    server_t *s = c->server;
    mu_lock(&s->mu);
    c->answered = true;
    c->complete = false;
    mu_unlock(&s->mu);
}

/* While `complete` is set, nothing may evict this connection for another. */
static void set_complete(conn_t *c, bool complete) {
    server_t *s = c->server;
    mu_lock(&s->mu);
    c->complete = complete;
    mu_unlock(&s->mu);
}

/* Whether `c` may be closed to make room for others; needs mu. */
static bool evictable(conn_t *c) REQUIRES(c->server->mu) {
    return c->open && !atomic_load(&c->evicted) && !c->complete;
}

/* Charges `c` for `forwarded` request bytes, or says what it has to wait for. */
static enum charge_result try_charge(conn_t *c, size_t forwarded) {
    server_t *s = c->server;
    size_t want = forwarded > FREE_BYTES ? forwarded - FREE_BYTES : 0;
    enum charge_result result = CHARGED;
    mu_lock(&s->mu);
    if (want <= c->charged) {
        mu_unlock(&s->mu);
        return CHARGED;
    }
    bool becomes_large = want > MEDIUM_BYTES && c->large_since == 0;
    if (becomes_large && want < s->large_bytes) want = s->large_bytes;
    if (becomes_large && s->large_active >= s->large_max) {
        result = NO_LARGE_TURN;
    } else if (want - c->charged > s->budget - s->charged) {
        result = NO_ROOM;
    } else {
        s->charged += want - c->charged;
        c->charged = want;
        if (becomes_large) {
            s->large_active++;
            c->large_since = now_ms();
        }
    }
    mu_unlock(&s->mu);
    return result;
}

static void release_charge(conn_t *c) {
    server_t *s = c->server;
    mu_lock(&s->mu);
    s->charged -= c->charged;
    c->charged = 0;
    if (c->large_since != 0) s->large_active--;
    c->large_since = 0;
    mu_unlock(&s->mu);
}

/*
 * Closes the oldest request that holds what `reason` says is missing, possibly the caller's own.
 * Honest requests finish quickly, so the oldest one is the most likely to be stalling on purpose.
 * Does nothing while an evicted one has not given its share back, or a large one is in its turn.
 * Complete requests are left alone: they give their share back as soon as they are answered.
 */
static void evict_oldest_holder(server_t *s, enum charge_result reason) {
    int64_t now = now_ms();
    mu_lock(&s->mu);
    conn_t *victim = NULL;
    bool one_is_leaving = false;
    for (uint32_t i = 0; i < s->slot_count; i++) {
        conn_t *c = &s->slots[i];
        if (c->charged == 0) continue;
        if (reason == NO_LARGE_TURN && (c->large_since == 0 || now - c->large_since < LARGE_TURN_MS)) continue;
        if (atomic_load(&c->evicted)) one_is_leaving = true;
        else if (evictable(c) && (victim == NULL || c->busy_since < victim->busy_since)) victim = c;
    }
    if (victim != NULL && !one_is_leaving) {
        s->counts[COUNT_EVICTED_BUDGET]++;
        evict_locked(victim);
    }
    mu_unlock(&s->mu);
}

/* ---- Request framing ------------------------------------------------------------------------ */

static void end_of_name(framing_t *f) {
    static const char length[] = "content-length", transfer[] = "transfer-encoding";
    if (f->name_len == sizeof transfer - 1 && memcmp(f->name, transfer, sizeof transfer - 1) == 0) {
        f->state = UNKNOWN;
        return;
    }
    bool is_length = f->name_len == sizeof length - 1 && memcmp(f->name, length, sizeof length - 1) == 0;
    if (is_length && f->has_length) {
        f->state = UNKNOWN;
        return;
    }
    if (is_length) f->has_length = true;
    f->digits = is_length ? 0 : -2; /* -2: not the value we are looking for */
    f->state = VALUE;
}

/* One byte of the Content-Length value: digits with optional blanks around them, nothing else. */
static void length_byte(framing_t *f, uint8_t b) {
    if (b >= '0' && b <= '9' && f->digits >= 0 && f->digits < 18) {
        f->length = f->length * 10 + (uint64_t)(b - '0'); /* 18 digits fit easily */
        f->digits++;
    } else if ((b == ' ' || b == '\t') && f->digits != 0) {
        f->digits = -1;
    } else if (b != ' ' && b != '\t') {
        f->state = UNKNOWN;
    }
}

/*
 * Feeds request bytes to `f` and returns whether the request is complete. Strict on purpose: with
 * chunked encoding, a repeated or odd Content-Length, or line ends other than CRLF it stays UNKNOWN,
 * so a request the HTTP server may still be waiting for is never taken for a complete one. The API
 * server always sends one plain Content-Length.
 */
static bool follow_request(framing_t *f, const uint8_t *data, size_t len) {
    size_t i = 0;
    while (i < len && f->state != BODY && f->state != COMPLETE && f->state != UNKNOWN) {
        uint8_t b = data[i++];
        if (f->after_cr) {
            f->after_cr = false;
            if (b != '\n') {
                f->state = UNKNOWN;
            } else if (f->state == NAME) { /* an empty line, see below */
                f->state = f->length > 0 ? BODY : COMPLETE;
            } else if ((f->state == REQUEST_LINE && f->name_len == 0) || (f->state == VALUE && f->digits == 0)) {
                f->state = UNKNOWN; /* servers skip empty lines before a request; a length needs digits */
            } else {
                f->state = NAME;
                f->name_len = 0;
            }
        } else if (b == '\r') {
            if (f->state == NAME && f->name_len > 0) f->state = UNKNOWN; /* a line without a colon */
            f->after_cr = true;
        } else if (b == '\n') {
            f->state = UNKNOWN;
        } else if (f->state == NAME) {
            if (b == ':') {
                end_of_name(f);
            } else if (b == ' ' || b == '\t') {
                f->state = UNKNOWN; /* a folded line, or a blank before the colon */
            } else {
                if (f->name_len < sizeof f->name) f->name[f->name_len] = (char)(b >= 'A' && b <= 'Z' ? b + 32 : b);
                f->name_len++;
            }
        } else if (f->state == REQUEST_LINE) {
            f->name_len = 1;
        } else if (f->state == VALUE && f->digits != -2) {
            length_byte(f, b);
        }
    }
    if (f->state == BODY) {
        uint64_t rest = len - i;
        f->length -= rest < f->length ? rest : f->length;
        if (f->length == 0) f->state = COMPLETE;
    }
    return f->state == COMPLETE;
}

/* ---- One connection ------------------------------------------------------------------------- */

static void count_message(int write_p, int version, int type, const void *buf, size_t len, SSL *ssl, void *arg) {
    (void)version; (void)buf; (void)len; (void)ssl;
    conn_t *c = arg;
    if (!write_p && type == SSL3_RT_HANDSHAKE && c->established) c->post_handshake_messages++;
}

/* Remembers why a handshake failed. The text is one of OpenSSL's constants plus an address, never
 * anything the peer sent. Peers that connect and leave without a byte are TCP health checks. */
static void note_handshake_failure(conn_t *c, SSL *ssl, const char *reason) {
    server_t *s = c->server;
    if (ending(c) || BIO_number_read(SSL_get_rbio(ssl)) == 0) return;
    unsigned long code = ERR_peek_error();
    const char *text = code != 0 ? ERR_reason_error_string(code) : NULL;
    mu_lock(&s->mu);
    s->counts[COUNT_HANDSHAKE]++;
    snprintf(s->last_failure, sizeof s->last_failure, "%s from %u.%u.%u.%u", text != NULL ? text : reason,
             c->peer_ip >> 24, (c->peer_ip >> 16) & 255u, (c->peer_ip >> 8) & 255u, c->peer_ip & 255u);
    mu_unlock(&s->mu);
}

/* poll events an unfinished SSL call is waiting for, or 0 when it failed for good. */
static short wanted_events(int ssl_error) {
    if (ssl_error == SSL_ERROR_WANT_READ) return POLLIN;
    if (ssl_error == SSL_ERROR_WANT_WRITE) return POLLOUT;
    return 0;
}

static bool handshake(conn_t *c, SSL *ssl, int fd) {
    server_t *s = c->server;
    int64_t deadline = now_ms() + s->handshake_ms;
    for (;;) {
        ERR_clear_error();
        int n = SSL_accept(ssl);
        if (n == 1) {
            c->established = true;
            return true;
        }
        short events = wanted_events(SSL_get_error(ssl, n));
        if (events == 0) {
            note_handshake_failure(c, ssl, "connection closed");
            return false;
        }
        enum wait_result waited = wait_one(s, fd, events, true, deadline);
        if (waited == WAIT_TIMEOUT) note_handshake_failure(c, ssl, "timeout");
        if (waited != WAIT_READY) return false;
    }
}

static bool too_many_messages(conn_t *c) {
    if (c->post_handshake_messages <= MAX_POST_HANDSHAKE_MESSAGES) return false;
    add_count(c->server, COUNT_ABUSE);
    return true;
}

/* Reads the first decrypted bytes. Returns 0 when the peer sent none in time or went away. */
static size_t first_bytes(conn_t *c, SSL *ssl, int fd, uint8_t *in) {
    server_t *s = c->server;
    int64_t deadline = now_ms() + s->first_byte_ms;
    for (;;) {
        ERR_clear_error();
        int n = SSL_read(ssl, in, CHUNK);
        if (n > 0) return (size_t)n;
        int error = SSL_get_error(ssl, n);
        short events = wanted_events(error);
        if (too_many_messages(c)) return 0;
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
    int buffer = SOCKET_BUFFER_BYTES;
    (void)setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &buffer, sizeof buffer);
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buffer, sizeof buffer);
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
 *
 * `forwarded` counts all bytes sent to the HTTP server, which may be holding every one of them until
 * it ends the connection. It does so after its answer. The first bytes from it are no sign of that:
 * they can be a "100 Continue" that asks for the rest of the request.
 */
static bool relay(conn_t *c, SSL *ssl, int fd, int up, uint8_t *in, size_t in_len, uint8_t *out) {
    server_t *s = c->server;
    size_t in_off = 0, out_off = 0, out_len = 0;
    size_t forwarded = in_len;
    bool client_done = false;  /* nothing more is read from the client */
    bool up_shut = false;      /* our write side towards the HTTP server is closed */
    bool up_done = false;      /* nothing more is read from the HTTP server */
    bool complete = true;      /* false when the HTTP server's side was reset */
    bool answering = false;    /* the HTTP server has sent something */
    bool complete_request = c->framing.state == COMPLETE;
    int64_t answered_since = 0; /* first answer to a complete request, or 0 */
    int64_t request_deadline = now_ms() + REQUEST_MS; /* for the request, then for the answer */
    int64_t write_deadline = 0;
    int64_t starved_since = 0; /* waiting for budget since, or 0 */

    for (;;) {
        bool progress = false, starved = false;
        short client_events = 0;
        if (ending(c)) return false;

        if (!client_done && in_off == in_len) {
            /* Room first, so bytes are never taken from the socket without being accounted for. */
            enum charge_result charge = try_charge(c, forwarded + CHUNK);
            bool room = charge == CHARGED;
            /* A complete request that waits for its answer has nothing to read and needs no room. */
            starved = !room && (SSL_has_pending(ssl) || is_readable(fd));
            if (!room && !starved) {
                starved_since = 0;
                client_events = POLLIN;
            } else if (starved) {
                if (starved_since == 0) starved_since = now_ms();
                if (now_ms() - starved_since >= BUDGET_WAIT_MS) {
                    evict_oldest_holder(s, charge);
                    starved_since = now_ms();
                    continue;
                }
            } else {
                starved_since = 0;
                ERR_clear_error();
                int n = SSL_read(ssl, in, CHUNK);
                if (n > 0) {
                    in_off = 0;
                    in_len = (size_t)n;
                    if (!complete_request && follow_request(&c->framing, in, in_len)) {
                        complete_request = true;
                        set_complete(c, true);
                        /* Evicted just before: then the server must not get to handle it. */
                        if (ending(c)) return false;
                    }
                    forwarded += (size_t)n;
                    progress = true;
                } else {
                    int error = SSL_get_error(ssl, n);
                    if (too_many_messages(c)) return false;
                    if (error == SSL_ERROR_ZERO_RETURN) {
                        client_done = true;
                    } else {
                        /* A connection cut without close_notify also ends here, and is aborted. */
                        client_events = wanted_events(error);
                        if (client_events == 0) return false;
                    }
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
                if (complete_request && answered_since == 0) answered_since = now_ms();
                if (!answering) {
                    answering = true;
                    request_deadline = now_ms() + REQUEST_MS;
                }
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
        if (answered_since > 0 && now_ms() - answered_since >= ANSWER_GRACE_MS) {
            set_complete(c, false);
            answered_since = -1; /* once */
        }
        /* Checked on progress too: a peer that trickles always makes some. */
        if (now_ms() >= request_deadline) {
            add_count(s, COUNT_TIMED_OUT);
            return false;
        }
        if (progress) continue;

        short up_events = 0;
        if (!up_done && out_off == out_len) up_events |= POLLIN;
        if (in_off < in_len) up_events |= POLLOUT;
        struct pollfd io[2] = {{.fd = fd, .events = client_events}, {.fd = up, .events = up_events}};
        int64_t deadline = request_deadline;
        if (out_off < out_len && write_deadline < deadline) deadline = write_deadline;
        /* Budget is given back without an event. An eviction has none either when only the HTTP
         * server is being waited for. */
        int64_t again = now_ms() + (starved ? BUDGET_POLL_MS : EVICTION_POLL_MS);
        bool look_again = again < deadline;
        enum wait_result waited = wait_io(s, io, 2, false, look_again ? again : deadline);
        if (waited == WAIT_SHUTDOWN) return false;
        if (waited == WAIT_TIMEOUT && !look_again) {
            add_count(s, COUNT_TIMED_OUT);
            return false;
        }
    }
}

/*
 * Ends the HTTP server's side. While this connection holds budget, it waits until the server has
 * closed too: only then are the request bytes freed, and lending them out earlier would let the
 * process grow past the budget whenever a handler keeps the server busy.
 */
static void close_upstream(conn_t *c, int up, uint8_t *scratch) {
    mu_lock(&c->server->mu);
    bool charged = c->charged > 0;
    mu_unlock(&c->server->mu);
    if (charged) {
        int64_t deadline = now_ms() + REQUEST_MS;
        shutdown(up, SHUT_WR);
        for (;;) {
            ssize_t n = recv(up, scratch, CHUNK, 0);
            if (n == 0 || (n < 0 && !transient(errno))) break;
            if (now_ms() >= deadline) break;
            if (n < 0 && wait_one(c->server, up, POLLIN, false, deadline) != WAIT_READY) break;
        }
    }
    close(up);
    release_charge(c);
}

/*
 * Closes the write side and discards input for a moment. Closing at once while the client is still
 * sending makes the kernel reset the connection, and the client would lose the answer (a 413).
 */
static void linger(conn_t *c, int fd, uint8_t *scratch) {
    server_t *s = c->server;
    int64_t deadline = now_ms() + LINGER_MS;
    if (shutdown(fd, SHUT_WR) != 0) return;
    while (now_ms() < deadline && !ending(c)) {
        ssize_t n = recv(fd, scratch, CHUNK, 0);
        if (n > 0) continue;
        if (n == 0 || !transient(errno)) return;
        if (wait_one(s, fd, POLLIN, true, deadline) != WAIT_READY) return;
    }
}

static void serve_connection(conn_t *c, SSL *ssl, int fd) {
    SSL_set_msg_callback(ssl, count_message);
    SSL_set_msg_callback_arg(ssl, c);
    if (SSL_set_fd(ssl, fd) != 1 || !handshake(c, ssl, fd)) return;
    if (!client_allowed(c->server, ssl)) {
        note_handshake_failure(c, ssl, "client certificate refused");
        return;
    }
    uint8_t *buffers = malloc(2 * CHUNK);
    if (buffers == NULL) return;
    uint8_t *in = buffers, *out = buffers + CHUNK;
    /* The HTTP server only learns about a connection once a request arrives, so port scans and
     * idle clients never take one of its slots. */
    size_t in_len = first_bytes(c, ssl, fd, in);
    if (in_len > 0) {
        set_busy(c);
        if (follow_request(&c->framing, in, in_len)) set_complete(c, true);
    }
    int up = in_len > 0 ? connect_upstream(c->server) : -1;
    if (up >= 0) {
        bool complete = relay(c, ssl, fd, up, in, in_len, out);
        if (complete) {
            ERR_clear_error();
            SSL_shutdown(ssl);
        }
        close_upstream(c, up, in);
        if (complete) {
            set_finished(c);
            linger(c, fd, in);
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
        serve_connection(c, ssl, fd);
        SSL_free(ssl); /* does not close fd: SSL_set_fd uses BIO_NOCLOSE */
    }
    /* Another thread may be about to shut fd down. Once open is false it leaves it alone. */
    mu_lock(&s->mu);
    c->open = false;
    mu_unlock(&s->mu);
    close(fd);
    OPENSSL_thread_stop();
    mu_lock(&s->mu);
    c->next = s->done_list;
    s->done_list = c;
    s->active--;
    pthread_cond_broadcast(&s->finished);
    mu_unlock(&s->mu);
    return NULL;
}

/* ---- Acceptor ------------------------------------------------------------------------------- */

/* Joins finished threads and frees their slots. They no longer hold or need the lock. */
static void reap(server_t *s) {
    mu_lock(&s->mu);
    conn_t *done = s->done_list;
    s->done_list = NULL;
    mu_unlock(&s->mu);
    while (done != NULL) {
        mu_lock(&s->mu);
        conn_t *next = done->next;
        mu_unlock(&s->mu);
        pthread_join(done->thread, NULL);
        mu_lock(&s->mu);
        done->next = s->free_list;
        s->free_list = done;
        mu_unlock(&s->mu);
        done = next;
    }
}

static void deadline_after(int64_t ms, struct timespec *out) {
    int64_t until = now_ms() + ms;
    *out = (struct timespec){.tv_sec = until / 1000, .tv_nsec = (until % 1000) * 1000000};
}

/* The table entry for `ip`. There is always one free, because the table is at least half empty. */
static source_t *find_source(server_t *s, uint32_t ip) {
    uint32_t at = (ip * 2654435761u) >> 7;
    for (;; at++) {
        source_t *entry = &s->sources[at & s->source_mask];
        if (entry->count == 0 || entry->ip == ip) return entry;
    }
}

/* Counts the evictable connections of each address and returns the largest number; needs mu. */
static uint32_t count_sources(server_t *s) REQUIRES(s->mu) {
    uint32_t most = 0;
    memset(s->sources, 0, ((size_t)s->source_mask + 1) * sizeof *s->sources);
    for (uint32_t i = 0; i < s->slot_count; i++) {
        conn_t *c = &s->slots[i];
        if (!evictable(c)) continue;
        source_t *entry = find_source(s, c->peer_ip);
        entry->ip = c->peer_ip;
        if (++entry->count > most) most = entry->count;
    }
    return most;
}

/*
 * Picks the connection to close for a new one, or returns NULL when all are complete; needs mu. First
 * one that has had its answer, else the oldest of the address that holds the most. So one address
 * cannot keep others out, and behind a shared address an honest client, which completes its request
 * within milliseconds, outlives the ones that stall. Whether a request has begun makes no difference:
 * an honest newcomer in its handshake must not go before an older one that stalls later on.
 */
static conn_t *choose_victim(server_t *s) REQUIRES(s->mu) {
    conn_t *victim = NULL;
    uint32_t most = count_sources(s);
    for (uint32_t i = 0; i < s->slot_count; i++) {
        conn_t *c = &s->slots[i];
        if (!evictable(c)) continue;
        if (c->answered) return c;
        if (find_source(s, c->peer_ip)->count < most) continue;
        if (victim == NULL || c->accepted_at < victim->accepted_at) victim = c;
    }
    return victim;
}

/* Closes one connection for a new one and waits briefly for its slot. */
static void make_room(server_t *s) {
    struct timespec deadline;
    deadline_after(EVICT_WAIT_MS, &deadline);
    mu_lock(&s->mu);
    conn_t *victim = choose_victim(s);
    if (victim != NULL) {
        s->counts[victim->busy_since == 0 || victim->answered ? COUNT_EVICTED_IDLE : COUNT_EVICTED_SOURCE]++;
        evict_locked(victim);
        while (s->done_list == NULL && mu_cond_timedwait(&s->finished, &s->mu, &deadline) != ETIMEDOUT) {}
    }
    mu_unlock(&s->mu);
    reap(s);
}

/* Takes a free slot for `fd`, or returns NULL. */
static conn_t *take_slot(server_t *s, int fd, uint32_t peer_ip) {
    mu_lock(&s->mu);
    conn_t *c = s->free_list;
    if (c != NULL) {
        s->free_list = c->next;
        s->active++;
        SSL_CTX_up_ref(s->ctx);
        c->ctx = s->ctx;
        c->next = NULL;
        c->server = s;
        c->fd = fd;
        c->peer_ip = peer_ip;
        c->open = true;
        c->accepted_at = now_ms();
        c->answered = false;
        c->busy_since = 0;
        c->complete = false;
        c->framing = (framing_t){.state = REQUEST_LINE};
        c->charged = 0;
        c->large_since = 0;
        c->established = false;
        c->post_handshake_messages = 0;
        atomic_store(&c->evicted, false);
    }
    mu_unlock(&s->mu);
    return c;
}

/* Takes ownership of `fd`. */
static void start_connection(server_t *s, const pthread_attr_t *attr, int fd, uint32_t peer_ip) {
    conn_t *c = take_slot(s, fd, peer_ip);
    if (c == NULL) {
        make_room(s);
        c = take_slot(s, fd, peer_ip);
    }
    if (c == NULL) {
        add_count(s, COUNT_REFUSED);
        close(fd);
        return;
    }
    int one = 1, buffer = SOCKET_BUFFER_BYTES;
    (void)setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &buffer, sizeof buffer);
    if (pthread_create(&c->thread, attr, connection_main, c) == 0) return;
    SSL_CTX_free(c->ctx);
    c->ctx = NULL;
    mu_lock(&s->mu);
    c->open = false;
    c->next = s->free_list;
    s->free_list = c;
    s->active--;
    s->counts[COUNT_REFUSED]++;
    mu_unlock(&s->mu);
    close(fd);
}

static void *accept_main(void *arg) {
    server_t *s = arg;
    pthread_attr_t attr;
    /* On failure threads get the default, larger stack: wasteful but correct. */
    bool have_attr = pthread_attr_init(&attr) == 0;
    if (have_attr) (void)pthread_attr_setstacksize(&attr, STACK_BYTES);
    (void)pthread_setname_np(pthread_self(), "whtls-accept");
    bool failing = false;
    for (;;) {
        struct pollfd p[2] = {{.fd = s->stop_ev, .events = POLLIN}, {.fd = s->listen_fd, .events = POLLIN}};
        int n = poll(p, 2, REAP_MS);
        reap(s);
        /* Not while accepting fails, see below: a listener that cannot accept is as good as gone. */
        if (!failing) atomic_store(&s->acceptor_seen, now_ms());
        if (n > 0 && p[0].revents != 0) break;
        if (n == 0) continue;
        failing = n < 0 && errno != EINTR;
        if (n > 0) {
            struct sockaddr_in peer = {0};
            socklen_t len = sizeof peer;
            int fd = accept4(s->listen_fd, (struct sockaddr *)&peer, &len, SOCK_CLOEXEC | SOCK_NONBLOCK);
            if (fd >= 0) {
                failing = false;
                start_connection(s, have_attr ? &attr : NULL, fd, ntohl(peer.sin_addr.s_addr));
                continue;
            }
            failing = !transient(errno) && errno != ECONNABORTED;
        }
        /* Out of descriptors or memory: the listener stays readable, so back off, do not spin. */
        if (failing) {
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
    int one = 1, buffer = SOCKET_BUFFER_BYTES;
    (void)setsockopt(s->listen_fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    /* Accepted sockets inherit it; set later it would not limit the window already offered. */
    (void)setsockopt(s->listen_fd, SOL_SOCKET, SO_RCVBUF, &buffer, sizeof buffer);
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
    if (pthread_mutex_init(&s->mu.native, NULL) != 0) return false;
    if (pthread_condattr_init(&attr) != 0) {
        pthread_mutex_destroy(&s->mu.native);
        return false;
    }
    bool ok = pthread_condattr_setclock(&attr, CLOCK_MONOTONIC) == 0 && pthread_cond_init(&s->finished, &attr) == 0;
    pthread_condattr_destroy(&attr);
    if (!ok) pthread_mutex_destroy(&s->mu.native);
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
    mu_lock(&s->mu);
    SSL_CTX *ctx = s->ctx;
    s->ctx = NULL;
    mu_unlock(&s->mu);
    SSL_CTX_free(ctx);
    free(s->slots);
    free(s->sources);
    pthread_cond_destroy(&s->finished);
    pthread_mutex_destroy(&s->mu.native);
    free(s->client_names);
    free(s);
}

static server_t *from_handle(uint64_t handle) { return (server_t *)(uintptr_t)handle; }

/*
 * Starts serving. Returns a handle, or 0 with `subject` and a NUL-terminated `text`. On success
 * `text` is empty or holds a warning the caller should log.
 */
uint64_t marrow_whtls_start(uint32_t ip, uint32_t port, uint32_t upstream_port,
                            const uint8_t *cert, size_t cert_len, uint8_t *key, size_t key_len,
                            const uint8_t *client_ca, size_t client_ca_len,
                            const uint8_t *client_names, size_t client_names_len,
                            uint32_t max_connections, uint64_t budget_bytes, uint64_t large_bytes,
                            int64_t handshake_ms, int64_t first_byte_ms,
                            uint32_t *subject, uint8_t *text, size_t text_len) {
    report_t r = {.text = text, .len = text_len, .subject = subject};
    *subject = SUBJECT_SYSTEM;
    if (text_len > 0) text[0] = '\0';

    SSL_CTX *ctx = load_pair(cert, cert_len, key, key_len, client_ca, client_ca_len, &r); /* first, so the key is always wiped */
    if (ctx == NULL) return 0;
    if (client_ca_len == 0 && client_names_len > 0) {
        report(&r, SUBJECT_CLIENT_CA, "client names need a client CA", NULL);
        SSL_CTX_free(ctx);
        return 0;
    }
    if (client_names_len > 4096) {
        report(&r, SUBJECT_CLIENT_CA, "client names are longer than 4096 bytes", NULL);
        SSL_CTX_free(ctx);
        return 0;
    }
    if (port > UINT16_MAX || upstream_port == 0 || upstream_port > UINT16_MAX || max_connections == 0 ||
        max_connections > MAX_CONNECTIONS || large_bytes < 2 * CHUNK || budget_bytes < large_bytes || handshake_ms <= 0 || first_byte_ms <= 0) {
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
    mu_lock(&s->mu);
    s->ctx = ctx;
    mu_unlock(&s->mu);
    s->listen_fd = -1;
    s->stop_ev = -1;
    s->quiesce_ev = -1;
    s->kill_ev = -1;
    s->require_client = client_ca_len > 0;
    if (client_names_len > 0) {
        s->client_names = malloc(client_names_len + 1);
        if (s->client_names == NULL) {
            report(&r, SUBJECT_SYSTEM, "out of memory", NULL);
            destroy(s);
            return 0;
        }
        memcpy(s->client_names, client_names, client_names_len);
        s->client_names[client_names_len] = '\0';
    }
    atomic_init(&s->killed, false);
    atomic_init(&s->acceptor_seen, now_ms());
    s->upstream_port = (uint16_t)upstream_port;
    s->handshake_ms = handshake_ms;
    s->first_byte_ms = first_byte_ms;
    s->budget = budget_bytes;
    s->large_bytes = large_bytes;
    /* A quarter stays for requests of medium size. */
    uint64_t large_max = budget_bytes / 4 * 3 / large_bytes;
    s->large_max = large_max == 0 ? 1 : large_max > MAX_CONNECTIONS ? MAX_CONNECTIONS : (uint32_t)large_max;
    s->listen_fd = -1;
    s->stop_ev = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    s->quiesce_ev = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    s->kill_ev = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    s->slots = calloc(slots, sizeof *s->slots);
    uint32_t sources = 2;
    while (sources < 2 * slots) sources *= 2;
    s->sources = calloc(sources, sizeof *s->sources);
    s->source_mask = sources - 1;
    if (s->stop_ev < 0 || s->quiesce_ev < 0 || s->kill_ev < 0 || s->slots == NULL || s->sources == NULL) {
        report(&r, SUBJECT_SYSTEM, "out of descriptors or memory", NULL);
        destroy(s);
        return 0;
    }
    s->slot_count = slots;
    mu_lock(&s->mu);
    for (uint32_t i = 0; i < slots; i++) {
        s->slots[i].server = s;
        s->slots[i].next = s->free_list;
        s->free_list = &s->slots[i];
    }
    mu_unlock(&s->mu);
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
                             const uint8_t *client_ca, size_t client_ca_len,
                             uint32_t *subject, uint8_t *text, size_t text_len) {
    report_t r = {.text = text, .len = text_len, .subject = subject};
    *subject = SUBJECT_SYSTEM;
    if (text_len > 0) text[0] = '\0';
    if (handle == 0) {
        if (key_len > 0) OPENSSL_cleanse(key, key_len);
        return 0;
    }
    server_t *s = from_handle(handle);
    if (s->require_client && client_ca_len == 0) {
        report(&r, SUBJECT_CLIENT_CA, "client CA is missing", NULL);
        if (key_len > 0) OPENSSL_cleanse(key, key_len);
        return 0;
    }
    if (!s->require_client && client_ca_len > 0) {
        report(&r, SUBJECT_CLIENT_CA, "client certificates were not required at startup", NULL);
        if (key_len > 0) OPENSSL_cleanse(key, key_len);
        return 0;
    }
    SSL_CTX *fresh = load_pair(cert, cert_len, key, key_len, client_ca, client_ca_len, &r);
    if (fresh == NULL) return 0;
    mu_lock(&s->mu);
    SSL_CTX *old = s->ctx;
    s->ctx = fresh;
    mu_unlock(&s->mu);
    SSL_CTX_free(old);
    return 1;
}

/* Milliseconds since the acceptor last went through its loop, at most about REAP_MS while it works. */
int64_t marrow_whtls_acceptor_age(uint64_t handle) {
    return handle != 0 ? now_ms() - atomic_load(&from_handle(handle)->acceptor_seen) : INT64_MAX;
}

/* Copies the running totals in the order of enum count, and the latest handshake failure. */
void marrow_whtls_counts(uint64_t handle, uint64_t *counts, size_t len, uint8_t *text, size_t text_len) {
    if (handle == 0) return;
    server_t *s = from_handle(handle);
    mu_lock(&s->mu);
    for (size_t i = 0; i < len; i++) counts[i] = i < COUNTS ? s->counts[i] : 0;
    if (text_len > 0) snprintf((char *)text, text_len, "%s", s->last_failure);
    mu_unlock(&s->mu);
}

static int64_t seconds_between(const ASN1_TIME *from, const ASN1_TIME *to) {
    int days = 0, seconds = 0; /* a NULL time means now */
    if (ASN1_TIME_diff(&days, &seconds, from, to) != 1) return 0;
    return (int64_t)days * 86400 + seconds;
}

/* Seconds until the certificate in service expires, negative once it has, and its whole lifetime. */
void marrow_whtls_expiry(uint64_t handle, int64_t *remaining, int64_t *lifetime) {
    *remaining = 0;
    *lifetime = 0;
    if (handle == 0) return;
    server_t *s = from_handle(handle);
    mu_lock(&s->mu);
    X509 *leaf = SSL_CTX_get0_certificate(s->ctx);
    *remaining = seconds_between(NULL, X509_get0_notAfter(leaf));
    *lifetime = seconds_between(X509_get0_notBefore(leaf), X509_get0_notAfter(leaf));
    mu_unlock(&s->mu);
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
    struct timespec deadline;
    deadline_after(grace_ms, &deadline);
    mu_lock(&s->mu);
    while (s->active > 0 && mu_cond_timedwait(&s->finished, &s->mu, &deadline) != ETIMEDOUT) {}
    mu_unlock(&s->mu);

    atomic_store(&s->killed, true);
    raise_event(s->kill_ev);
    mu_lock(&s->mu);
    while (s->active > 0) mu_cond_wait(&s->finished, &s->mu);
    mu_unlock(&s->mu);
    reap(s);
    destroy(s);
}
