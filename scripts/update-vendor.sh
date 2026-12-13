#!/usr/bin/env bash
#
# update-vendor.sh - re-sync the vendored chatgpt2api image-gen + OAuth core.
#
# Validates all target and current files before replacing verbatim sources.
# Keeps local shims and records the new commit in VENDOR_REV after replacement.
#
# Usage:
#   bash scripts/update-vendor.sh [ref-or-sha]  # default: upstream default branch
#   bash scripts/update-vendor.sh --recover    # handle a pending local transaction
#
# Review the diff and run the targeted vendor checks listed in AGENTS.md.
set -euo pipefail

UPSTREAM_URL="https://github.com/basketikun/chatgpt2api.git"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
VENDOR_DIR="$REPO_ROOT/src/cgimg/_vendor"
REV_FILE="$REPO_ROOT/VENDOR_REV"
SCRATCH="$REPO_ROOT/scratch"
WORK="$SCRATCH/chatgpt2api-upstream"
LOCK="$SCRATCH/vendor-sync.lock"
TX="$SCRATCH/vendor-sync-transaction"
TARGET_REF="${1:-origin/HEAD}"

# --- Files copied VERBATIM from upstream (same path in upstream root and in
#     _vendor/). Overwritten on every update. Keep in sync with the LOCAL list
#     below; together they must cover every .py under _vendor/. -------------
VERBATIM=(
  services/__init__.py
  services/config.py
  services/image_storage_service.py
  services/openai_backend_api.py
  services/protocol/conversation.py
  services/proxy_service.py
  services/storage/__init__.py
  services/storage/base.py
  services/storage/json_storage.py
  utils/__init__.py
  utils/helper.py
  utils/image_tokens.py
  utils/log.py
  utils/pkce.py
  utils/pow.py
  utils/sentinel.py
  utils/turnstile.py
)

# --- LOCAL adaptations - NEVER overwritten. The script diffs the upstream
#     counterpart across the update range and warns if it moved. -----------
LOCAL=(
  services/account_service.py
  services/protocol/__init__.py
  services/storage/factory.py
)

log()  { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$1" >&2; exit "${2:-1}"; }

read_pinned_rev() {
  awk '/^[[:space:]]*($|#)/ {next} {rev=$0}
       END {gsub(/^[[:space:]]+|[[:space:]]+$/, "", rev); print rev}' "${1:-$REV_FILE}"
}

same_vendor_bytes() {
  [[ -f "$1" && -f "$2" ]] || return 1
  cmp -s -- "$1" "$2" && return 0
  # Git also ignores a missing final LF in this mode. Compare final bytes too.
  [[ "$(tail -c 1 "$1" | od -An -tu1)" == "$(tail -c 1 "$2" | od -An -tu1)" ]] &&
    git diff --no-index --no-ext-diff --ignore-cr-at-eol --quiet -- "$1" "$2"
}

stage_vendor_blob() {
  local revision="$1" file="$2" output="$3" entry
  entry="$(git -C "$WORK" ls-tree "$revision" -- "$file")" || die "Could not list $revision:$file"
  [[ -n "$entry" ]] || return 1
  case "$entry" in
    "100644 blob "*|"100755 blob "*) ;;
    *) die "Not an ordinary file at $revision:$file" ;;
  esac
  git -C "$WORK" cat-file blob "$revision:$file" > "$output" || die "Could not read $revision:$file"
}

# shellcheck source=scripts/vendor-sync-transaction.sh
source "$REPO_ROOT/scripts/vendor-sync-transaction.sh"

[[ "$#" -le 1 ]] || die "Usage: bash scripts/update-vendor.sh [ref-or-sha|--recover]"
[[ ! -L "$SCRATCH" ]] || die "Scratch must be a regular directory: $SCRATCH"
mkdir -p -- "$SCRATCH"
if ! mkdir -- "$LOCK" 2>/dev/null; then
  die "Vendor sync lock exists at $LOCK. Confirm the sync process and its file operations have exited before clearing it."
fi
owns_transaction=no
commit_verified=no
trap finish_vendor_sync EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf '%s\n' "$$" > "$LOCK/pid"

if [[ -L "$TX" ]]; then
  die "Unexpected symbolic link at $TX"
fi
if [[ -d "$TX" ]]; then
  [[ "$TARGET_REF" == --recover ]] || die "Pending vendor transaction at $TX. Run this script with --recover."
  owns_transaction=yes
  exit 0
