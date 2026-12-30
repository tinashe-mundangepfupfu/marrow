#!/usr/bin/env bash
# Test the HTTPS webhook server in Linux containers. Certificates are generated inside them.
#   scripts/test-webhook-tls.sh [plain|asan|ubsan|tsan|image|all]   (default: all, about 20 minutes)
# plain, asan, ubsan, tsan  build the binary that way and run pkg/webhook_tls/c/test_webhook.py
# image                     run /webhook from the release image as PID 1, unprivileged, with 512 MiB,
#                           attack its memory, and stop it
set -euo pipefail
cd "$(dirname "$0")/.."
modes=("${1:-all}")
case ${modes[0]} in
    all) modes=(plain asan ubsan tsan image) ;;
    plain|asan|ubsan|tsan|image) ;;
    *) echo "usage: scripts/test-webhook-tls.sh [plain|asan|ubsan|tsan|image|all]" >&2; exit 2 ;;
esac

tag="marrow-webhook-test:$$-$RANDOM"
name="marrow-webhook-test-$$-$RANDOM"
certs=$(mktemp -d)
cleanup() {
    rc=$?
    trap - EXIT
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker image rm "$tag" "$tag-tools" "$tag-tsan" "$tag-release" >/dev/null 2>&1 || true
    rm -rf "$certs"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker build --quiet --target build -t "$tag" . >/dev/null
docker build --quiet -t "$tag-tools" - >/dev/null <<EOF
FROM $tag
RUN apt-get update && apt-get install -y --no-install-recommends python3 libclang-rt-19-dev llvm-19
EOF

# TSan cannot see the atomics of the stock libcrypto and then reports its lock-free tables as races
# (memcmp in crypto/hashtable). Instrumenting the same Debian source removes those reports without a
# suppression, and also covers the OpenSSL objects that marrow_whtls.c shares between threads.
build_tsan_openssl() {
    docker build --quiet -t "$tag-tsan" - >/dev/null <<EOF
FROM $tag-tools
RUN sed 's/^Types: deb$/Types: deb-src/' /etc/apt/sources.list.d/debian.sources \\
        > /etc/apt/sources.list.d/sources-only.sources \\
    && apt-get update && apt-get install -y --no-install-recommends make perl dpkg-dev \\
    && mkdir /openssl /openssl-tsan && cd /openssl && apt-get source openssl && cd openssl-3* \\
    && CC=clang ./Configure "linux-\$(uname -m)" shared no-tests no-docs no-apps no-asm \\
        -O1 -g -fno-omit-frame-pointer -fsanitize=thread >/dev/null \\
    && make -j4 build_libs >/dev/null && cp libssl.so.3 libcrypto.so.3 /openssl-tsan/
EOF
}

run_suite() {
    image="$tag-tools"
    if [ "$1" = tsan ]; then build_tsan_openssl; image="$tag-tsan"; fi
    docker run --rm --name "$name" -i -v "$PWD/pkg/webhook_tls/c/test_webhook.py:/test_webhook.py:ro" \
        -v "$PWD/pkg/webhook_tls/c/key_update_flood.c:/key_update_flood.c:ro" \
        "$image" bash -euo pipefail -s "$1" <<'EOF'
mode=$1
# The source has to stay free of warnings under stricter flags than the package manifest allows.
# Thread-safety warnings are errors. Clang's precise mode rejects a lock of s->mu for a field
# guarded by the same mutex through c->server, so that one diagnostic stays off.
thread_flags=(-Wthread-safety -Wno-thread-safety-precise)
clang -std=c11 -O2 -D_FORTIFY_SOURCE=2 -Wall -Wextra -Wshadow -Wconversion -Wno-sign-conversion -Werror \
    "${thread_flags[@]}" -c pkg/webhook_tls/c/marrow_whtls.c -o /dev/null
python3 - <<'PY'
from pathlib import Path
text = Path("pkg/webhook_tls/c/marrow_whtls.c").read_text()
old = """    mu_lock(&s->mu);
    SSL_CTX *old = s->ctx;
    s->ctx = fresh;
    mu_unlock(&s->mu);
"""
if old not in text:
    raise SystemExit("the reload path no longer takes the lock the planted check removes")
Path("/tmp/planted_whtls.c").write_text(text.replace(old, """    SSL_CTX *old = s->ctx;
    s->ctx = fresh;
""", 1))
PY
if clang -std=c11 -O2 -Wall -Wextra -Werror "${thread_flags[@]}" -c /tmp/planted_whtls.c -o /dev/null; then
    echo "a missing lock planted in marrow_whtls.c did not fail the build" >&2
    exit 1
fi
clang -Wall -Wextra -Werror -O2 /key_update_flood.c -lssl -lcrypto -o /key_update_flood
flags=()
[ "$mode" = plain ] || flags=("--$mode" --symbols)
# Blood renames files inside its cache, which overlayfs refuses across image layers.
mkdir /cache && cp -a "${XDG_CACHE_HOME:-$HOME/.cache}/blood" /cache/blood && rm -rf /cache/blood/v1/ws
export XDG_CACHE_HOME=/cache
blood build examples.cronjob.webhook_server.main "${flags[@]}" -o /webhook-test
if [ "$mode" = tsan ]; then
    # Only for the server: Python cannot load an instrumented library.
    mv /webhook-test /webhook-real
    printf '#!/bin/sh\nLD_LIBRARY_PATH=/openssl-tsan exec /webhook-real "$@"\n' > /webhook-test
    chmod +x /webhook-test
    LD_LIBRARY_PATH=/openssl-tsan ldd /webhook-real | grep -F /openssl-tsan/libcrypto.so.3
fi
# No suppressions: every finding fails the run.
export PATH="$PATH:/usr/lib/llvm-19/bin"
export ASAN_OPTIONS=detect_leaks=1:detect_stack_use_after_return=1
export UBSAN_OPTIONS=print_stacktrace=1 TSAN_OPTIONS="second_deadlock_stack=1 atexit_sleep_ms=0"
python3 -I -W ignore /test_webhook.py /webhook-test "$mode"
EOF
}

run_image() {
    docker build --quiet -t "$tag-release" . >/dev/null
    test "$(docker image inspect "$tag-release" --format '{{json .Config.Entrypoint}} {{.Config.User}}')" = \
        '["/manager"] 65532:65532'
    chmod 755 "$certs"
    docker run --rm -i -v "$certs:/out" "$tag-tools" sh -eu <<'EOF'
openssl req -x509 -newkey rsa:2048 -noenc -keyout /out/tls.key -out /out/tls.crt -days 2 \
    -subj /CN=localhost -addext subjectAltName=DNS:localhost 2>/dev/null
chmod 644 /out/tls.key
EOF
    docker run -d --name "$name" --memory 512m --memory-swap 512m --read-only --cap-drop ALL --security-opt no-new-privileges \
        -v "$certs:/tls:ro" --entrypoint /webhook "$tag-release" >/dev/null
    # curl lives in the build image, so probe from there through the shared network namespace.
    docker run --rm --network "container:$name" -v "$certs:/tls:ro" "$tag-tools" \
        curl -fsS --retry 10 --retry-all-errors --retry-delay 1 http://localhost:8081/healthz
    docker run --rm --network "container:$name" -v "$certs:/tls:ro" \
        -v "$PWD/pkg/webhook_tls/c/test_webhook.py:/test_webhook.py:ro" "$tag-tools" \
        python3 -I /test_webhook.py --attack 9443 /tls/tls.crt
    [ "$(docker inspect "$name" --format '{{.State.Running}} {{.State.OOMKilled}}')" = "true false" ] ||
        { docker logs "$name" >&2; echo "image: killed by the memory attack" >&2; exit 1; }
    docker kill --signal TERM "$name" >/dev/null
    code=$(perl -e 'alarm 7; exec @ARGV' docker wait "$name") || { echo "image: still running 7 s after SIGTERM" >&2; exit 1; }
    [ "$code" = 0 ] || { docker logs "$name" >&2; echo "image: exit code $code" >&2; exit 1; }
    docker rm "$name" >/dev/null
    echo "image: serves as PID 1 and user 65532 within 512 MiB, exits 0 on SIGTERM"
}

for mode in "${modes[@]}"; do
    echo "== $mode"
    if [ "$mode" = image ]; then run_image; else run_suite "$mode"; fi
done
echo "webhook HTTPS tests passed: ${modes[*]}"
