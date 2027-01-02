#!/usr/bin/env bash
# Install pinned tools on a disposable Linux runner (AMD64 or ARM64) and add them to the PATH of later steps.
#   scripts/ci-tools.sh blood|kind|helm|cosign|cert-manager ...
# The only place with these versions and digests, except the Dockerfile, which pins Blood itself.
# The digests are the ones that each project publishes with its release: AMD64 first, then ARM64.
set -euo pipefail
case $(uname -m) in
    x86_64) arch=amd64 blood_arch=x86_64 ;;
    aarch64|arm64) arch=arm64 blood_arch=arm64 ;;
    *) echo "no pinned tools for $(uname -m)" >&2; exit 1 ;;
esac
tools=$(mktemp -d "$RUNNER_TEMP/tools.XXXXXXXX")
fetch() { # file, URL, AMD64 digest, ARM64 digest
    curl --proto '=https' --proto-redir '=https' --retry 3 -fsSL "$2" -o "$tools/$1"
    if [[ $arch == amd64 ]]; then digest=$3; else digest=$4; fi
    printf '%s  %s\n' "$digest" "$tools/$1" | sha256sum -c -
}
for tool in "$@"; do
    case $tool in
        blood)
            fetch blood.tar.gz "https://github.com/anomalyco/blood/releases/download/v0.0.30/blood-0.0.30-linux-$blood_arch.tar.gz" \
                634709a5df3dcea0b6922ad6d48c426cfe92987f1457c4a13e678ab4915cf1ab \
                db755c912a1de54152ba1cb7bebcc0cf7266356416df4f29e650df3bae96a387
            tar -xzf "$tools/blood.tar.gz" -C "$tools"
            "$tools/blood" --version ;;
        helm)
            fetch helm.tar.gz "https://get.helm.sh/helm-v4.3.3-linux-$arch.tar.gz" \
                6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656 \
                4df87b2eb63600185b960efb3eb16524e4cc50a0165555943639fae4ca462637
            tar -xzf "$tools/helm.tar.gz" -C "$tools" --strip-components=1 "linux-$arch/helm" ;;
        kind)
            fetch kind "https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-$arch" \
                aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d \
                20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2
            chmod +x "$tools/kind" ;;
        cosign)
            fetch cosign "https://github.com/sigstore/cosign/releases/download/v3.1.7/cosign-linux-$arch" \
                51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe \
                c84ae4e7cf6e53144927a255cc74f160d737d916332d2e78eec681ec33b90977
            chmod +x "$tools/cosign" ;;
        cert-manager)
            # One file for every architecture. It names its images by version, without a digest.
            digest=31988d40b809e2a07393c3fbcb954601bc262fb50e2c6bfb394f8acf57a348fd
            fetch cert-manager.yaml "https://github.com/cert-manager/cert-manager/releases/download/v1.22.0/cert-manager.yaml" \
                "$digest" "$digest"
            echo "CERT_MANAGER=$tools/cert-manager.yaml" >> "$GITHUB_ENV" ;;
        *) echo "unknown tool $tool" >&2; exit 2 ;;
    esac
done
echo "$tools" >> "$GITHUB_PATH"
