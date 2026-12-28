#!/usr/bin/env bash
# Called only by the gated release job. CI never needs publishing credentials.
set -euo pipefail

[[ "$GITHUB_REPOSITORY" == tinashe-mundangepfupfu/marrow ]]
[[ "$GITHUB_REF" =~ ^refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ "$GITHUB_REF" == "refs/tags/$GITHUB_REF_NAME" ]]
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]]
[[ "$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq .object.sha)" == "$GITHUB_SHA" ]]
version=${GITHUB_REF_NAME#v}
registry=ghcr.io/tinashe-mundangepfupfu
image="$registry/marrow-cronjob"
chart="$registry/charts/marrow-cronjob"
archive="marrow-cronjob-$version.tgz"
identity="https://github.com/$GITHUB_REPOSITORY/.github/workflows/release.yml@$GITHUB_REF"
issuer=https://token.actions.githubusercontent.com
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Keep registry credentials out of the Docker build context and detached assets.
printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
export HELM_REGISTRY_CONFIG="$tmp/helm.json"
printf '%s' "$GH_TOKEN" | helm registry login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
docker buildx build --push --platform linux/amd64,linux/arm64 \
    --provenance=mode=max \
    --attest type=sbom,generator=docker/buildkit-syft-scanner@sha256:a190379321cf51fba8c284a1834555b55e7bf58d577d574db23370461defc430 \
    --tag "$image:$version" --metadata-file "$tmp/build.json" \
    --label "org.opencontainers.image.revision=$GITHUB_SHA" .
digest=$(jq -er '."containerimage.digest"' "$tmp/build.json")
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
ref="$image@$digest"
docker buildx imagetools inspect --raw "$ref" | jq -e '
    [.manifests[].platform | select(.os=="linux") | .architecture] | sort == ["amd64","arm64"]'

# Only the immutable build digest goes into the installer.
make bundle IMG="$ref"
helm package charts/marrow-cronjob --version "$version" --app-version "$version" --destination dist
helm template marrow "dist/$archive" --namespace marrow-system --include-crds > "$tmp/render.yaml"
grep -Fq "$image:$version" "$tmp/render.yaml"
helm push "dist/$archive" "oci://$registry/charts" 2>&1 | tee "$tmp/push.log"
chart_digest=$(awk '$1 == "Digest:" {print $2}' "$tmp/push.log")
[[ "$chart_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
chart_ref="$chart@$chart_digest"

for artifact in "$ref" "$chart_ref"; do
    cosign sign --yes "$artifact"
    cosign verify --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" "$artifact"
done

(
    cd dist
    printf '%s\n' "$ref" "$chart_ref" > oci-digests.txt
    sha256sum install.yaml "$archive" oci-digests.txt > SHA256SUMS
    cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json SHA256SUMS
    cosign verify-blob --bundle SHA256SUMS.sigstore.json --certificate-identity "$identity" \
        --certificate-oidc-issuer "$issuer" SHA256SUMS
    gh release create "$GITHUB_REF_NAME" --verify-tag --draft --generate-notes \
        --title "Marrow $GITHUB_REF_NAME" \
        install.yaml "$archive" oci-digests.txt SHA256SUMS SHA256SUMS.sigstore.json
)
