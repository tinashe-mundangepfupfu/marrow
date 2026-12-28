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
#include <time.h>

#define MARROW_TLS_FLAG_INSECURE_SKIP_VERIFY (1u << 0)
#define MARROW_TLS_FLAG_VERIFY_HOSTNAME      (1u << 1)
#define MARROW_TLS_FLAG_MIN_TLS_13           (1u << 2)
#define MARROW_TLS_FLAG_ALLOW_H2             (1u << 3)

#define MARROW_TLS_DEFAULT_CONNECT_TIMEOUT_MS 10000L
#define MARROW_TLS_DEFAULT_STREAM_OPEN_TIMEOUT_MS 30000LL
#define MARROW_TLS_PENDING_SHRINK_THRESHOLD (1024u * 1024u)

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
} marrow_buf_t;

static void marrow_buf_init(marrow_buf_t *b) {
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = false;
}

static void marrow_buf_free(marrow_buf_t *b) {
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = false;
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

/* ============================ Idle Connections ============================ */

/* An easy handle keeps its live connections across curl_easy_reset, so parking handles avoids a TCP
   and TLS handshake for each request. A handle is only reused for the same CA, client certificate,
   private key and TLS flags: a connection authenticated as one identity never serves another. */
#define MARROW_TLS_MAX_IDLE 8

typedef struct {
    CURL *easy;
    uint64_t identity;
} marrow_tls_idle_t;

static pthread_mutex_t g_marrow_idle_lock = PTHREAD_MUTEX_INITIALIZER;
static marrow_tls_idle_t g_marrow_idle[MARROW_TLS_MAX_IDLE];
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

static CURL *marrow_easy_acquire(uint64_t identity) {
    CURL *easy = NULL;
    pthread_mutex_lock(&g_marrow_idle_lock);
    for (size_t i = g_marrow_idle_len; i > 0; i--) {
        if (g_marrow_idle[i - 1].identity == identity) {
            easy = g_marrow_idle[i - 1].easy;
            g_marrow_idle[i - 1] = g_marrow_idle[--g_marrow_idle_len];
            break;
        }
    }
    pthread_mutex_unlock(&g_marrow_idle_lock);
    return easy != NULL ? easy : curl_easy_init();
}

/* Parks a healthy handle. Evicts another when full so rotated credentials do not pin the pool. */
static void marrow_easy_release(CURL *easy, uint64_t identity, bool healthy) {
    CURL *evicted = easy;
    if (healthy) {
        /* Drops every option, including pointers into the finished request and copied key material. */
        curl_easy_reset(easy);
        pthread_mutex_lock(&g_marrow_idle_lock);
        if (g_marrow_idle_len < MARROW_TLS_MAX_IDLE) {
            evicted = NULL;
        } else {
            evicted = g_marrow_idle[0].easy;
            g_marrow_idle[0] = g_marrow_idle[--g_marrow_idle_len];
        }
        g_marrow_idle[g_marrow_idle_len].easy = easy;
        g_marrow_idle[g_marrow_idle_len].identity = identity;
        g_marrow_idle_len++;
        pthread_mutex_unlock(&g_marrow_idle_lock);
    }
    if (evicted != NULL) {
        curl_easy_cleanup(evicted);
    }
}

/* ========================== One-Shot Request API ========================== */

typedef struct {
    marrow_header_state_t hdr;
    marrow_buf_t body;
    char errbuf[CURL_ERROR_SIZE];
    int32_t curl_code;
} marrow_tls_resp_t;

size_t marrow_tls_copy_version(uint8_t *dst, size_t cap) {
    marrow_tls_ensure_init();
    const char *ver = curl_version();
    if (ver == NULL) {
        return 0;
    }
    return marrow_copy_out((const uint8_t *)ver, strlen(ver), dst, cap);
}

uint64_t marrow_tls_request(
    const uint8_t *method_ptr, size_t method_len,
    const uint8_t *url_ptr, size_t url_len,
    const uint8_t *headers_ptr, size_t headers_len,
    const uint8_t *body_ptr, size_t body_len,
    const uint8_t *ca_ptr, size_t ca_len,
    const uint8_t *cert_ptr, size_t cert_len,
    const uint8_t *key_ptr, size_t key_len,
    uint32_t flags,
    int64_t timeout_ms
) {
    marrow_tls_ensure_init();

    marrow_tls_resp_t *resp = (marrow_tls_resp_t *)calloc(1, sizeof(marrow_tls_resp_t));
    if (resp == NULL) {
        return 0;
    }
    marrow_header_state_init(&resp->hdr);
    marrow_buf_init(&resp->body);

    uint64_t identity = marrow_tls_identity(
        ca_ptr, ca_len, cert_ptr, cert_len, key_ptr, key_len, flags);
    CURL *easy = marrow_easy_acquire(identity);
    if (easy == NULL) {
        resp->curl_code = (int32_t)CURLE_FAILED_INIT;
        snprintf(resp->errbuf, sizeof(resp->errbuf), "curl_easy_init failed");
        return (uint64_t)(uintptr_t)resp;
    }

    struct curl_slist *req_headers = NULL;
    CURLcode rc = marrow_configure_easy(
        easy,
        method_ptr, method_len,
        url_ptr, url_len,
        headers_ptr, headers_len,
        body_ptr, body_len,
        ca_ptr, ca_len,
        cert_ptr, cert_len,
        key_ptr, key_len,
        flags,
        timeout_ms,
        false,
        resp->errbuf,
        &resp->hdr,
        &resp->body,
        &req_headers
    );

    if (rc == CURLE_OK) {
        rc = curl_easy_perform(easy);
    }

    if (resp->body.oom || resp->hdr.headers.oom) {
        rc = CURLE_OUT_OF_MEMORY;
        snprintf(resp->errbuf, sizeof(resp->errbuf), "out of memory buffering HTTP response");
    }

    resp->curl_code = (int32_t)rc;
    if (rc == CURLE_OK && resp->hdr.status == 0) {
        long http_code = 0;
        if (curl_easy_getinfo(easy, CURLINFO_RESPONSE_CODE, &http_code) == CURLE_OK) {
            resp->hdr.status = (int32_t)http_code;
        }
    }
    if (rc != CURLE_OK && resp->errbuf[0] == '\0') {
        snprintf(resp->errbuf, sizeof(resp->errbuf), "%s", curl_easy_strerror(rc));
    }

    marrow_easy_release(easy, identity, rc == CURLE_OK);
    if (req_headers != NULL) {
        curl_slist_free_all(req_headers);
    }
    return (uint64_t)(uintptr_t)resp;
}

int32_t marrow_tls_resp_status(uint64_t handle) {
    if (handle == 0) {
        return 0;
    }
    const marrow_tls_resp_t *resp = (const marrow_tls_resp_t *)(uintptr_t)handle;
    return resp->hdr.status;
}

int32_t marrow_tls_resp_curl_code(uint64_t handle) {
    if (handle == 0) {
        return (int32_t)CURLE_OUT_OF_MEMORY;
    }
    const marrow_tls_resp_t *resp = (const marrow_tls_resp_t *)(uintptr_t)handle;
    return resp->curl_code;
}

size_t marrow_tls_resp_copy_err(uint64_t handle, uint8_t *dst, size_t cap) {
    if (handle == 0) {
        const char *msg = "out of memory";
        return marrow_copy_out((const uint8_t *)msg, strlen(msg), dst, cap);
    }
    const marrow_tls_resp_t *resp = (const marrow_tls_resp_t *)(uintptr_t)handle;
    return marrow_copy_out((const uint8_t *)resp->errbuf, strlen(resp->errbuf), dst, cap);
}

size_t marrow_tls_resp_copy_headers(uint64_t handle, uint8_t *dst, size_t cap) {
    if (handle == 0) {
        return 0;
    }
    const marrow_tls_resp_t *resp = (const marrow_tls_resp_t *)(uintptr_t)handle;
    return marrow_copy_out(resp->hdr.headers.data, resp->hdr.headers.len, dst, cap);
}

size_t marrow_tls_resp_copy_body(uint64_t handle, uint8_t *dst, size_t cap) {
    if (handle == 0) {
        return 0;
    }
    const marrow_tls_resp_t *resp = (const marrow_tls_resp_t *)(uintptr_t)handle;
    return marrow_copy_out(resp->body.data, resp->body.len, dst, cap);
}

void marrow_tls_resp_free(uint64_t handle) {
    if (handle == 0) {
        return;
    }
    marrow_tls_resp_t *resp = (marrow_tls_resp_t *)(uintptr_t)handle;
    marrow_header_state_free(&resp->hdr);
    marrow_buf_free(&resp->body);
    free(resp);
}

/* ========================== Streaming Watch API =========================== */

typedef struct {
    CURLM *multi;
    CURL *easy;
    struct curl_slist *req_headers;
    marrow_header_state_t hdr;
    marrow_buf_t pending;
    size_t pending_off;
    char errbuf[CURL_ERROR_SIZE];
    int32_t curl_code;
    bool transfer_done;
    int64_t idle_deadline_ms;
    bool has_error;
} marrow_tls_stream_t;

static void marrow_stream_check_done(marrow_tls_stream_t *s) {
    int msgs_in_queue = 0;
    CURLMsg *msg = NULL;
    while ((msg = curl_multi_info_read(s->multi, &msgs_in_queue)) != NULL) {
        if (msg->msg == CURLMSG_DONE && msg->easy_handle == s->easy) {
            s->transfer_done = true;
            if (msg->data.result != CURLE_OK) {
                s->curl_code = (int32_t)msg->data.result;
                s->has_error = true;
                if (s->errbuf[0] == '\0') {
                    snprintf(s->errbuf, sizeof(s->errbuf), "%s", curl_easy_strerror(msg->data.result));
                }
            }
        }
    }
}

static size_t marrow_stream_drain_pending(marrow_tls_stream_t *s, uint8_t *dst, size_t cap) {
    if (s->pending_off >= s->pending.len) {
        return 0;
    }
    size_t avail = s->pending.len - s->pending_off;
    size_t n = avail < cap ? avail : cap;
    memcpy(dst, s->pending.data + s->pending_off, n);
    s->pending_off += n;
    if (s->pending_off >= s->pending.len) {
        s->pending.len = 0;
        s->pending_off = 0;
        if (s->pending.cap > MARROW_TLS_PENDING_SHRINK_THRESHOLD) {
            marrow_buf_free(&s->pending);
        }
    }
    return n;
}

uint64_t marrow_tls_stream_open(
    const uint8_t *method_ptr, size_t method_len,
    const uint8_t *url_ptr, size_t url_len,
    const uint8_t *headers_ptr, size_t headers_len,
    const uint8_t *body_ptr, size_t body_len,
    const uint8_t *ca_ptr, size_t ca_len,
    const uint8_t *cert_ptr, size_t cert_len,
    const uint8_t *key_ptr, size_t key_len,
    uint32_t flags,
    int64_t timeout_ms
) {
    marrow_tls_ensure_init();

    marrow_tls_stream_t *s = (marrow_tls_stream_t *)calloc(1, sizeof(marrow_tls_stream_t));
    if (s == NULL) {
        return 0;
    }
    marrow_header_state_init(&s->hdr);
    marrow_buf_init(&s->pending);

    s->multi = curl_multi_init();
    s->easy = curl_easy_init();
    if (s->multi == NULL || s->easy == NULL) {
        s->curl_code = (int32_t)CURLE_FAILED_INIT;
        s->has_error = true;
        s->transfer_done = true;
        snprintf(s->errbuf, sizeof(s->errbuf), "curl_multi_init/curl_easy_init failed");
        return (uint64_t)(uintptr_t)s;
    }

    CURLcode rc = marrow_configure_easy(
        s->easy,
        method_ptr, method_len,
        url_ptr, url_len,
        headers_ptr, headers_len,
        body_ptr, body_len,
        ca_ptr, ca_len,
        cert_ptr, cert_len,
        key_ptr, key_len,
        flags,
        timeout_ms,
        true,
        s->errbuf,
        &s->hdr,
        &s->pending,
        &s->req_headers
    );
    if (rc != CURLE_OK) {
        s->curl_code = (int32_t)rc;
        s->has_error = true;
        s->transfer_done = true;
        if (s->errbuf[0] == '\0') {
            snprintf(s->errbuf, sizeof(s->errbuf), "%s", curl_easy_strerror(rc));
        }
        return (uint64_t)(uintptr_t)s;
    }

    CURLMcode mc = curl_multi_add_handle(s->multi, s->easy);
    if (mc != CURLM_OK) {
        s->curl_code = (int32_t)CURLE_FAILED_INIT;
        s->has_error = true;
        s->transfer_done = true;
        snprintf(s->errbuf, sizeof(s->errbuf), "curl_multi_add_handle: %s", curl_multi_strerror(mc));
        return (uint64_t)(uintptr_t)s;
    }

    int64_t open_timeout = timeout_ms > 0 ? timeout_ms : MARROW_TLS_DEFAULT_STREAM_OPEN_TIMEOUT_MS;
    int64_t deadline_ms = marrow_monotonic_ms() + open_timeout;

    while (!s->hdr.headers_done && !s->transfer_done) {
        int still_running = 0;
        mc = curl_multi_perform(s->multi, &still_running);
        if (mc != CURLM_OK) {
            s->curl_code = (int32_t)CURLE_RECV_ERROR;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "curl_multi_perform: %s", curl_multi_strerror(mc));
            break;
        }
        marrow_stream_check_done(s);

        if (s->pending.oom || s->hdr.headers.oom) {
            s->curl_code = (int32_t)CURLE_OUT_OF_MEMORY;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "out of memory buffering HTTP stream headers");
            break;
        }
        if (s->hdr.headers_done || s->transfer_done) {
            break;
        }
        if (still_running == 0) {
            s->transfer_done = true;
            break;
        }

        int64_t rem = deadline_ms - marrow_monotonic_ms();
        if (rem <= 0) {
            s->curl_code = (int32_t)CURLE_OPERATION_TIMEDOUT;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "timed out waiting for HTTP response headers");
            break;
        }
        int poll_ms = rem > 250 ? 250 : (int)rem;
        int numfds = 0;
        mc = curl_multi_poll(s->multi, NULL, 0, poll_ms, &numfds);
        if (mc != CURLM_OK) {
            s->curl_code = (int32_t)CURLE_RECV_ERROR;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "curl_multi_poll: %s", curl_multi_strerror(mc));
            break;
        }
    }

    if (!s->has_error && s->hdr.status == 0) {
        long http_code = 0;
        if (curl_easy_getinfo(s->easy, CURLINFO_RESPONSE_CODE, &http_code) == CURLE_OK) {
            s->hdr.status = (int32_t)http_code;
        }
    }

    return (uint64_t)(uintptr_t)s;
}

