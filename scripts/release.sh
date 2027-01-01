#!/usr/bin/env bash
# The steps of release.yml. Nothing gets a version in the registry before these exact images passed
# the kind tests, each on a machine of its own architecture.
#   build    once per architecture: push the image by digest only, and hand on the digest
#   test     once per architecture, without a token: pull that digest and run the kind tests with it
#   publish  once: compare the built and the tested digests, join them in one index, push it by digest,
#            sign, then tag the image, push and sign the chart, and draft the pre-release
# A failed run can be repeated until the draft exists. "Re-run all jobs" builds and tests new images,
# "Re-run failed jobs" keeps the digests that already passed.
set -euo pipefail

step=${1:-}
[[ "$step" == build || "$step" == test || "$step" == publish ]]
case $(uname -m) in
    x86_64) arch=amd64 ;;
    aarch64 | arm64) arch=arm64 ;;
    *) exit 1 ;;
esac
[[ "$GITHUB_REPOSITORY" == tinashe-mundangepfupfu/marrow ]]
[[ "$RELEASE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ "$GITHUB_EVENT_NAME" == push && "$GITHUB_REF" == "refs/tags/$RELEASE_TAG" ]]
[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]]
version=${RELEASE_TAG#v}
notes="$PWD/docs/releases/$RELEASE_TAG.md"
test -s "$notes"
# The tag and the chart must name the same version. The test step asks the programs for theirs.
grep -Fxq "version: $version" charts/marrow-cronjob/Chart.yaml
grep -Fxq "appVersion: \"$version\"" charts/marrow-cronjob/Chart.yaml
registry=ghcr.io/tinashe-mundangepfupfu
image="$registry/marrow-cronjob"
chart="$registry/charts/marrow-cronjob"
archive="marrow-cronjob-$version.tgz"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

sha256() { sha256sum | cut -d' ' -f1; }

may_publish() {
    [[ "$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq .object.sha)" == "$GITHUB_SHA" ]]
    # Do not replace versioned OCI artifacts after a draft or release exists. GitHub shows drafts only
    # to a token that may write releases, so the build step sees published releases and publish sees both.
    gh api --paginate "repos/$GITHUB_REPOSITORY/releases?per_page=100" --jq '.[].tag_name' |
        awk -v tag="$RELEASE_TAG" '$0 == tag { found=1 } END { exit found+0 }'
}

login() {
    # Keep registry credentials out of the Docker build context and detached assets.
    printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
}

# Fails unless the registry returns, for this digest, one image of the architecture and one attestation
# of exactly that image with an SBOM and provenance. Sets image_digest, which is the image alone.
check_image() { # architecture, digest, file for the manifest list
    docker buildx imagetools inspect --raw "$image@$2" > "$3"
    [[ "sha256:$(sha256 < "$3")" == "$2" ]]
    image_digest=$(jq -er --arg arch "$1" '
        [.manifests[] | select(.platform.os == "linux")] as $images | (.manifests - $images) as $proofs
        | $images[0].digest
        | select([$images[].platform.architecture] == [$arch]
            and [$proofs[].annotations["vnd.docker.reference.digest"]] == [.])' "$3")
    proof=$(jq -er --arg image "$image_digest" '.manifests[] | select(.digest != $image) | .digest' "$3")
    docker buildx imagetools inspect --raw "$image@$proof" | jq -e '
        [.layers[].annotations["in-toto.io/predicate-type"]]
        | any(startswith("https://spdx.dev/")) and any(startswith("https://slsa.dev/provenance/"))'
}

# Every job packs the chart itself. With the commit time in the archive the content is the same bytes
# everywhere. chart_sum leaves out the compression, which could differ between architectures.
pack_chart() {
    SOURCE_DATE_EPOCH=$(git log -1 --format=%ct)
    export SOURCE_DATE_EPOCH
    helm package charts/marrow-cronjob --version "$version" --app-version "$version" --destination dist
    chart_sum=$(gzip -dc "dist/$archive" | sha256)
}

build() {
    may_publish
    login
    docker buildx build --platform "linux/$arch" \
        --provenance=mode=max \
        --attest type=sbom,generator=docker/buildkit-syft-scanner@sha256:a190379321cf51fba8c284a1834555b55e7bf58d577d574db23370461defc430 \
        --output "type=image,name=$image,push=true,push-by-digest=true,name-canonical=true" \
        --metadata-file "$tmp/build.json" \
        --label "org.opencontainers.image.revision=$GITHUB_SHA" .
    digest=$(jq -er '."containerimage.digest"' "$tmp/build.json")
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
    check_image "$arch" "$digest" "$tmp/$arch.json"
    echo "digest=$digest" >> "$GITHUB_OUTPUT"
}

run_tests() {
    # This job runs the new programs, so it must not hold anything that can publish.
    [[ -z "${GH_TOKEN:-}" ]]
    [[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
    # Test the bytes that came back from the registry. The version tag exists only on this runner,
    # because kind cannot load an image by digest.
    docker pull --platform "linux/$arch" "$image@$DIGEST"
    docker tag "$image@$DIGEST" "$image:$version"
    for program in manager webhook; do
        [[ "$(docker run --rm --network none --entrypoint "/$program" "$image@$DIGEST" --version)" == "$version" ]]
    done
    pack_chart
    helm template marrow "dist/$archive" --namespace marrow-system --include-crds > "$tmp/render.yaml"
    grep -Fq "$image:$version" "$tmp/render.yaml"
    IMG="$image:$version" scripts/bundle.sh
    IMG="$image:$version" RELEASE_CHART="$PWD/dist/$archive" bash scripts/e2e-kind.sh all
    printf 'tested=%s\nchart=%s\n' "$DIGEST" "$chart_sum" >> "$GITHUB_OUTPUT"
}

# An output of a job that this one needs. Fails when the job is missing or did not succeed.
output() { # job, name
    jq -er --arg job "$1" --arg name "$2" \
        '.[$job] | select(.result == "success") | .outputs[$name] | select(. != "")' <<< "$NEEDS"
}

sign() {
    cosign sign --yes "$1"
    cosign verify --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" "$1"
}

publish() {
    may_publish
    identity="https://github.com/$GITHUB_REPOSITORY/.github/workflows/release.yml@$GITHUB_REF"
    issuer=https://token.actions.githubusercontent.com

    # Both architectures passed, with the digest that was built and with the chart packed here.
    pack_chart
    refs=() images=()
    for arch in amd64 arm64; do
        digest=$(output "build-$arch" digest)
        [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
        [[ "$(output "test-$arch" tested)" == "$digest" ]]
        [[ "$(output "test-$arch" chart)" == "$chart_sum" ]]
        refs+=("$image@$digest")
    done

    login
    export HELM_REGISTRY_CONFIG="$tmp/helm.json"
    printf '%s' "$GH_TOKEN" | helm registry login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
    for arch in amd64 arm64; do
        digest=$(output "build-$arch" digest)
        check_image "$arch" "$digest" "$tmp/$arch.json"
        images+=("$image@$image_digest")
    done

    # The index may hold only what the two tested digests hold. Its own digest is the target, so this
    # push creates no tag.
    docker buildx imagetools create --dry-run "${refs[@]}" > "$tmp/printed.json"
    printf '%s' "$(< "$tmp/printed.json")" > "$tmp/index.json"
    jq -es '(.[0].manifests | sort) == ([.[1:][].manifests[]] | sort)' \
        "$tmp/index.json" "$tmp/amd64.json" "$tmp/arm64.json"
    digest="sha256:$(sha256 < "$tmp/index.json")"
    ref="$image@$digest"
    docker buildx imagetools create --tag "$ref" "${refs[@]}"
    docker buildx imagetools inspect --raw "$ref" | cmp - "$tmp/index.json"
    # The index names the SBOM and provenance by digest, so its signature covers them too.
    for signed in "$ref" "${images[@]}"; do sign "$signed"; done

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

    # Only the immutable digest of the index goes into the published manifests.
    IMG="$ref" scripts/bundle.sh
    cp docs/benchmark-report.html dist/
    cd dist
    printf '%s\n' "$ref" "${images[@]}" "$chart_ref" > oci-digests.txt
    sha256sum install.yaml webhook.yaml "$archive" oci-digests.txt benchmark-report.html > SHA256SUMS
    cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json SHA256SUMS
    cosign verify-blob --bundle SHA256SUMS.sigstore.json --certificate-identity "$identity" \
        --certificate-oidc-issuer "$issuer" SHA256SUMS
    gh release create "$RELEASE_TAG" --verify-tag --draft --prerelease --notes-file "$notes" \
        --title "Marrow $RELEASE_TAG" \
        install.yaml webhook.yaml "$archive" oci-digests.txt benchmark-report.html SHA256SUMS SHA256SUMS.sigstore.json
}

if [[ "$step" == test ]]; then run_tests; else "$step"; fi
