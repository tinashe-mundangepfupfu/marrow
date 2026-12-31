#!/usr/bin/env bash
# Check that every place that downloads Blood uses the version and the digests of one release, each
# digest for its own architecture.
set -euo pipefail
cd "$(dirname "$0")/.."
die() { echo "$*" >&2; exit 1; }
# Lines without comments, so that a comment satisfies nothing.
code() { sed -E 's@^[[:space:]]*(#|//).*@@' "$1"; }
# Not grep -q: it stops reading early, and pipefail then reports the broken pipe as a failure.
has_line() { code "$1" | grep -Fx "$2" >/dev/null; }
version=$(code workspace.blood | sed -nE 's/^[[:space:]]*toolchain:[[:space:]]*"([^"]*)".*/\1/p')
[[ "$version" =~ ^[0-9]+[.][0-9]+[.][0-9]+$ ]] || die "workspace.blood needs exactly one toolchain pin, found: '$version'"
has_line cmd/marrow/project.blood "priv const DEFAULT_TOOLCHAIN: str = \"$version\"" ||
    die "marrow init does not pin Blood $version"

digest() { # architecture: its digest in the Dockerfile
    code Dockerfile | sed -nE "s/^[[:space:]]*$1\\) arch=$2; digest=([0-9a-f]{64}) ;;.*/\\1/p"
}
amd64=$(digest amd64 x86_64) arm64=$(digest arm64 arm64)
[[ "$amd64" =~ ^[0-9a-f]{64}$ && "$arm64" =~ ^[0-9a-f]{64}$ && "$amd64" != "$arm64" ]] ||
    die "Dockerfile needs one Blood digest for each architecture"

release="https://github.com/anomalyco/blood/releases/download/v$version/blood-$version-linux-"
for file in Dockerfile scripts/ci-tools.sh; do
    [[ "$(code "$file" | grep -oE 'https://[^" ]*blood[^" ]*' | sed 's/\$.*//')" == "$release" ]] ||
        die "$file has to download Blood once, from $release"
done
# In this order after the download: AMD64, then ARM64.
[[ "$(code scripts/ci-tools.sh | grep -F -A2 "$release" | grep -oE '[0-9a-f]{64}' | tr '\n' ' ')" == "$amd64 $arm64 " ]] ||
    die "scripts/ci-tools.sh and the Dockerfile disagree about the digests"
for pin in "AMD64_DIGEST: str = \"$amd64\"" "ARM64_DIGEST: str = \"$arm64\""; do
    has_line cmd/marrow/programs.blood "priv const $pin" || die "cmd/marrow/programs.blood lacks: $pin"
done
echo "The Dockerfile, CI and marrow init use Blood $version with the same digests"
