#if !defined(_POSIX_C_SOURCE) && !defined(__APPLE__)
#define _POSIX_C_SOURCE 200809L
#endif

#include <curl/curl.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <time.h>

#define MARROW_TLS_FLAG_INSECURE_SKIP_VERIFY (1u << 0)
#define MARROW_TLS_FLAG_VERIFY_HOSTNAME      (1u << 1)
#define MARROW_TLS_FLAG_MIN_TLS_13           (1u << 2)
#define MARROW_TLS_FLAG_ALLOW_H2             (1u << 3)

#define MARROW_TLS_DEFAULT_CONNECT_TIMEOUT_MS 10000L
#define MARROW_TLS_PENDING_SHRINK_THRESHOLD (1024u * 1024u)
/* The same limit as MAX_BUFFERED_RESPONSE_BYTES in pkg/kube_http. */
#define MARROW_TLS_MAX_BODY ((size_t)64 * 1024 * 1024)

static pthread_once_t g_marrow_tls_once = PTHREAD_ONCE_INIT;

static void marrow_tls_do_init(void) {
    /* On MultiSSL libcurl builds (such as macOS system libcurl with SecureTransport + LibreSSL),
       select the OpenSSL/LibreSSL backend so CURLOPT_CAINFO_BLOB, CURLOPT_SSLCERT_BLOB, and
       CURLOPT_SSLKEY_BLOB work natively in memory. On single-SSL Linux builds linked with OpenSSL,
       curl_global_sslset returns CURLSSLSET_OK or CURLSSLSET_NO_BACKENDS, both safe to ignore. */
    (void)curl_global_sslset(CURLSSLBACKEND_OPENSSL, NULL, NULL);
    (void)curl_global_init(CURL_GLOBAL_DEFAULT);
}

static void marrow_tls_ensure_init(void) {
    pthread_once(&g_marrow_tls_once, marrow_tls_do_init);
}

static int64_t marrow_monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000L);
}

typedef struct {
    uint8_t *data;
    size_t len;
    size_t cap;
    bool oom;
    bool too_large;
} marrow_buf_t;

static void marrow_buf_init(marrow_buf_t *b) {
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = false;
    b->too_large = false;
}

static void marrow_buf_free(marrow_buf_t *b) {
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = false;
    b->too_large = false;
}

static bool marrow_buf_append(marrow_buf_t *b, const void *src, size_t n) {
    if (n == 0) {
        return true;
    }
    if (b->oom || src == NULL) {
        b->oom = true;
        return false;
    }
    if (n > SIZE_MAX - b->len) {
        b->oom = true;
        return false;
    }
    size_t needed = b->len + n;
    if (needed > b->cap) {
        size_t new_cap = b->cap == 0 ? 512 : b->cap;
        while (new_cap < needed) {
            if (new_cap > SIZE_MAX / 2) {
                new_cap = needed;
                break;
            }
            new_cap *= 2;
        }
        uint8_t *next = (uint8_t *)realloc(b->data, new_cap);
        if (next == NULL) {
            b->oom = true;
            return false;
        }
        b->data = next;
        b->cap = new_cap;
    }
    memcpy(b->data + b->len, src, n);
    b->len += n;
    return true;
}

static size_t marrow_copy_out(const uint8_t *src, size_t src_len, uint8_t *dst, size_t cap) {
    if (cap == 0 || dst == NULL) {
        return src_len;
    }
    size_t n = src_len < cap ? src_len : cap;
    if (n > 0 && src != NULL) {
        memcpy(dst, src, n);
    }
    return n;
}

static bool marrow_has_nul(const uint8_t *ptr, size_t len) {
    if (len == 0) {
        return false;
    }
    if (ptr == NULL) {
        return true;
    }
    return memchr(ptr, '\0', len) != NULL;
}