fi
if [[ "$TARGET_REF" == --recover ]]; then
  log "No pending vendor transaction."
  exit 0
fi

ordinary_path "$REV_FILE" && [[ -f "$REV_FILE" ]] || die "Missing or invalid VENDOR_REV"
mkdir -- "$TX"
owns_transaction=yes
cp -p -- "$REV_FILE" "$TX/pin"
PREV_REV="$(read_pinned_rev "$TX/pin")"
[[ "$PREV_REV" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] || die "Missing or invalid pinned commit in VENDOR_REV"
if [[ -d "$WORK/.git" ]]; then
  log "Fetching upstream into scratch/chatgpt2api-upstream ..."
  git -C "$WORK" fetch --quiet --tags origin
else
  log "Cloning upstream into scratch/chatgpt2api-upstream ..."
  git clone --quiet "$UPSTREAM_URL" "$WORK"
fi
git -C "$WORK" cat-file -e "$PREV_REV^{commit}" 2>/dev/null ||
  die "Pinned commit $PREV_REV is unavailable in $WORK"
NEW_REV="$(git -C "$WORK" rev-parse --verify --end-of-options "$TARGET_REF^{commit}")" ||
  die "Target does not resolve to a commit: $TARGET_REF"
log "Pinned (old) : $PREV_REV"
log "Target (new) : $NEW_REV"
log "Subject      : $(git -C "$WORK" log -1 --format=%s "$NEW_REV")"

mkdir -- "$TX/staged"
for file in "${VERBATIM[@]}"; do
  staged="$TX/staged/$file"
  mkdir -p -- "$(dirname "$staged")"
  stage_vendor_blob "$NEW_REV" "$file" "$staged" || die "Missing required target file: $file"
done

for file in "${VERBATIM[@]}"; do
  destination="$(vendor_destination "$file")"
  ordinary_path "$destination" || die "Unexpected working copy path: $file"
  existed=no
  if stage_vendor_blob "$PREV_REV" "$file" "$TX/expected"; then
    existed=yes
    same_vendor_bytes "$destination" "$TX/expected" || die "Local drift or missing file: $file"
  elif [[ -e "$destination" ]]; then
    die "Local file was absent from the pinned version: $file"
  fi
  if ! same_vendor_bytes "$destination" "$TX/staged/$file"; then
    backup_vendor_file "$file"
    backup="$TX/previous/$file"
    if [[ "$existed" == yes ]]; then
      same_vendor_bytes "$backup" "$TX/expected" || die "Local file changed during backup: $file"
    else
      [[ -f "$backup.absent" ]] || die "Local file appeared during backup: $file"
    fi
  fi
done

cmp -s -- "$TX/pin" "$REV_FILE" || die "VENDOR_REV changed during sync"
if [[ "$PREV_REV" == "$NEW_REV" ]]; then
  vendor_files_installed || die "Verbatim files changed during verification"
  log "Already at the target commit. Verified all verbatim files."
  exit 0
fi

for file in "${LOCAL[@]}"; do
  if ! git -C "$WORK" diff --quiet "$PREV_REV" "$NEW_REV" -- "$file"; then
    warn "upstream changed '$file' between $PREV_REV and $NEW_REV. Review the LOCAL shim."
  fi
done

backup_vendor_file VENDOR_REV
cmp -s -- "$TX/pin" "$TX/previous/VENDOR_REV" || die "VENDOR_REV changed during backup"
cp -p -- "$TX/pin" "$TX/staged/VENDOR_REV"
cat > "$TX/staged/VENDOR_REV" <<EOF
# Upstream chatgpt2api commit that the VERBATIM files under src/cgimg/_vendor/
# are synced to. Managed by scripts/update-vendor.sh - the last non-comment,
# non-empty line is the pinned commit SHA. Do not edit by hand.
#
# Repo: https://github.com/basketikun/chatgpt2api
$NEW_REV
EOF

touch -- "$TX/ready"
while IFS= read -r file; do
  [[ "$file" == VENDOR_REV ]] && break
  replace_vendor_file "$file"
  log "  updated: $file"
done < "$TX/changed"
vendor_files_installed || die "Could not verify the installed vendor files"
replace_vendor_file VENDOR_REV
commit_verified=yes
log "Review git diff -- VENDOR_REV src/cgimg/_vendor/ and run the vendor checks in AGENTS.md."
