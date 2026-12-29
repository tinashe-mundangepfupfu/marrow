#!/usr/bin/env bash
# Called only by the gated release job. CI never needs publishing credentials.
# Nothing gets a version in the registry before the exact image has passed the kind tests:
#   push by digest -> sign -> test -> tag the image -> push and sign the chart -> draft pre-release
# A failed run can be repeated until the draft exists. It tests a new image and moves the version to it.
set -euo pipefail

[[ "$GITHUB_REPOSITORY" == tinashe-mundangepfupfu/marrow ]]
[[ "$RELEASE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ "$GITHUB_EVENT_NAME" == push && "$GITHUB_REF" == "refs/tags/$RELEASE_TAG" ]]
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]]
[[ "$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq .object.sha)" == "$GITHUB_SHA" ]]
# Do not replace versioned OCI artifacts after a draft or release exists.
gh api --paginate "repos/$GITHUB_REPOSITORY/releases?per_page=100" --jq '.[].tag_name' |
    awk -v tag="$RELEASE_TAG" '$0 == tag { found=1 } END { exit found+0 }'
version=${RELEASE_TAG#v}
notes="$PWD/docs/releases/$RELEASE_TAG.md"
test -s "$notes"
# The tag, the program and the chart must name the same version.
[[ "$(bin/manager --version)" == "$version" ]]
grep -Fxq "version: $version" charts/marrow-cronjob/Chart.yaml
grep -Fxq "appVersion: \"$version\"" charts/marrow-cronjob/Chart.yaml
registry=ghcr.io/tinashe-mundangepfupfu
image="$registry/marrow-cronjob"
chart="$registry/charts/marrow-cronjob"
archive="marrow-cronjob-$version.tgz"
identity="https://github.com/$GITHUB_REPOSITORY/.github/workflows/release.yml@$GITHUB_REF"
issuer=https://token.actions.githubusercontent.com
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

sign() {
    cosign sign --yes "$1"
    cosign verify --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" "$1"
}

# Keep registry credentials out of the Docker build context and detached assets.
printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
export HELM_REGISTRY_CONFIG="$tmp/helm.json"
printf '%s' "$GH_TOKEN" | helm registry login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
docker buildx build --platform linux/amd64 \
    --provenance=mode=max \
    --attest type=sbom,generator=docker/buildkit-syft-scanner@sha256:a190379321cf51fba8c284a1834555b55e7bf58d577d574db23370461defc430 \
    --output "type=image,name=$image,push=true,push-by-digest=true,name-canonical=true" \
    --metadata-file "$tmp/build.json" \
    --label "org.opencontainers.image.revision=$GITHUB_SHA" .
digest=$(jq -er '."containerimage.digest"' "$tmp/build.json")
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
ref="$image@$digest"
docker buildx imagetools inspect --raw "$ref" | jq -e '
    [.manifests[].platform | select(.os=="linux") | .architecture] | sort == ["amd64"]'
sign "$ref"

helm package charts/marrow-cronjob --version "$version" --app-version "$version" --destination dist
helm template marrow "dist/$archive" --namespace marrow-system --include-crds > "$tmp/render.yaml"
grep -Fq "$image:$version" "$tmp/render.yaml"

# Test the bytes that came back from the registry. The version tag exists only on this runner,
# because kind cannot load an image by digest. The tests get no publishing token.
docker pull --platform linux/amd64 "$ref"
docker tag "$ref" "$image:$version"
for program in manager webhook; do
    [[ "$(docker run --rm --network none --entrypoint "/$program" "$ref" --version)" == "$version" ]]
done
make bundle IMG="$image:$version"
env -u GH_TOKEN IMG="$image:$version" RELEASE_CHART="$PWD/dist/$archive" bash scripts/e2e-kind.sh all

docker buildx imagetools create --tag "$image:$version" "$ref"
[[ "$(docker buildx imagetools inspect "$image:$version" --format '{{json .Manifest}}' | jq -er .digest)" == "$digest" ]]

helm push "dist/$archive" "oci://$registry/charts" 2>&1 | tee "$tmp/push.log"
chart_digest=$(awk '$1 == "Digest:" {print $2}' "$tmp/push.log")
[[ "$chart_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
chart_ref="$chart@$chart_digest"
sign "$chart_ref"
# Users pull the chart by version, so that must give the tested file.
helm pull "oci://$chart" --version "$version" --destination "$tmp" 2>&1 | tee "$tmp/pull.log"
grep -Fq "$chart_digest" "$tmp/pull.log"
cmp "$tmp/$archive" "dist/$archive"

# Only the immutable build digest goes into the published manifests.
make bundle IMG="$ref"
(
    cd dist
    printf '%s\n' "$ref" "$chart_ref" > oci-digests.txt
    sha256sum install.yaml webhook.yaml "$archive" oci-digests.txt > SHA256SUMS
    cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json SHA256SUMS
    cosign verify-blob --bundle SHA256SUMS.sigstore.json --certificate-identity "$identity" \
        --certificate-oidc-issuer "$issuer" SHA256SUMS
    gh release create "$RELEASE_TAG" --verify-tag --draft --prerelease --notes-file "$notes" \
        --title "Marrow $RELEASE_TAG" \
        install.yaml webhook.yaml "$archive" oci-digests.txt SHA256SUMS SHA256SUMS.sigstore.json
)
