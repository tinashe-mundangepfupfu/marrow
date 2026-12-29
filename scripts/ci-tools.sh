#!/usr/bin/env bash
# Install pinned tools on a disposable Linux AMD64 runner and add them to the PATH of later steps.
#   scripts/ci-tools.sh blood|kind|helm|cosign ...
# The only place with these versions and digests, except the Dockerfile, which pins Blood itself.
set -euo pipefail
tools=$(mktemp -d "$RUNNER_TEMP/tools.XXXXXXXX")
fetch() {
    curl --proto '=https' --proto-redir '=https' --retry 3 -fsSL "$1" -o "$tools/$2"
    printf '%s  %s\n' "$3" "$tools/$2" | sha256sum --check
}
for tool in "$@"; do
    case $tool in
        blood)
            fetch https://github.com/anomalyco/blood/releases/download/v0.0.26/blood-0.0.26-linux-x86_64.tar.gz \
                blood.tar.gz 48d8559540831112ae35d5699db990eec5176566eee8e3ac29505fd34e62c1e6
            tar -xzf "$tools/blood.tar.gz" -C "$tools"
            "$tools/blood" --version ;;
        helm)
            fetch https://get.helm.sh/helm-v4.3.3-linux-amd64.tar.gz \
                helm.tar.gz 6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656
            tar -xzf "$tools/helm.tar.gz" -C "$tools" --strip-components=1 linux-amd64/helm ;;
        kind)
            fetch https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64 \
                kind aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
            chmod +x "$tools/kind" ;;
        cosign)
            fetch https://github.com/sigstore/cosign/releases/download/v3.1.7/cosign-linux-amd64 \
                cosign 51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe
            chmod +x "$tools/cosign" ;;
        *) echo "unknown tool $tool" >&2; exit 2 ;;
    esac
done
echo "$tools" >> "$GITHUB_PATH"