int32_t marrow_tls_stream_status(uint64_t handle) {
    if (handle == 0) {
        return 0;
    }
    const marrow_tls_stream_t *s = (const marrow_tls_stream_t *)(uintptr_t)handle;
    return s->hdr.status;
}

int32_t marrow_tls_stream_curl_code(uint64_t handle) {
    if (handle == 0) {
        return (int32_t)CURLE_OUT_OF_MEMORY;
    }
    const marrow_tls_stream_t *s = (const marrow_tls_stream_t *)(uintptr_t)handle;
    return s->curl_code;
}

size_t marrow_tls_stream_copy_err(uint64_t handle, uint8_t *dst, size_t cap) {
    if (handle == 0) {
        const char *msg = "out of memory";
        return marrow_copy_out((const uint8_t *)msg, strlen(msg), dst, cap);
    }
    const marrow_tls_stream_t *s = (const marrow_tls_stream_t *)(uintptr_t)handle;
    return marrow_copy_out((const uint8_t *)s->errbuf, strlen(s->errbuf), dst, cap);
}

size_t marrow_tls_stream_copy_headers(uint64_t handle, uint8_t *dst, size_t cap) {
    if (handle == 0) {
        return 0;
    }
    const marrow_tls_stream_t *s = (const marrow_tls_stream_t *)(uintptr_t)handle;
    return marrow_copy_out(s->hdr.headers.data, s->hdr.headers.len, dst, cap);
}

