FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
RUN sed 's/^Types: deb$/Types: deb-src/' /etc/apt/sources.list.d/debian.sources > /etc/apt/sources.list.d/sources-only.sources \
    && apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates clang curl dpkg-dev git libc6-dev libcurl4-openssl-dev libnghttp2-dev libssl-dev make
ARG TARGETARCH
RUN set -eu; case "$TARGETARCH" in \
    amd64) arch=x86_64; digest=6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b ;; \
    arm64) arch=arm64; digest=657610f36a2c0b04148a651f2f1308f58ef304e11f2991a4b7e0ad2207db1bce ;; \
    *) exit 1 ;; esac; \
    curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' "https://github.com/anomalyco/blood/releases/download/v0.0.28/blood-0.0.28-linux-$arch.tar.gz" -o /tmp/blood.tar.gz; \
    echo "$digest  /tmp/blood.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/blood.tar.gz -C /usr/local/bin

# Debian's libcurl also speaks LDAP, SSH, FTP and more, and loads 25 more libraries for that. This builds
# the same source, with Debian's security fixes, for HTTP and HTTPS only.
RUN <<'EOF'
set -eu
mkdir /tmp/curl && cd /tmp/curl
apt-get source "curl=$(dpkg-query -W -f='${source:Version}' libcurl4-openssl-dev)"
cd curl-*/
export DEB_BUILD_MAINT_OPTIONS=hardening=+all
eval "$(dpkg-buildflags --export=sh)"
./configure --quiet --disable-static --enable-versioned-symbols --with-openssl --with-nghttp2 \
    --with-ca-bundle=/etc/ssl/certs/ca-certificates.crt --without-ca-path \
    --without-brotli --without-gssapi --without-libidn2 --without-libpsl --without-librtmp --without-libssh2 \
    --without-zlib --without-zstd --disable-dict --disable-docs --disable-file --disable-ftp --disable-gopher \
    --disable-imap --disable-ldap --disable-ldaps --disable-manual --disable-mqtt --disable-pop3 --disable-rtsp \
    --disable-smb --disable-smtp --disable-telnet --disable-tftp
make --silent -C lib -j "$(nproc)"
installed=$(readlink -f "/usr/lib/$(dpkg-architecture -q DEB_HOST_MULTIARCH)/libcurl.so.4")
strip -o "$installed" "lib/.libs/$(basename "$installed")"
EOF

# Copies programs to /out with everything they need: the libraries they load, the public CAs, and for
# each library Debian's package record and licence. Security scanners read the records.
COPY <<'EOF' /usr/local/bin/collect
#!/bin/sh
set -eu
mkdir -p /out/etc/ssl/certs /out/var/lib/dpkg/status.d
cp "$@" /out/
cp -L /etc/os-release /out/etc/
cp /etc/ssl/certs/ca-certificates.crt /out/etc/ssl/certs/
loaded=
for program in "$@"; do
    # A static program loads nothing, and ldd calls that an error.
    loaded="$loaded$(ldd "$program" 2>&1 || true)
"
done
case "$loaded" in *"not found"*) echo "$loaded" >&2; exit 1 ;; esac
system=/lib/$(dpkg-architecture -q DEB_HOST_MULTIARCH)
packages=ca-certificates
for library in $(echo "$loaded" | sed -nE 's/^[[:space:]]+([^ ]+ => )?(\/[^ ]+) \(.*/\2/p' | sort -u); do
    file=$(readlink -f "$library")
    if owner=$(dpkg -S "$file" 2>/dev/null); then
        install -D "$file" "/out$library"
        packages="$packages ${owner%%:*}"
    else
        # A library of your own. Without ld.so.cache, only the folder of the system is searched.
        install -D "$file" "/out$system/$(basename "$library")"
    fi
done
for package in $packages; do
    dpkg-query -s "$package" > "/out/var/lib/dpkg/status.d/$package"
    install -D -m 644 "/usr/share/doc/$package/copyright" "/out/usr/share/doc/$package/copyright"
done
EOF

WORKDIR /src
COPY . .
ENV GIT_ALLOW_PROTOCOL=https GIT_TERMINAL_PROMPT=0
RUN cp package.lock /tmp/locked
RUN blood pkg fetch
RUN cmp /tmp/locked package.lock
RUN blood build examples.cronjob.manager.main -o /manager
RUN blood build examples.cronjob.webhook_server.main -o /webhook
RUN sh /usr/local/bin/collect /manager /webhook

# No shell and no package manager. To look into a running Pod, use kubectl debug.
FROM scratch
LABEL org.opencontainers.image.source="https://github.com/tinashe-mundangepfupfu/marrow"
# /manager, and /webhook, the admission webhook server. Run that as its own Deployment with command ["/webhook"].
COPY --from=build /out /
USER 65532:65532
ENTRYPOINT ["/manager"]
CMD ["--ffi-tls"]