static char *marrow_dup_cstr(const uint8_t *ptr, size_t len) {
    if (marrow_has_nul(ptr, len)) {
        return NULL;
    }
    char *out = (char *)malloc(len + 1);
    if (out == NULL) {
        return NULL;
    }
    if (len > 0) {
        memcpy(out, ptr, len);
    }
    out[len] = '\0';
    return out;
}

static bool marrow_starts_with_ci(const uint8_t *buf, size_t len, const char *prefix) {
    size_t plen = strlen(prefix);
    if (len < plen) {
        return false;
    }
    for (size_t i = 0; i < plen; i++) {
        uint8_t a = buf[i];
        uint8_t b = (uint8_t)prefix[i];
        if (a >= 'A' && a <= 'Z') {
            a = (uint8_t)(a + 32);
        }
        if (b >= 'A' && b <= 'Z') {
            b = (uint8_t)(b + 32);
        }
        if (a != b) {
            return false;
        }
    }
    return true;
}

typedef struct {
    marrow_buf_t headers;
    int32_t status;
    bool headers_done;
} marrow_header_state_t;

static void marrow_header_state_init(marrow_header_state_t *st) {
    marrow_buf_init(&st->headers);
    st->status = 0;
    st->headers_done = false;
}

static void marrow_header_state_free(marrow_header_state_t *st) {
    marrow_buf_free(&st->headers);
    st->status = 0;
    st->headers_done = false;
}

static size_t marrow_header_cb(char *buffer, size_t size, size_t nitems, void *userdata) {
    size_t total = size * nitems;
    marrow_header_state_t *st = (marrow_header_state_t *)userdata;
    if (st == NULL) {
        return 0;
    }
    size_t trimmed = total;
    while (trimmed > 0 && (buffer[trimmed - 1] == '\r' || buffer[trimmed - 1] == '\n')) {
        trimmed--;
    }
    if (trimmed == 0) {
        if (st->status >= 200) {
            st->headers_done = true;
        }
        return total;
    }
    if (trimmed >= 5 && memcmp(buffer, "HTTP/", 5) == 0) {
        st->headers.len = 0;
        st->headers_done = false;
        st->status = 0;
        size_t i = 5;
        while (i < trimmed && buffer[i] != ' ') {
            i++;
        }
        while (i < trimmed && buffer[i] == ' ') {
            i++;
        }
        int32_t code = 0;
        int digits = 0;
        while (i < trimmed && buffer[i] >= '0' && buffer[i] <= '9' && digits < 3) {
            code = code * 10 + (int32_t)(buffer[i] - '0');
            i++;
            digits++;
        }
        if (digits == 3) {
            st->status = code;
        }
        return total;
    }
    if (memchr(buffer, ':', trimmed) != NULL) {
        if (!marrow_buf_append(&st->headers, buffer, trimmed)) {
            return 0;
        }
        if (!marrow_buf_append(&st->headers, "\r\n", 2)) {
            return 0;
        }
    }
    return total;
}

static size_t marrow_buf_write_cb(char *ptr, size_t size, size_t nmemb, void *userdata) {
    size_t total = size * nmemb;
    marrow_buf_t *buf = (marrow_buf_t *)userdata;
    if (buf == NULL) {
        return 0;
    }
    if (total > MARROW_TLS_MAX_BODY || buf->len > MARROW_TLS_MAX_BODY - total) {
        buf->too_large = true;
        return 0;
    }
    if (!marrow_buf_append(buf, ptr, total)) {
        return 0;
    }
    return total;
}

