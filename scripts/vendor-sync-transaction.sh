# Transaction helpers for update-vendor.sh. The caller holds the directory lock.

vendor_destination() {
  if [[ "$1" == VENDOR_REV ]]; then
    printf '%s\n' "$REV_FILE"
  else
    printf '%s/%s\n' "$VENDOR_DIR" "$1"
  fi
}

ordinary_path() {
  local path="$1" parent
  [[ ! -L "$path" && ( ! -e "$path" || -f "$path" ) ]] || return 1
  parent="$(dirname "$path")"
  while [[ "$parent" != "$REPO_ROOT" ]]; do
    [[ ! -L "$parent" && ( ! -e "$parent" || -d "$parent" ) ]] || return 1
    parent="$(dirname "$parent")"
  done
}

install_vendor_file() {
  local source="$1" destination="$2" temporary="$2.cgimg-vendor-sync-tmp"
  ordinary_path "$destination" &&
    [[ ! -e "$temporary" && ! -L "$temporary" ]] &&
    mkdir -p -- "$(dirname "$destination")" &&
    cp -p -- "$source" "$temporary" &&
    cmp -s -- "$source" "$temporary" &&
    mv -f -- "$temporary" "$destination" &&
    cmp -s -- "$source" "$destination"
}

backup_vendor_file() {
  local file="$1" destination backup="$TX/previous/$1"
  destination="$(vendor_destination "$file")"
  local temporary="$destination.cgimg-vendor-sync-tmp"
  if [[ -e "$temporary" || -L "$temporary" ]]; then
    die "Reserved temporary path already exists: $temporary"
  fi
  mkdir -p -- "$(dirname "$backup")"
  if [[ -f "$destination" ]]; then
    cp -p -- "$destination" "$backup"
    cmp -s -- "$destination" "$backup" || die "Backup differs: $file"
  else
    touch -- "$backup.absent"
  fi
  printf '%s\n' "$file" >> "$TX/changed"
}

replace_vendor_file() {
  local file="$1" destination backup="$TX/previous/$1"
  destination="$(vendor_destination "$file")"
  ordinary_path "$destination" || die "Unexpected working copy path: $file"
  if [[ -f "$backup.absent" ]]; then
    [[ ! -e "$destination" ]] || die "Local file appeared during sync: $file"
  else
    cmp -s -- "$backup" "$destination" || die "Local file changed during sync: $file"
  fi
  install_vendor_file "$TX/staged/$file" "$destination" || die "Could not replace $file" "$?"
}

validate_vendor_journal() {
  local file backup saw_revision=no
  [[ -f "$TX/changed" && ! -L "$TX/changed" ]] || return 1
  while IFS= read -r file; do
    [[ "$saw_revision" == no && -n "$file" ]] || return 1
    case " ${VERBATIM[*]} VENDOR_REV " in
      *" $file "*) ;;
      *) return 1 ;;
    esac
    [[ -f "$TX/staged/$file" && ! -L "$TX/staged/$file" ]] || return 1
    backup="$TX/previous/$file"
    if [[ "$file" == VENDOR_REV ]]; then
      [[ -f "$backup" && ! -L "$backup" ]] || return 1
      saw_revision=yes
    elif [[ ! -f "$backup" || -L "$backup" ]]; then
      [[ ! -e "$backup" && ! -L "$backup" && -f "$backup.absent" && ! -L "$backup.absent" ]] || return 1
    fi
  done < "$TX/changed"
  [[ "$saw_revision" == yes ]]
}

vendor_files_installed() {
  local file destination
  for file in "${VERBATIM[@]}"; do
    destination="$(vendor_destination "$file")"
    ordinary_path "$destination" && same_vendor_bytes "$destination" "$TX/staged/$file" || return 1
  done
}

vendor_commit_complete() {
  ordinary_path "$REV_FILE" && cmp -s -- "$TX/staged/VENDOR_REV" "$REV_FILE" && vendor_files_installed
}

restore_vendor_file() {
  local file="$1" destination
  local backup="$TX/previous/$file" temporary
  destination="$(vendor_destination "$file")"
  temporary="$destination.cgimg-vendor-sync-tmp"
  ordinary_path "$destination" && rm -f -- "$temporary" || return 1

  if [[ -f "$backup" ]]; then
    cmp -s -- "$backup" "$destination" && return 0
    # Preserve any unrecognized edits made after a forced interruption.
    cmp -s -- "$TX/staged/$file" "$destination" || return 1
    install_vendor_file "$backup" "$destination"
  elif [[ -e "$destination" ]]; then
    cmp -s -- "$TX/staged/$file" "$destination" && rm -f -- "$destination"
  fi
}

rollback_vendor_files() {
  local file failed=no
  # Restore the pin before replacing any installed target bytes.
  if ! restore_vendor_file VENDOR_REV; then
    warn "Could not restore VENDOR_REV"
    return 1
  fi
  while IFS= read -r file; do
    [[ "$file" == VENDOR_REV ]] && break
    if ! restore_vendor_file "$file"; then
      warn "Could not restore $file"
      failed=yes
    fi
  done < "$TX/changed"
  [[ "$failed" == no ]]
}

dispose_vendor_transaction() {
  local retired
  retired="$(mktemp -d "$SCRATCH/vendor-sync-cleanup.XXXXXX")" || return 1
  if ! mv -- "$TX" "$retired/transaction"; then
    rmdir -- "$retired"
    return 1
  fi
  if ! rm -rf -- "$retired"; then
    warn "Cleanup files remain at $retired"
    return 1
  fi
}

settle_vendor_transaction() {
  local rolled_back=no
  local result="Staging ended before any vendored file was replaced."
  if [[ -f "$TX/ready" ]]; then
    if ! validate_vendor_journal; then
      warn "Could not read recovery data. Backup retained at $TX"
      return 1
    fi
    if [[ "$commit_verified" == yes || "$TARGET_REF" == --recover ]] && vendor_commit_complete; then
      result="Version $(read_pinned_rev) is committed."
    elif rollback_vendor_files; then
      result="Restored the previous vendor files and VENDOR_REV."
      rolled_back=yes
    else
      warn "Recovery failed. Backup retained at $TX"
      return 1
    fi
  fi
  log "$result"
  dispose_vendor_transaction || {
    warn "Transaction cleanup failed. Check $TX and $SCRATCH/vendor-sync-cleanup.*"
    return 1
  }
  [[ "$rolled_back" == no || "$TARGET_REF" == --recover ]]
}

finish_vendor_sync() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [[ "$owns_transaction" == yes ]] && ! settle_vendor_transaction; then
    [[ "$status" -ne 0 ]] || status=1
  fi
  if ! rm -f -- "$LOCK/pid" || ! rmdir -- "$LOCK"; then
    warn "Could not release $LOCK"
    [[ "$status" -ne 0 ]] || status=1
  fi
  exit "$status"
}
