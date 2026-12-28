FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS base
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libcurl4t64 && rm -rf /var/lib/apt/lists/*

FROM base AS build
RUN apt-get update && apt-get install -y --no-install-recommends clang git curl libcurl4-openssl-dev libc6-dev
ARG TARGETARCH
RUN set -eu; case "$TARGETARCH" in \
    amd64) arch=x86_64; digest=22bc7b4896607dfc0d69dab91db54416b94367b81646e77d12054f682866ec9a ;; \
    arm64) arch=arm64; digest=d91624e00ac7560d213b17b6e0e44bd147710971a15a4fbd6985bf6efb506d7e ;; \
    *) exit 1 ;; esac; \
    curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' "https://github.com/anomalyco/blood/releases/download/v0.0.23/blood-0.0.23-linux-$arch.tar.gz" -o /tmp/blood.tar.gz; \
    echo "$digest  /tmp/blood.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/blood.tar.gz -C /usr/local/bin
WORKDIR /src
COPY . .
ENV GIT_ALLOW_PROTOCOL=https GIT_TERMINAL_PROMPT=0
RUN cp package.lock /tmp/locked
RUN blood pkg fetch
RUN cmp /tmp/locked package.lock
RUN blood build examples.cronjob.manager.main -o /manager

FROM base
LABEL org.opencontainers.image.source="https://github.com/tinashe-mundangepfupfu/marrow"
COPY --from=build /manager /manager
USER 65532:65532
ENTRYPOINT ["/manager"]
CMD ["--ffi-tls"]