static CURLcode marrow_build_header_slist(
    const uint8_t *headers_ptr,
    size_t headers_len,
    struct curl_slist **out_list
) {
    *out_list = NULL;
    struct curl_slist *list = NULL;
    bool has_expect = false;

    size_t pos = 0;
    while (pos < headers_len) {
        size_t start = pos;
        while (pos < headers_len && headers_ptr[pos] != '\n') {
            pos++;
        }
        size_t end = pos;
        if (pos < headers_len && headers_ptr[pos] == '\n') {
            pos++;
        }
        if (end > start && headers_ptr[end - 1] == '\r') {
            end--;
        }
        size_t line_len = end - start;
        if (line_len == 0) {
            continue;
        }
        if (marrow_starts_with_ci(headers_ptr + start, line_len, "expect:")) {
            has_expect = true;
        }
        char *line = marrow_dup_cstr(headers_ptr + start, line_len);
        if (line == NULL) {
            curl_slist_free_all(list);
            return CURLE_BAD_FUNCTION_ARGUMENT;
        }
        struct curl_slist *next = curl_slist_append(list, line);
        free(line);
        if (next == NULL) {
            curl_slist_free_all(list);
            return CURLE_OUT_OF_MEMORY;
        }
        list = next;
    }

    if (!has_expect) {
        struct curl_slist *next = curl_slist_append(list, "Expect:");
        if (next == NULL) {
            curl_slist_free_all(list);
            return CURLE_OUT_OF_MEMORY;
        }
        list = next;
    }

    *out_list = list;
    return CURLE_OK;
}

static CURLcode marrow_configure_easy(
    CURL *easy,
    const uint8_t *method_ptr, size_t method_len,
    const uint8_t *url_ptr, size_t url_len,
    const uint8_t *headers_ptr, size_t headers_len,
    const uint8_t *body_ptr, size_t body_len,
    const uint8_t *ca_ptr, size_t ca_len,
    const uint8_t *cert_ptr, size_t cert_len,
    const uint8_t *key_ptr, size_t key_len,
    uint32_t flags,
    int64_t timeout_ms,
    bool is_stream,
    char *errbuf,
    marrow_header_state_t *hdr_state,
    marrow_buf_t *body_buf,
    struct curl_slist **out_headers
) {
    *out_headers = NULL;
    if (method_len == 0 || url_len == 0) {
        snprintf(errbuf, CURL_ERROR_SIZE, "empty HTTP method or URL");
        return CURLE_URL_MALFORMAT;
    }

    char *method_cstr = marrow_dup_cstr(method_ptr, method_len);
    char *url_cstr = marrow_dup_cstr(url_ptr, url_len);
    if (method_cstr == NULL || url_cstr == NULL) {
        free(method_cstr);
        free(url_cstr);
        snprintf(errbuf, CURL_ERROR_SIZE, "invalid method or URL (NUL byte or OOM)");
        return CURLE_URL_MALFORMAT;
    }

    CURLcode rc = CURLE_OK;
    rc = curl_easy_setopt(easy, CURLOPT_ERRORBUFFER, errbuf);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_NOSIGNAL, 1L);
#if LIBCURL_VERSION_NUM >= 0x075700
    /* When a request gives up on a name server, do not wait for the thread that still asks it. */
    if (rc == CURLE_OK) (void)curl_easy_setopt(easy, CURLOPT_QUICK_EXIT, 1L);