int64_t marrow_tls_stream_read(uint64_t handle, uint8_t *dst, size_t cap, int64_t timeout_ms) {
    if (handle == 0 || dst == NULL || cap == 0) {
        return -1;
    }
    marrow_tls_stream_t *s = (marrow_tls_stream_t *)(uintptr_t)handle;

    size_t drained = marrow_stream_drain_pending(s, dst, cap);
    if (drained > 0) {
        s->idle_deadline_ms = 0;
        return (int64_t)drained;
    }
    if (s->pending.oom || s->hdr.headers.oom) {
        s->curl_code = (int32_t)CURLE_OUT_OF_MEMORY;
        s->has_error = true;
        return -1;
    }
    if (s->transfer_done) {
        return s->has_error ? -1 : 0;
    }

    // A poll expiry yields to the informer without resetting the idle deadline.
    int64_t now = marrow_monotonic_ms();
    if (!s->idle_deadline_ms) s->idle_deadline_ms = now + 90000;
    int64_t deadline_ms = now + timeout_ms;

    for (;;) {
        int still_running = 0;
        CURLMcode mc = curl_multi_perform(s->multi, &still_running);
        if (mc != CURLM_OK) {
            s->curl_code = (int32_t)CURLE_RECV_ERROR;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "curl_multi_perform: %s", curl_multi_strerror(mc));
            return -1;
        }
        marrow_stream_check_done(s);

        drained = marrow_stream_drain_pending(s, dst, cap);
        if (drained > 0) {
            s->idle_deadline_ms = 0;
            return (int64_t)drained;
        }
        if (s->pending.oom) {
            s->curl_code = (int32_t)CURLE_OUT_OF_MEMORY;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "out of memory buffering HTTP stream chunk");
            return -1;
        }
        if (s->transfer_done || still_running == 0) {
            s->transfer_done = true;
            return s->has_error ? -1 : 0;
        }

        int poll_ms = 250;
        if (timeout_ms > 0) {
            now = marrow_monotonic_ms();
            int64_t rem = deadline_ms - now;
            if (now >= s->idle_deadline_ms) {
                s->curl_code = (int32_t)CURLE_OPERATION_TIMEDOUT;
                s->has_error = true;
                snprintf(s->errbuf, sizeof(s->errbuf), "stream read timed out");
                return -1;
            }
            if (rem <= 0) return -2;
            if (rem < poll_ms) {
                poll_ms = (int)rem;
            }
        }

        int numfds = 0;
        mc = curl_multi_poll(s->multi, NULL, 0, poll_ms, &numfds);
        if (mc != CURLM_OK) {
            s->curl_code = (int32_t)CURLE_RECV_ERROR;
            s->has_error = true;
            s->transfer_done = true;
            snprintf(s->errbuf, sizeof(s->errbuf), "curl_multi_poll: %s", curl_multi_strerror(mc));
            return -1;
        }
    }
}

void marrow_tls_stream_close(uint64_t handle) {
    if (handle == 0) {
        return;
    }
    marrow_tls_stream_t *s = (marrow_tls_stream_t *)(uintptr_t)handle;
    if (s->multi != NULL && s->easy != NULL) {
        (void)curl_multi_remove_handle(s->multi, s->easy);
    }
    if (s->easy != NULL) {
        curl_easy_cleanup(s->easy);
    }
    if (s->multi != NULL) {
        curl_multi_cleanup(s->multi);
    }
    if (s->req_headers != NULL) {
        curl_slist_free_all(s->req_headers);
    }
    marrow_header_state_free(&s->hdr);
    marrow_buf_free(&s->pending);
    free(s);
}
