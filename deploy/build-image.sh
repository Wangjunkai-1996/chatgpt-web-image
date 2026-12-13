#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# != 1 ]]; then
    printf 'Usage: bash deploy/build-image.sh <git-revision>\n' >&2
    exit 2
fi

cd "$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"
revision=$(git rev-parse --verify --end-of-options "$1^{commit}")
builder=${CGIMG_BUILDER:-desktop-linux}
mkdir -p .deploy
release_dir=$(mktemp -d ".deploy/$(date -u +%Y%m%dT%H%M%SZ)-${revision:0:12}-XXXXXX")
image="kkai/chatgpt-web-image:${release_dir##*/}"
printf '%s\n' "$release_dir" >&2
printf '%s\n' "${release_dir##*/}" > "$release_dir/release-id"
printf '%s\n' "$image" > "$release_dir/image-tag"
printf '%s\n' "$revision" > "$release_dir/source-revision"

git archive "$revision" Dockerfile .dockerignore pyproject.toml uv.lock README.md src |
    docker buildx build --builder "$builder" --platform linux/amd64 \
        --provenance=false --sbom=false --load --progress=plain \
        --build-arg "SOURCE_REVISION=$revision" --tag "$image" \
        --metadata-file "$release_dir/build-metadata.json" - 2>&1 |
    tee "$release_dir/build.log"

identity=$(docker image inspect "$image" --format \
    '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}')
read -r image_id platform image_revision <<< "$identity"
if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ || "$platform" != linux/amd64 || "$image_revision" != "$revision" ]]; then
    printf 'Unexpected built image identity\n' >&2
    exit 1
fi
printf '%s\n' "$identity" > "$release_dir/local-image-identity"

(
    cd "$release_dir"
    docker image save "$image" | gzip -1 > image.tar.gz.part
    gzip -t image.tar.gz.part
    mv image.tar.gz.part image.tar.gz
    shasum -a 256 image.tar.gz | cut -d ' ' -f 1 > archive-sha256
)
printf 'Release archive: %s/image.tar.gz\n' "$release_dir"