#endif
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_FOLLOWLOCATION, 0L);
    /* Only the origin's headers may mark a watch open, never a proxy's CONNECT 200. */
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_SUPPRESS_CONNECT_HEADERS, 1L);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_URL, url_cstr);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_HEADERFUNCTION, marrow_header_cb);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_HEADERDATA, hdr_state);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_WRITEFUNCTION, marrow_buf_write_cb);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_WRITEDATA, body_buf);

    long connect_timeout = MARROW_TLS_DEFAULT_CONNECT_TIMEOUT_MS;
    if (timeout_ms > 0 && timeout_ms < connect_timeout) {
        connect_timeout = (long)timeout_ms;
    }
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_CONNECTTIMEOUT_MS, connect_timeout);
    if (rc == CURLE_OK) {
        if (!is_stream && timeout_ms > 0) {
            rc = curl_easy_setopt(easy, CURLOPT_TIMEOUT_MS, (long)timeout_ms);
        } else {
            rc = curl_easy_setopt(easy, CURLOPT_TIMEOUT_MS, 0L);
        }
    }

    /* HTTP version / ALPN policy */
    long http_ver = (flags & MARROW_TLS_FLAG_ALLOW_H2) ? CURL_HTTP_VERSION_2TLS : CURL_HTTP_VERSION_1_1;
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_HTTP_VERSION, http_ver);

    /* TLS verification & protocol version policy */
    bool insecure = (flags & MARROW_TLS_FLAG_INSECURE_SKIP_VERIFY) != 0;
    bool verify_host = (flags & MARROW_TLS_FLAG_VERIFY_HOSTNAME) != 0;
    bool min_tls_13 = (flags & MARROW_TLS_FLAG_MIN_TLS_13) != 0;

    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_SSL_VERIFYPEER, insecure ? 0L : 1L);
    if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_SSL_VERIFYHOST, (insecure || !verify_host) ? 0L : 2L);
    if (rc == CURLE_OK) {
        long ssl_ver = min_tls_13 ? CURL_SSLVERSION_TLSv1_3 : CURL_SSLVERSION_TLSv1_2;
        rc = curl_easy_setopt(easy, CURLOPT_SSLVERSION, ssl_ver);
    }

    /* In-memory CA bundle (PEM) */
    if (rc == CURLE_OK && ca_len > 0 && ca_ptr != NULL) {
        struct curl_blob ca_blob;
        ca_blob.data = (void *)ca_ptr;
        ca_blob.len = ca_len;
        ca_blob.flags = CURL_BLOB_COPY;
        rc = curl_easy_setopt(easy, CURLOPT_CAINFO_BLOB, &ca_blob);
        /* That replaces libcurl's file of CAs, but not its directory, for example /etc/ssl/certs. Without
           this, any CA that the system trusts could vouch for the API server and receive the token. */
        if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_CAPATH, NULL);
    }

    /* In-memory client certificate & private key for mTLS (PEM) */
    if (rc == CURLE_OK && cert_len > 0 && key_len > 0 && cert_ptr != NULL && key_ptr != NULL) {
        struct curl_blob cert_blob;
        cert_blob.data = (void *)cert_ptr;
        cert_blob.len = cert_len;
        cert_blob.flags = CURL_BLOB_COPY;

        struct curl_blob key_blob;
        key_blob.data = (void *)key_ptr;
        key_blob.len = key_len;
        key_blob.flags = CURL_BLOB_COPY;

        rc = curl_easy_setopt(easy, CURLOPT_SSLCERTTYPE, "PEM");
        if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_SSLCERT_BLOB, &cert_blob);
        if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_SSLKEYTYPE, "PEM");
        if (rc == CURLE_OK) rc = curl_easy_setopt(easy, CURLOPT_SSLKEY_BLOB, &key_blob);
    }

    /* Request headers */
    if (rc == CURLE_OK) {
        rc = marrow_build_header_slist(headers_ptr, headers_len, out_headers);
        if (rc == CURLE_OK && *out_headers != NULL) {
            rc = curl_easy_setopt(easy, CURLOPT_HTTPHEADER, *out_headers);
        }
    }

    /* Method and request body */
    if (rc == CURLE_OK) {
        bool wants_empty_body = (strcmp(method_cstr, "POST") == 0)
            || (strcmp(method_cstr, "PUT") == 0)
            || (strcmp(method_cstr, "PATCH") == 0);
        if (body_len > 0 && body_ptr != NULL) {
            rc = curl_easy_setopt(easy, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)body_len);
            if (rc == CURLE_OK) {
                rc = curl_easy_setopt(easy, CURLOPT_COPYPOSTFIELDS, (const char *)body_ptr);
            }
        } else if (wants_empty_body) {
            rc = curl_easy_setopt(easy, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)0);
            if (rc == CURLE_OK) {
                rc = curl_easy_setopt(easy, CURLOPT_POSTFIELDS, "");
            }
        }
        if (rc == CURLE_OK) {
            rc = curl_easy_setopt(easy, CURLOPT_CUSTOMREQUEST, method_cstr);
        }
    }

    free(method_cstr);
    free(url_cstr);
    return rc;
}

