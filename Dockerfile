FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS base
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libcurl4t64 libssl3t64 && rm -rf /var/lib/apt/lists/*

FROM base AS build
RUN apt-get update && apt-get install -y --no-install-recommends clang git curl libcurl4-openssl-dev libssl-dev libc6-dev
ARG TARGETARCH
RUN set -eu; case "$TARGETARCH" in \
    amd64) arch=x86_64; digest=6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b ;; \
    arm64) arch=arm64; digest=657610f36a2c0b04148a651f2f1308f58ef304e11f2991a4b7e0ad2207db1bce ;; \
    *) exit 1 ;; esac; \
    curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' "https://github.com/anomalyco/blood/releases/download/v0.0.28/blood-0.0.28-linux-$arch.tar.gz" -o /tmp/blood.tar.gz; \
    echo "$digest  /tmp/blood.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/blood.tar.gz -C /usr/local/bin
WORKDIR /src
COPY . .
ENV GIT_ALLOW_PROTOCOL=https GIT_TERMINAL_PROMPT=0
RUN cp package.lock /tmp/locked
RUN blood pkg fetch
RUN cmp /tmp/locked package.lock
RUN blood build examples.cronjob.manager.main -o /manager
RUN blood build examples.cronjob.webhook_server.main -o /webhook

FROM base
LABEL org.opencontainers.image.source="https://github.com/tinashe-mundangepfupfu/marrow"
COPY --from=build /manager /manager
# The admission webhook server. Run it as its own Deployment with command ["/webhook"].
COPY --from=build /webhook /webhook
USER 65532:65532
ENTRYPOINT ["/manager"]
CMD ["--ffi-tls"]