/* =============================== Connections =============================== */

/* A multi handle keeps its live connections when a transfer leaves it, so parking the pair avoids a
   TCP and TLS handshake for each request. A pair is only reused for the same CA, client certificate,
   private key and TLS flags: a connection authenticated as one identity never serves another. */
#define MARROW_TLS_MAX_IDLE 8

typedef struct {
    CURLM *multi;
    CURL *easy;
    uint64_t identity;
} marrow_tls_conn_t;

static pthread_mutex_t g_marrow_idle_lock = PTHREAD_MUTEX_INITIALIZER;
static marrow_tls_conn_t g_marrow_idle[MARROW_TLS_MAX_IDLE];
static size_t g_marrow_idle_len = 0;

static uint64_t marrow_hash(uint64_t h, const void *data, size_t len) {
    const uint8_t *bytes = (const uint8_t *)data;
    for (size_t i = 0; i < len; i++) {
        h = (h ^ bytes[i]) * 1099511628211ULL;
    }
    return h;
}

static uint64_t marrow_tls_identity(
    const uint8_t *ca_ptr, size_t ca_len,
    const uint8_t *cert_ptr, size_t cert_len,
    const uint8_t *key_ptr, size_t key_len,
    uint32_t flags
) {
    size_t lens[3] = { ca_len, cert_len, key_len };
    uint64_t h = marrow_hash(14695981039346656037ULL, lens, sizeof(lens));
    h = marrow_hash(h, ca_ptr, ca_len);
    h = marrow_hash(h, cert_ptr, cert_len);
    h = marrow_hash(h, key_ptr, key_len);
    return marrow_hash(h, &flags, sizeof(flags));
}

static void marrow_conn_cleanup(marrow_tls_conn_t *c) {
    if (c->easy != NULL) {
        curl_easy_cleanup(c->easy);
    }
    if (c->multi != NULL) {
        curl_multi_cleanup(c->multi);
    }
    c->easy = NULL;
    c->multi = NULL;
}

/* Returns false when libcurl is out of memory. */
static bool marrow_conn_acquire(marrow_tls_conn_t *c, uint64_t identity) {
    c->multi = NULL;
    c->easy = NULL;
    c->identity = identity;
    pthread_mutex_lock(&g_marrow_idle_lock);
    for (size_t i = g_marrow_idle_len; i > 0; i--) {
        if (g_marrow_idle[i - 1].identity == identity) {
            *c = g_marrow_idle[i - 1];
            g_marrow_idle[i - 1] = g_marrow_idle[--g_marrow_idle_len];
            break;
        }
    }
    pthread_mutex_unlock(&g_marrow_idle_lock);
    if (c->multi != NULL) {
        return true;
    }
    c->multi = curl_multi_init();
    c->easy = curl_easy_init();
    if (c->multi == NULL || c->easy == NULL ||
        curl_multi_setopt(c->multi, CURLMOPT_MAXCONNECTS, 1L) != CURLM_OK) {
        marrow_conn_cleanup(c);
        return false;
    }
    return true;
}

/* Parks a healthy pair whose transfer has left the multi handle. Evicts another when full so rotated
   credentials do not pin the pool. */
static void marrow_conn_park(marrow_tls_conn_t *c) {
    marrow_tls_conn_t evicted = { NULL, NULL, 0 };
    /* Drops every option, including pointers into the finished request and copied key material. */
    curl_easy_reset(c->easy);
    pthread_mutex_lock(&g_marrow_idle_lock);
    if (g_marrow_idle_len == MARROW_TLS_MAX_IDLE) {
        evicted = g_marrow_idle[0];
        g_marrow_idle[0] = g_marrow_idle[--g_marrow_idle_len];
    }
    g_marrow_idle[g_marrow_idle_len++] = *c;
    pthread_mutex_unlock(&g_marrow_idle_lock);
    c->multi = NULL;
    c->easy = NULL;
    marrow_conn_cleanup(&evicted);
}

/* ================================ Transfers ================================ */

/* A request or a watch. No function here waits for the network: the caller steps the transfer, and
   when it is pending, waits for the sockets that marrow_tls_wait_for names. Blood runs only as many
   tasks at once as the process has CPUs and counts a C call as running, so a C call that waits, or a
   watch that never waits outside of C, keeps the CPU from every other task. */
typedef struct {
    marrow_tls_conn_t conn;
    struct curl_slist *req_headers;
    marrow_header_state_t hdr;
    marrow_buf_t body;
    size_t body_off;
    char errbuf[CURL_ERROR_SIZE];
    int32_t curl_code;
    bool is_stream;
    bool added;
    bool done;
    int64_t open_deadline_ms; /* when the headers of a stream must have arrived */
    int64_t idle_deadline_ms; /* when a stream without data has failed; 0 while data arrives */
} marrow_tls_transfer_t;

#ifndef MARROW_TLS_STREAM_IDLE_MS /* a test uses less */
#define MARROW_TLS_STREAM_IDLE_MS 90000
#endif

/* States returned by marrow_tls_step. */
#define MARROW_TLS_PENDING 0
#define MARROW_TLS_HEADERS 1 /* a stream is open; more data may follow */
#define MARROW_TLS_DONE    2 /* finished or failed, see marrow_tls_curl_code */

static marrow_tls_transfer_t *marrow_from_handle(uint64_t handle) {
    return (marrow_tls_transfer_t *)(uintptr_t)handle;
}

static void marrow_fail(marrow_tls_transfer_t *t, CURLcode code, const char *what) {
    t->curl_code = (int32_t)code;
    t->done = true;
    if (t->errbuf[0] == '\0') {
        snprintf(t->errbuf, sizeof(t->errbuf), "%s", what != NULL ? what : curl_easy_strerror(code));
    }
}

size_t marrow_tls_copy_version(uint8_t *dst, size_t cap) {
    marrow_tls_ensure_init();
    const char *ver = curl_version();
    if (ver == NULL) {
        return 0;
    }
    return marrow_copy_out((const uint8_t *)ver, strlen(ver), dst, cap);
}

/* Prepares a request (is_stream 0) or a watch (1) without sending anything. For a watch, timeout_ms
   limits the time until the headers arrive. Returns 0 only when out of memory. */
uint64_t marrow_tls_open(
    const uint8_t *method_ptr, size_t method_len,
    const uint8_t *url_ptr, size_t url_len,
    const uint8_t *headers_ptr, size_t headers_len,
    const uint8_t *body_ptr, size_t body_len,
    const uint8_t *ca_ptr, size_t ca_len,
    const uint8_t *cert_ptr, size_t cert_len,
    const uint8_t *key_ptr, size_t key_len,
    uint32_t flags,
    uint32_t is_stream,
    int64_t timeout_ms
) {
    marrow_tls_ensure_init();

    marrow_tls_transfer_t *t = (marrow_tls_transfer_t *)calloc(1, sizeof(marrow_tls_transfer_t));
    if (t == NULL) {
        return 0;
    }
    marrow_header_state_init(&t->hdr);
    marrow_buf_init(&t->body);
    t->is_stream = is_stream != 0;
    t->open_deadline_ms = marrow_monotonic_ms() + timeout_ms;

    uint64_t identity = marrow_tls_identity(ca_ptr, ca_len, cert_ptr, cert_len, key_ptr, key_len, flags);
    if (!marrow_conn_acquire(&t->conn, identity)) {
        marrow_fail(t, CURLE_FAILED_INIT, "libcurl could not be set up");
        return (uint64_t)(uintptr_t)t;
    }
    CURLcode rc = marrow_configure_easy(
        t->conn.easy,
        method_ptr, method_len,
        url_ptr, url_len,
        headers_ptr, headers_len,
        body_ptr, body_len,
        ca_ptr, ca_len,
        cert_ptr, cert_len,
        key_ptr, key_len,
        flags,
        timeout_ms,
        t->is_stream,
        t->errbuf,
        &t->hdr,
        &t->body,
        &t->req_headers
    );
    if (rc != CURLE_OK) {
        marrow_fail(t, rc, NULL);
        return (uint64_t)(uintptr_t)t;
    }
    CURLMcode mc = curl_multi_add_handle(t->conn.multi, t->conn.easy);
    if (mc != CURLM_OK) {
        marrow_fail(t, CURLE_FAILED_INIT, curl_multi_strerror(mc));
        return (uint64_t)(uintptr_t)t;
    }
    t->added = true;
    return (uint64_t)(uintptr_t)t;
}

/* Sends and receives what is possible without waiting, and returns the state of the transfer. */
int32_t marrow_tls_step(uint64_t handle) {
    marrow_tls_transfer_t *t = marrow_from_handle(handle);
    if (t == NULL || t->done) {
        return MARROW_TLS_DONE;
    }
    size_t before = t->body.len;
    int still_running = 0;
    CURLMcode mc = curl_multi_perform(t->conn.multi, &still_running);
    if (mc != CURLM_OK) {
        marrow_fail(t, CURLE_RECV_ERROR, curl_multi_strerror(mc));
        return MARROW_TLS_DONE;
    }
    int queued = 0;
    CURLMsg *msg = NULL;
    while ((msg = curl_multi_info_read(t->conn.multi, &queued)) != NULL) {
        if (msg->msg == CURLMSG_DONE && msg->easy_handle == t->conn.easy) {
            t->done = true;
            if (msg->data.result != CURLE_OK) {
                marrow_fail(t, msg->data.result, NULL);
            }
        }
    }
    if (t->body.too_large) {
        t->errbuf[0] = '\0';
        marrow_fail(t, CURLE_FILESIZE_EXCEEDED, "the answer is larger than 64 MiB");
        return MARROW_TLS_DONE;
    }
    if (t->body.oom || t->hdr.headers.oom) {
        t->errbuf[0] = '\0';
        marrow_fail(t, CURLE_OUT_OF_MEMORY, "out of memory buffering HTTP response");
        return MARROW_TLS_DONE;
    }
    if (still_running == 0) {
        t->done = true;
    }
    if (t->done) {
        long http_code = 0;
        if (t->curl_code == CURLE_OK && t->hdr.status == 0 &&
            curl_easy_getinfo(t->conn.easy, CURLINFO_RESPONSE_CODE, &http_code) == CURLE_OK) {
            t->hdr.status = (int32_t)http_code;
        }
        return MARROW_TLS_DONE;
    }
    if (!t->is_stream) {
        return MARROW_TLS_PENDING; /* CURLOPT_TIMEOUT_MS ends it */
    }
    int64_t now = marrow_monotonic_ms();
    if (!t->hdr.headers_done) {
        if (now >= t->open_deadline_ms) {
            marrow_fail(t, CURLE_OPERATION_TIMEDOUT, "timed out waiting for HTTP response headers");
            return MARROW_TLS_DONE;
        }
        return MARROW_TLS_PENDING;
    }
    if (t->body.len != before || t->body_off < t->body.len) {
        t->idle_deadline_ms = 0;
    } else if (t->idle_deadline_ms == 0) {
        t->idle_deadline_ms = now + MARROW_TLS_STREAM_IDLE_MS;
    } else if (now >= t->idle_deadline_ms) {
        marrow_fail(t, CURLE_OPERATION_TIMEDOUT, "stream read timed out");
        return MARROW_TLS_DONE;
    }
    return MARROW_TLS_HEADERS;
}

/* Names up to `fds_cap` sockets to wait for, with 1 for reading and 2 for writing in `events`, and
   -1 after the last one. Returns after how many milliseconds to step again at the latest. */
int64_t marrow_tls_wait_for(uint64_t handle, int32_t *fds, size_t fds_cap, uint32_t *events, size_t events_cap) {
    for (size_t i = 0; i < fds_cap; i++) {
        fds[i] = -1;
    }
    marrow_tls_transfer_t *t = marrow_from_handle(handle);
    if (t == NULL || t->done) {
        return 0;
    }
    fd_set readable, writable, failed;
    FD_ZERO(&readable);
    FD_ZERO(&writable);
    FD_ZERO(&failed);
    int highest = -1;
    size_t count = 0;
    if (curl_multi_fdset(t->conn.multi, &readable, &writable, &failed, &highest) == CURLM_OK) {
        for (int fd = 0; fd <= highest && count < fds_cap && count < events_cap; fd++) {
            uint32_t wanted = (FD_ISSET(fd, &readable) ? 1u : 0u) | (FD_ISSET(fd, &writable) ? 2u : 0u);
            if (wanted != 0) {
                fds[count] = fd;
                events[count] = wanted;
                count++;
            }
        }
    }
    long timer = -1;
    (void)curl_multi_timeout(t->conn.multi, &timer);
    /* libcurl names no socket while it resolves a name, or for one that an fd_set cannot hold. */
    long most = count > 0 ? 1000 : 20;
    return timer >= 0 && timer < most ? timer : most;
}

int32_t marrow_tls_status(uint64_t handle) {
    return handle == 0 ? 0 : marrow_from_handle(handle)->hdr.status;
}

int32_t marrow_tls_curl_code(uint64_t handle) {
    return handle == 0 ? (int32_t)CURLE_OUT_OF_MEMORY : marrow_from_handle(handle)->curl_code;
}

size_t marrow_tls_copy_err(uint64_t handle, uint8_t *dst, size_t cap) {
    const char *msg = handle == 0 ? "out of memory" : marrow_from_handle(handle)->errbuf;
    return marrow_copy_out((const uint8_t *)msg, strlen(msg), dst, cap);
}

size_t marrow_tls_copy_headers(uint64_t handle, uint8_t *dst, size_t cap) {
    if (handle == 0) {
        return 0;
    }
    const marrow_tls_transfer_t *t = marrow_from_handle(handle);
    return marrow_copy_out(t->hdr.headers.data, t->hdr.headers.len, dst, cap);
}

/* How many received bytes marrow_tls_take has not returned yet. */
size_t marrow_tls_available(uint64_t handle) {
    return handle == 0 ? 0 : marrow_from_handle(handle)->body.len - marrow_from_handle(handle)->body_off;
}

/* Moves up to `cap` received bytes to `dst` and returns how many. */
size_t marrow_tls_take(uint64_t handle, uint8_t *dst, size_t cap) {
    size_t n = marrow_tls_available(handle);
    if (n > cap) {
        n = cap;
    }
    if (n == 0) {
        return 0;
    }
    marrow_tls_transfer_t *t = marrow_from_handle(handle);
    memcpy(dst, t->body.data + t->body_off, n);
    t->body_off += n;
    if (t->body_off == t->body.len) {
        t->body.len = 0;
        t->body_off = 0;
        if (t->body.cap > MARROW_TLS_PENDING_SHRINK_THRESHOLD) {
            marrow_buf_free(&t->body);
        }
    }
    return n;
}

void marrow_tls_close(uint64_t handle) {
    if (handle == 0) {
        return;
    }
    marrow_tls_transfer_t *t = marrow_from_handle(handle);
    bool removed = !t->added || curl_multi_remove_handle(t->conn.multi, t->conn.easy) == CURLM_OK;
    /* A watch that is closed early leaves an unfinished answer on its connection. */
    if (removed && t->done && t->curl_code == CURLE_OK && t->conn.easy != NULL) {
        marrow_conn_park(&t->conn);
    } else {
        marrow_conn_cleanup(&t->conn);
    }
    if (t->req_headers != NULL) {
        curl_slist_free_all(t->req_headers);
    }
    marrow_header_state_free(&t->hdr);
    marrow_buf_free(&t->body);
    free(t);
}
