#!/usr/bin/env bash
set -euo pipefail

# Ubuntu installs are release based. A failed pip install never mutates the
# release selected by systemd; current/previous are replaced only after the
# staged virtualenv and import checks have completed.

profile="${NOYRA_INSTALL_PROFILE:-base}"
release_id="${NOYRA_RELEASE_ID:-}"
rollback=false
start_requested=false
# Allow a cold startup plus a delayed dedicated SQLite recheck (60s + 180s).
ready_timeout="${NOYRA_READY_TIMEOUT_SECONDS:-360}"
backup_dir="${NOYRA_UPGRADE_BACKUP_DIR:-/var/backups/noyra}"
backup_dir_default=false
if [[ -z "${NOYRA_UPGRADE_BACKUP_DIR+x}" ]]; then
  backup_dir_default=true
fi
while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)
      [[ $# -ge 2 ]] || { echo 'Missing value for --profile.' >&2; exit 2; }
      profile="$2"
      shift 2
      ;;
    --release-id)
      [[ $# -ge 2 ]] || { echo 'Missing value for --release-id.' >&2; exit 2; }
      release_id="$2"
      shift 2
      ;;
    --ready-timeout)
      [[ $# -ge 2 ]] || { echo 'Missing value for --ready-timeout.' >&2; exit 2; }
      ready_timeout="$2"
      shift 2
      ;;
    --backup-dir)
      [[ $# -ge 2 ]] || { echo 'Missing value for --backup-dir.' >&2; exit 2; }
      backup_dir="$2"
      backup_dir_default=false
      shift 2
      ;;
    --start)
      start_requested=true
      shift
      ;;
    --rollback)
      rollback=true
      shift
      ;;
    *)
      echo "Unknown installer argument: $1" >&2
      exit 2
      ;;
  esac
done
if [[ "$rollback" == true && "$start_requested" == true ]]; then
  echo "--start cannot be combined with --rollback." >&2
  exit 2
fi
case "$profile" in
  base|cloud) ;;
  *) echo 'Install profile must be base or cloud.' >&2; exit 2 ;;
esac
if [[ ! "$ready_timeout" =~ ^[0-9]+$ ]] || (( ready_timeout < 1 || ready_timeout > 1800 )); then
  echo '--ready-timeout must be an integer between 1 and 1800 seconds.' >&2
  exit 2
fi

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo 'Run this installer as root.' >&2
  exit 1
fi
command -v flock >/dev/null 2>&1 || { echo 'flock is required (install util-linux).' >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { echo 'curl is required for the readiness check.' >&2; exit 1; }
command -v findmnt >/dev/null 2>&1 || { echo 'findmnt is required for storage identity checks.' >&2; exit 1; }
command -v mountpoint >/dev/null 2>&1 || { echo 'mountpoint is required for storage identity checks.' >&2; exit 1; }

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
source "$SOURCE_DIR/scripts/lib/upgrade-components.sh"
source "$SOURCE_DIR/scripts/lib/control-layout.sh"
source "$SOURCE_DIR/scripts/lib/release-scripts.sh"
source "$SOURCE_DIR/scripts/lib/release-source.sh"
INSTALLER_REPORTER="$SOURCE_DIR/scripts/installer-report.py"
INSTALL_DIR=/opt/noyra
RELEASES_DIR="$INSTALL_DIR/releases"
UPGRADE_INSTALL_DIR="$INSTALL_DIR/upgrade"
UPGRADE_SOURCE_DIR="$UPGRADE_INSTALL_DIR/source"
CURRENT_LINK="$INSTALL_DIR/current"
PREVIOUS_LINK="$INSTALL_DIR/previous"
LOCK_FILE="$INSTALL_DIR/.install.lock"
DATA_DIR=/var/lib/noyra
CONFIG_DIR=/etc/noyra
CREDENTIALS_DIR="$CONFIG_DIR/credentials"
UNIT_FILE=/etc/systemd/system/noyra.service
SIGNER_UNIT=/etc/systemd/system/noyra-signer.service
PROFILE_DROPIN_DIR=/etc/systemd/system/noyra.service.d
PROFILE_DROPIN="$PROFILE_DROPIN_DIR/profile.conf"
STORAGE_DROPIN="$PROFILE_DROPIN_DIR/storage.conf"
UPGRADE_HANDOFF_LOCK="$DATA_DIR/upgrade/manager.lock"
UPGRADE_RUNNER_UNIT=/etc/systemd/system/noyra-upgrade.service
UPGRADE_PATH_UNIT=/etc/systemd/system/noyra-upgrade.path
UPGRADE_RECOVER_UNIT=/etc/systemd/system/noyra-upgrade-recover.service
MIGRATION_AGENT_UNIT=/etc/systemd/system/noyra-migration-agent.service
MIGRATION_RUNNER_UNIT=/etc/systemd/system/noyra-migration-runner.service
MIGRATION_RUNNER=/usr/local/libexec/noyra-migration-runner.sh
MIGRATION_RUNNER_PY=/usr/local/libexec/noyra-migration-runner.py
TARGET_ACTIVATION_RUNNER=/usr/local/libexec/noyra-target-activation-runner.py
TARGET_ACTIVATION_UNIT=/etc/systemd/system/noyra-target-activation.service
TARGET_ACTIVATION_PATH_UNIT=/etc/systemd/system/noyra-target-activation.path
TARGET_ACTIVATION_TIMER_UNIT=/etc/systemd/system/noyra-target-activation.timer
TARGET_ACTIVATION_RECOVER_UNIT=/etc/systemd/system/noyra-target-activation-recover.service
SOAK_COLLECTOR=/usr/local/libexec/noyra-soak-collector.py
SOAK_SERVICE_UNIT=/etc/systemd/system/noyra-soak.service
SOAK_TIMER_UNIT=/etc/systemd/system/noyra-soak.timer
UNLOCK_HELPER=/usr/local/sbin/noyra-storage-unlock
managed_unlock=()
BACKUP_KEYRING="$CONFIG_DIR/backup-keyring.json"
BACKUP_STORAGE_IDENTITY="$CONFIG_DIR/backup-storage-identity.conf"
RECOVERY_MANIFEST="$CONFIG_DIR/recovery-manifest.json"
STORAGE_IDENTITY="$CONFIG_DIR/storage-identity.conf"
STORAGE_IDENTITY_TEMPORARY=""

assert_absolute_backup_dir() {
  local parent base canonical_parent current component metadata perm remainder
  local -a components
  command -v realpath >/dev/null 2>&1 || {
    echo 'realpath is required to validate the upgrade backup boundary.' >&2
    return 1
  }
  [[ "$backup_dir" = /* ]] || { echo '--backup-dir must be absolute.' >&2; return 1; }
  while [[ "$backup_dir" != "/" && "$backup_dir" == */ ]]; do
    backup_dir="${backup_dir%/}"
  done
  [[ "$backup_dir" != "/" ]] || {
    echo '--backup-dir must name a normal directory.' >&2
    return 1
  }
  parent="${backup_dir%/*}"
  base="${backup_dir##*/}"
  [[ -n "$base" && "$base" != "." && "$base" != ".." ]] || {
    echo '--backup-dir must name a normal directory.' >&2
    return 1
  }
  [[ -n "$parent" ]] || parent="/"
  [[ -d "$parent" && ! -L "$parent" ]] || {
    echo '--backup-dir parent must already be a real directory.' >&2
    return 1
  }
  # Refuse dot traversal, links and any ancestor writable by a non-root
  # account. This keeps later root chown/chmod operations inside a trusted
  # operator-provisioned boundary.
  current="/"
  remainder="${parent#/}"
  IFS='/' read -r -a components <<< "$remainder"
  for component in "${components[@]}"; do
    [[ -n "$component" ]] || continue
    [[ "$component" != "." && "$component" != ".." ]] || {
      echo '--backup-dir cannot contain dot traversal.' >&2
      return 1
    }
    current="${current%/}/$component"
    [[ ! -L "$current" ]] || {
      echo "Backup directory path cannot contain a symlink: $current" >&2
      return 1
    }
    [[ -d "$current" ]] || {
      echo "Backup directory path component is not a directory: $current" >&2
      return 1
    }
    metadata="$(stat -c '%u:%a' -- "$current" 2>/dev/null || true)"
    perm="${metadata#*:}"
    [[ "$metadata" =~ ^0:[0-7]{3}$ ]] || {
      echo "Backup directory path must be root-owned and not group/other writable: $current" >&2
      return 1
    }
    case "$perm" in
      *[2367][0-7]|*[0-7][2367])
        echo "Backup directory path must be root-owned and not group/other writable: $current" >&2
        return 1
        ;;
    esac
  done
  canonical_parent="$(realpath -e -- "$parent")" || {
    echo "Backup directory parent cannot be canonicalized: $parent" >&2
    return 1
  }
  if [[ "$canonical_parent" == "/" ]]; then
    backup_dir="/$base"
  else
    backup_dir="$canonical_parent/$base"
  fi
  case "$backup_dir" in
    "$DATA_DIR"|"$DATA_DIR"/*) echo '--backup-dir must be outside the data directory.' >&2; return 1 ;;
    "$INSTALL_DIR"|"$INSTALL_DIR"/*) echo '--backup-dir must be outside the installation directory.' >&2; return 1 ;;
  esac
  if [[ ! -e "$backup_dir" ]]; then
    [[ "$backup_dir_default" == true && "$backup_dir" == /var/backups/noyra ]] || {
      echo '--backup-dir must already exist as a real root-owned directory.' >&2
      return 1
    }
    install -d -o root -g root -m 0700 -- "$backup_dir"
  fi
  [[ -d "$backup_dir" && ! -L "$backup_dir" ]] || {
    echo '--backup-dir must be a real directory.' >&2
    return 1
  }
  metadata="$(stat -c '%u:%g:%a' -- "$backup_dir" 2>/dev/null || true)"
  perm="${metadata##*:}"
  [[ "$metadata" =~ ^0:0:[0-7]{3}$ ]] || {
    echo '--backup-dir must be root:root and not group/other writable.' >&2
    return 1
  }
  case "$perm" in
    *[2367][0-7]|*[0-7][2367])
      echo '--backup-dir must be root-owned and not group/other writable.' >&2
      return 1
      ;;
  esac
}

assert_stable_backup_dir() {
  local metadata
  [[ -d "$backup_dir" && ! -L "$backup_dir" ]] || {
    echo "Backup directory must remain a real directory: $backup_dir" >&2
    return 1
  }
  [[ "$(realpath -e -- "$backup_dir" 2>/dev/null || true)" == "$backup_dir" ]] || {
    echo "Backup directory identity changed during installation: $backup_dir" >&2
    return 1
  }
  metadata="$(stat -c '%u:%g:%a' -- "$backup_dir" 2>/dev/null || true)"
  [[ "$metadata" =~ ^0:0:[0-7]{3}$ ]] || {
    echo "Backup directory must remain root:root and not group/other writable: $backup_dir" >&2
    return 1
  }
  case "${metadata##*:}" in
    *[2367][0-7]|*[0-7][2367])
      echo "Backup directory must remain root-owned and not group/other writable: $backup_dir" >&2
      return 1
      ;;
  esac
}

assert_backup_dir_identity() {
  [[ -d "$backup_dir" && ! -L "$backup_dir" ]] || {
    echo "Backup directory identity changed during installation: $backup_dir" >&2
    return 1
  }
  [[ "$(realpath -e -- "$backup_dir" 2>/dev/null || true)" == "$backup_dir" ]] || {
    echo "Backup directory identity changed during installation: $backup_dir" >&2
    return 1
  }
  [[ "$(stat -c '%d:%i' -- "$backup_dir" 2>/dev/null || true)" == "$backup_device:$backup_inode" ]] || {
    echo "Backup directory inode or device changed during installation: $backup_dir" >&2
    return 1
  }
}

restore_backup_dir() {
  assert_backup_dir_identity || return 1
  chown root:root -- "$backup_dir" || return 1
  chmod 0700 -- "$backup_dir" || return 1
  assert_backup_dir_identity || return 1
  [[ "$(stat -c '%u:%g:%a' -- "$backup_dir" 2>/dev/null || true)" == '0:0:700' ]]
}

id -u noyra >/dev/null 2>&1 || useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin noyra
for protected_dir in "$INSTALL_DIR" "$RELEASES_DIR" "$DATA_DIR" "$CONFIG_DIR" "$CREDENTIALS_DIR"; do
  if [[ -L "$protected_dir" ]]; then
    echo "Protected deployment directory cannot be a symlink: $protected_dir" >&2
    exit 1
  fi
done
install -d -o root -g root -m 0755 "$INSTALL_DIR" "$RELEASES_DIR"
for upgrade_path in "$UPGRADE_INSTALL_DIR" "$UPGRADE_SOURCE_DIR"; do
  if [[ -L "$upgrade_path" || ( -e "$upgrade_path" && ! -d "$upgrade_path" ) ]]; then
    echo "Upgrade deployment path must be a real directory: $upgrade_path" >&2
    exit 1
  fi
done
install -d -o root -g root -m 0755 "$UPGRADE_INSTALL_DIR"
ensure_upgrade_state_layout() {
# The upgrade state is root-owned control data. Defer creating it until after
# the mandatory backup so an older release can still traverse the data root
# while its at-rest guard runs as the service account.
upgrade_state_dir="$DATA_DIR/upgrade"
upgrade_request_dir="$upgrade_state_dir/requests"
upgrade_processing_dir="$upgrade_state_dir/processing"
for upgrade_path in "$upgrade_state_dir" "$upgrade_request_dir" "$upgrade_processing_dir"; do
  if [[ -L "$upgrade_path" || ( -e "$upgrade_path" && ! -d "$upgrade_path" ) ]]; then
    echo "Upgrade state path must be a real directory: $upgrade_path" >&2
    exit 1
  fi
done
install -d -o root -g noyra -m 0750 "$upgrade_state_dir"
install -d -o noyra -g noyra -m 0700 "$upgrade_request_dir"
install -d -o root -g root -m 0700 "$upgrade_processing_dir"
if [[ -L "$UPGRADE_HANDOFF_LOCK" || ( -e "$UPGRADE_HANDOFF_LOCK" && ! -f "$UPGRADE_HANDOFF_LOCK" ) ]]; then
  echo 'Upgrade handoff lock must be a regular file, not a symlink.' >&2
  exit 1
fi
if [[ -e "$UPGRADE_HANDOFF_LOCK" ]]; then
  chown root:noyra "$UPGRADE_HANDOFF_LOCK"
  chmod 0660 "$UPGRADE_HANDOFF_LOCK"
else
  install -o root -g noyra -m 0660 /dev/null "$UPGRADE_HANDOFF_LOCK"
fi
if [[ -L "$upgrade_state_dir/status.json" || ( -e "$upgrade_state_dir/status.json" && ! -f "$upgrade_state_dir/status.json" ) ]]; then
  echo 'Upgrade status must be a regular file, not a symlink.' >&2
  exit 1
fi
if [[ -e "$upgrade_state_dir/status.json" ]]; then
  chown root:noyra "$upgrade_state_dir/status.json"
  chmod 0640 "$upgrade_state_dir/status.json"
fi
}
if [[ -e "$STORAGE_IDENTITY" || -L "$STORAGE_IDENTITY" ]] && ! mountpoint -q "$DATA_DIR"; then
  echo "Configured dedicated storage is not mounted: $DATA_DIR" >&2
  exit 1
fi
install -d -o noyra -g noyra -m 0700 "$DATA_DIR"
install -d -o noyra -g noyra -m 0700 "$DATA_DIR/secrets"
install -d -o root -g noyra -m 0750 "$CONFIG_DIR"
install -d -o root -g noyra -m 0750 "$CREDENTIALS_DIR"

assert_safe_segment() {
  local value="$1" name="$2"
  [[ "$value" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || {
    echo "$name contains unsafe characters: $value" >&2
    return 1
  }
}

read_pointer() {
  local pointer="$1" value target
  [[ -L "$pointer" ]] || return 1
  target="$(readlink -- "$pointer")"
  [[ "$target" == releases/* ]] || return 1
  value="${target#releases/}"
  assert_safe_segment "$value" pointer || return 1
  [[ -d "$RELEASES_DIR/$value" && -x "$RELEASES_DIR/$value/.venv/bin/python" && ! -L "$RELEASES_DIR/$value" ]] || return 1
  [[ "$(stat -c '%U:%G:%a' "$RELEASES_DIR/$value" 2>/dev/null || true)" == root:root:* ]] || return 1
  printf '%s\n' "$value"
}

validate_pointer_path() {
  local pointer="$1"
  if [[ -e "$pointer" || -L "$pointer" ]]; then
    [[ -L "$pointer" ]] || {
      echo "Release pointer must be a symlink: $pointer" >&2
      return 1
    }
  fi
}

atomic_pointer() {
  local pointer="$1" release="$2" temporary
  assert_safe_segment "$release" release
  [[ -d "$RELEASES_DIR/$release" && -x "$RELEASES_DIR/$release/.venv/bin/python" && ! -L "$RELEASES_DIR/$release" ]] || {
    echo "Release is incomplete: $release" >&2
    return 1
  }
  [[ "$(stat -c '%U:%G' "$RELEASES_DIR/$release" 2>/dev/null || true)" == root:root ]] || {
    echo "Release ownership is unsafe: $release" >&2
    return 1
  }
  temporary="$INSTALL_DIR/.$(basename -- "$pointer").tmp.$$.$RANDOM"
  rm -f -- "$temporary"
  ln -s -- "releases/$release" "$temporary"
  # mv -T is a single directory-entry replacement on the same filesystem.
  if ! mv -Tf -- "$temporary" "$pointer"; then
    rm -f -- "$temporary"
    return 1
  fi
  sync -d "$INSTALL_DIR" 2>/dev/null || sync 2>/dev/null || true
}

env_value() {
  local key="$1" fallback="$2" value
  value="$fallback"
  if [[ -f "$CONFIG_DIR/noyra.env" ]]; then
    value="$(awk -F= -v key="$key" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "$CONFIG_DIR/noyra.env")"
    [[ -n "$value" ]] || value="$fallback"
  fi
  printf '%s\n' "$value"
}

ensure_backup_keyring() {
  local python_path="$1" link_count
  if [[ -L "$BACKUP_KEYRING" || ( -e "$BACKUP_KEYRING" && ! -f "$BACKUP_KEYRING" ) ]]; then
    echo "Backup keyring must be a regular file: $BACKUP_KEYRING" >&2
    return 1
  fi
  if [[ ! -f "$BACKUP_KEYRING" ]]; then
    umask 0077
    "$python_path" -m noyra backup-key init --path "$BACKUP_KEYRING"
  fi
  link_count="$(stat -c '%h' -- "$BACKUP_KEYRING" 2>/dev/null || true)"
  [[ "$link_count" == 1 ]] || {
    echo "Backup keyring must not be hard-linked: $BACKUP_KEYRING" >&2
    return 1
  }
  chown root:noyra "$BACKUP_KEYRING"
  chmod 0640 "$BACKUP_KEYRING"
}

write_recovery_manifest() {
  local python_path="$1"
  if [[ -L "$RECOVERY_MANIFEST" || ( -e "$RECOVERY_MANIFEST" && ! -f "$RECOVERY_MANIFEST" ) ]]; then
    echo "Recovery manifest must be a regular file: $RECOVERY_MANIFEST" >&2
    return 1
  fi
  "$python_path" - "$RECOVERY_MANIFEST" "$release_id" "${source_sha:-}" \
    "$DATA_DIR" "$backup_dir" "${backup_path:-}" "$BACKUP_KEYRING" \
    "$CREDENTIALS_DIR" "$CONFIG_DIR/migration/identity.json" "$DATA_DIR/noyra.sqlite3" <<'PY'
import sys
from pathlib import Path

from noyra.core.recovery_manifest import build_recovery_manifest, write_recovery_manifest

manifest_path = Path(sys.argv[1])
manifest = build_recovery_manifest(
    release_id=sys.argv[2],
    source_sha=sys.argv[3] or None,
    data_dir=Path(sys.argv[4]),
    backup_dir=Path(sys.argv[5]),
    backup_path=Path(sys.argv[6]) if sys.argv[6] else None,
    backup_keyring_path=Path(sys.argv[7]),
    credentials_dir=Path(sys.argv[8]),
    server_identity_path=Path(sys.argv[9]),
    database_path=Path(sys.argv[10]),
)
write_recovery_manifest(manifest_path, manifest)
PY
  chown root:root "$RECOVERY_MANIFEST"
  chmod 0600 "$RECOVERY_MANIFEST"
}

install_phase=prepare
install_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
install_report_id="install-$(date -u +%Y%m%dT%H%M%SZ)-$$"
backup_restore_verified=false
migration_started=false
migration_completed=false
database_recovery_required=false
readiness_verified=false
service_observed=false
write_install_report() {
  local status="$1" final_service=unknown
  # Do not turn a failed systemd query or a transitional state into "stopped".
  case "$(systemctl is-active noyra 2>/dev/null || true)" in
    active) final_service=running ;;
    inactive|failed) final_service=stopped ;;
    *) final_service=unknown ;;
  esac
  python3 -I "$INSTALLER_REPORTER" \
    --directory "$INSTALL_DIR/install-reports" --report-id "$install_report_id" \
    --started-at "$install_started_at" --exit-code "$status" --phase "$install_phase" \
    --release "${release_id:-}" --source-sha "${source_sha:-}" \
    --previous-release "$old_current" --backup "$backup_path" \
    --backup-verified "$backup_restore_verified" --migration-started "$migration_started" \
    --migration-completed "$migration_completed" --readiness-verified "$readiness_verified" \
    --service-observed "$service_observed" --previously-running "$service_active" \
    --start-requested "$start_requested" --service-state "$final_service" --rollback "$rollback" \
    --database-recovery-required "$database_recovery_required"
}

service_active=false
service_was_stopped=false
switched=false
old_current=""
old_previous=""
backup_path=""
backup_staging=""
backup_lock_path=""
backup_dir_exposed=false
backup_device=""
backup_inode=""
noyra_uid=""
noyra_gid=""
staging=""
source_snapshot=""
cleanup_failed=false
failure_handled=false
upgrade_components_restored=true
migration_components_restored=true
legacy_venv=""
legacy_id=""
legacy_moved=false
release_published=false
profile_dropin_changed=false
profile_dropin_backup="$INSTALL_DIR/.profile.conf.previous.$$"
profile_dropin_backup_exists=false

cleanup_stale_backup_staging() {
  local candidate candidate_metadata marker marker_metadata marker_content lock_path lock_metadata failed=false
  assert_backup_dir_identity || return 1
  shopt -s nullglob
  for candidate in "$backup_dir"/.noyra-staging.*; do
    [[ -d "$candidate" && ! -L "$candidate" ]] || continue
    candidate_metadata="$(stat -c '%u:%g:%a:%h:%d' -- "$candidate" 2>/dev/null || true)"
    [[ -n "$candidate_metadata" ]] || {
      echo "Failed to inspect stale backup staging: $candidate" >&2
      failed=true
      break
    }
    [[ "$candidate_metadata" == "0:0:700:2:$backup_device" ||
      "$candidate_metadata" == "0:$noyra_gid:1730:2:$backup_device" ||
      "$candidate_metadata" == "0:$noyra_gid:1770:2:$backup_device" ]] || continue
    marker="$candidate/.noyra-staging-marker"
    [[ -f "$marker" && ! -L "$marker" ]] || continue
    marker_metadata="$(stat -c '%u:%g:%a:%h:%d' -- "$marker" 2>/dev/null || true)"
    [[ -n "$marker_metadata" ]] || {
      echo "Failed to inspect stale backup staging marker: $marker" >&2
      failed=true
      break
    }
    [[ "$marker_metadata" == "0:0:600:1:$backup_device" ]] || continue
    marker_content="$(<"$marker")" || {
      echo "Failed to read stale backup staging marker: $marker" >&2
      failed=true
      break
    }
    [[ "$marker_content" == "noyra-upgrade-staging-v1" ]] || continue
    lock_path="$candidate/.noyra-staging.lock"
    if [[ -e "$lock_path" || -L "$lock_path" ]]; then
      [[ -f "$lock_path" && ! -L "$lock_path" ]] || continue
      lock_metadata="$(stat -c '%u:%g:%a:%h:%d' -- "$lock_path" 2>/dev/null || true)"
      [[ "$lock_metadata" == "0:0:600:1:$backup_device" ]] || continue
      if ! flock -n -- "$lock_path" /usr/bin/true; then
        echo "Stale backup staging is still in use: $candidate" >&2
        failed=true
        break
      fi
    fi
    assert_backup_dir_identity || {
      failed=true
      break
    }
    if ! rm -rf --one-file-system -- "$candidate"; then
      echo "Failed to remove stale backup staging: $candidate" >&2
      failed=true
      break
    fi
  done
  shopt -u nullglob
  [[ "$failed" == false ]] && assert_backup_dir_identity
}

cleanup_staging() {
  local failed=false
  if [[ -n "${source_snapshot:-}" && -d "$source_snapshot" && ! -L "$source_snapshot" ]]; then
    if rm -rf --one-file-system -- "$source_snapshot"; then
      source_snapshot=""
    else
      failed=true
    fi
  fi
  if [[ -n "${STORAGE_IDENTITY_TEMPORARY:-}" && ( -e "$STORAGE_IDENTITY_TEMPORARY" || -L "$STORAGE_IDENTITY_TEMPORARY" ) ]]; then
    rm -f -- "$STORAGE_IDENTITY_TEMPORARY" || failed=true
    STORAGE_IDENTITY_TEMPORARY=""
  fi
  if [[ -n "${staging:-}" && ( -e "$staging" || -L "$staging" ) ]]; then
    if ! rm -rf --one-file-system -- "$staging"; then
      failed=true
      echo "Failed to remove release staging: $staging" >&2
    fi
  fi
  if [[ -n "${backup_staging:-}" && ( -e "$backup_staging" || -L "$backup_staging" ) ]]; then
    if ! rm -rf --one-file-system -- "$backup_staging"; then
      failed=true
      echo "Failed to remove backup staging: $backup_staging" >&2
    fi
  fi
  if [[ "$backup_dir_exposed" == true ]]; then
    if restore_backup_dir; then
      backup_dir_exposed=false
    else
      failed=true
      echo "Failed to restore root-only permissions on backup directory: $backup_dir" >&2
    fi
  fi
  if [[ "$failed" == true ]]; then
    cleanup_failed=true
  fi
}
on_exit() {
  local status=$?
  trap - ERR
  if [[ "$status" != 0 && "$failure_handled" == false ]]; then
    on_error "$status" from-exit || status=$?
  fi
  cleanup_staging
  if [[ "$cleanup_failed" == true ]]; then status=1; fi
  if ! write_install_report "$status"; then
    echo 'Could not persist installation report; inspect installer output. No automatic data rollback was attempted.' >&2
    if [[ "$status" == 0 ]]; then status=1; fi
  fi
  exit "$status"
}
trap on_exit EXIT

validate_native_config_paths() {
  local configured_data configured_keyring
  configured_data="$(env_value NOYRA_DATA_DIR "$DATA_DIR")"
  configured_keyring="$(env_value NOYRA_BACKUP_KEYRING_PATH "$BACKUP_KEYRING")"
  [[ "$configured_data" = "$DATA_DIR" ]] || {
    echo 'NOYRA_DATA_DIR must remain /var/lib/noyra for the native Ubuntu service.' >&2
    return 1
  }
  [[ "$configured_keyring" = "$BACKUP_KEYRING" ]] || {
    echo 'NOYRA_BACKUP_KEYRING_PATH must remain /etc/noyra/backup-keyring.json for the native Ubuntu service.' >&2
    return 1
  }
}

validate_storage_identity_path() {
  local metadata owner group mode links
  if [[ -L "$STORAGE_IDENTITY" || ( -e "$STORAGE_IDENTITY" && ! -f "$STORAGE_IDENTITY" ) ]]; then
    echo "Storage identity must be a regular file: $STORAGE_IDENTITY" >&2
    return 1
  fi
  [[ -e "$STORAGE_IDENTITY" ]] || return 0
  metadata="$(stat -c '%u:%g:%a:%h' -- "$STORAGE_IDENTITY" 2>/dev/null || true)"
  IFS=: read -r owner group mode links <<< "$metadata"
  [[ "$owner" == 0 && "$links" == 1 && "$group" =~ ^[0-9]+$ && "$mode" =~ ^[0-9]+$ ]] || {
    echo "Storage identity must be root-owned and single-linked: $STORAGE_IDENTITY" >&2
    return 1
  }
  case "$mode" in
    *[2367][0-7]|*[0-7][2367])
      echo "Storage identity must not be group/other writable: $STORAGE_IDENTITY" >&2
      return 1
      ;;
  esac
  if grep -Evq '^(NOYRA_STORAGE_IDENTITY_FORMAT|NOYRA_STORAGE_DATA_DIR|NOYRA_STORAGE_MODE|NOYRA_STORAGE_SOURCE)=.+$' "$STORAGE_IDENTITY" ||
    [[ "$(wc -l < "$STORAGE_IDENTITY")" != 4 ]]; then
    echo "Storage identity has invalid fields: $STORAGE_IDENTITY" >&2
    return 1
  fi
}

ensure_storage_identity() {
  local source target current_source
  validate_storage_identity_path
  if [[ -e "$STORAGE_IDENTITY" ]]; then
    if ! mountpoint -q "$DATA_DIR"; then
      echo "Configured dedicated storage is not mounted: $DATA_DIR" >&2
      return 1
    fi
    read -r current_source target < <(findmnt -n -o SOURCE,TARGET --target "$DATA_DIR")
    [[ "$target" == "$DATA_DIR" && -n "$current_source" ]] || {
      echo "Could not verify the configured storage mount: $DATA_DIR" >&2
      return 1
    }
    grep -Fqx "NOYRA_STORAGE_IDENTITY_FORMAT=noyra-storage-identity/v1" "$STORAGE_IDENTITY" || return 1
    grep -Fqx "NOYRA_STORAGE_DATA_DIR=$DATA_DIR" "$STORAGE_IDENTITY" || return 1
    grep -Fqx 'NOYRA_STORAGE_MODE=dedicated_mount' "$STORAGE_IDENTITY" || return 1
    grep -Fqx "NOYRA_STORAGE_SOURCE=$current_source" "$STORAGE_IDENTITY" || {
      echo "Configured storage mount identity changed: $DATA_DIR" >&2
      return 1
    }
    return 0
  fi
  mountpoint -q "$DATA_DIR" || return 0
  read -r source target < <(findmnt -n -o SOURCE,TARGET --target "$DATA_DIR")
  [[ "$target" == "$DATA_DIR" && -n "$source" ]] || {
    echo "Could not identify the dedicated storage mount: $DATA_DIR" >&2
    return 1
  }
  STORAGE_IDENTITY_TEMPORARY="$(mktemp "$CONFIG_DIR/.storage-identity.conf.tmp.XXXXXX")"
  printf 'NOYRA_STORAGE_IDENTITY_FORMAT=noyra-storage-identity/v1\nNOYRA_STORAGE_DATA_DIR=%s\nNOYRA_STORAGE_MODE=dedicated_mount\nNOYRA_STORAGE_SOURCE=%s\n' \
    "$DATA_DIR" "$source" > "$STORAGE_IDENTITY_TEMPORARY"
  chown root:root -- "$STORAGE_IDENTITY_TEMPORARY"
  chmod 0644 -- "$STORAGE_IDENTITY_TEMPORARY"
  mv -Tf -- "$STORAGE_IDENTITY_TEMPORARY" "$STORAGE_IDENTITY"
  STORAGE_IDENTITY_TEMPORARY=""
}

validate_backup_storage_identity_path() {
  local metadata owner group mode links
  if [[ -L "$BACKUP_STORAGE_IDENTITY" || ( -e "$BACKUP_STORAGE_IDENTITY" && ! -f "$BACKUP_STORAGE_IDENTITY" ) ]]; then
    echo "Backup storage identity must be a regular file: $BACKUP_STORAGE_IDENTITY" >&2
    return 1
  fi
  [[ -e "$BACKUP_STORAGE_IDENTITY" ]] || return 0
  metadata="$(stat -c '%u:%g:%a:%h' -- "$BACKUP_STORAGE_IDENTITY" 2>/dev/null || true)"
  IFS=: read -r owner group mode links <<< "$metadata"
  [[ "$owner" == 0 && "$links" == 1 && "$group" =~ ^[0-9]+$ && "$mode" =~ ^[0-9]+$ ]] || {
    echo "Backup storage identity must be root-owned and single-linked: $BACKUP_STORAGE_IDENTITY" >&2
    return 1
  }
  case "$mode" in
    *[2367][0-7]|*[0-7][2367])
      echo "Backup storage identity must not be group/other writable: $BACKUP_STORAGE_IDENTITY" >&2
      return 1
      ;;
  esac
  if grep -Evq '^(NOYRA_BACKUP_STORAGE_IDENTITY_FORMAT|NOYRA_BACKUP_STORAGE_DIR|NOYRA_BACKUP_STORAGE_MODE|NOYRA_BACKUP_STORAGE_SOURCE)=.+$' "$BACKUP_STORAGE_IDENTITY" ||
    [[ "$(wc -l < "$BACKUP_STORAGE_IDENTITY")" != 4 ]]; then
    echo "Backup storage identity has invalid fields: $BACKUP_STORAGE_IDENTITY" >&2
    return 1
  fi
}

ensure_backup_storage_identity() {
  local source target
  validate_backup_storage_identity_path
  if [[ -e "$BACKUP_STORAGE_IDENTITY" ]]; then
    mountpoint -q "$backup_dir" || {
      echo "Configured dedicated backup storage is not mounted: $backup_dir" >&2
      return 1
    }
    read -r source target < <(findmnt -n -o SOURCE,TARGET --target "$backup_dir")
    [[ "$target" == "$backup_dir" && -n "$source" ]] || {
      echo "Could not verify the configured backup storage mount: $backup_dir" >&2
      return 1
    }
    grep -Fqx "NOYRA_BACKUP_STORAGE_IDENTITY_FORMAT=noyra-backup-storage-identity/v1" "$BACKUP_STORAGE_IDENTITY" || return 1
    grep -Fqx "NOYRA_BACKUP_STORAGE_DIR=$backup_dir" "$BACKUP_STORAGE_IDENTITY" || return 1
    grep -Fqx 'NOYRA_BACKUP_STORAGE_MODE=dedicated_mount' "$BACKUP_STORAGE_IDENTITY" || return 1
    grep -Fqx "NOYRA_BACKUP_STORAGE_SOURCE=$source" "$BACKUP_STORAGE_IDENTITY" || {
      echo "Configured backup storage mount identity changed: $backup_dir" >&2
      return 1
    }
    return 0
  fi
  if ! mountpoint -q "$backup_dir"; then
    return 0
  fi
  read -r source target < <(findmnt -n -o SOURCE,TARGET --target "$backup_dir")
  [[ "$target" == "$backup_dir" && -n "$source" ]] || {
    echo "Could not identify the dedicated backup storage mount: $backup_dir" >&2
    return 1
  }
  local temporary
  temporary="$(mktemp "$CONFIG_DIR/.backup-storage-identity.conf.tmp.XXXXXX")"
  printf 'NOYRA_BACKUP_STORAGE_IDENTITY_FORMAT=noyra-backup-storage-identity/v1\nNOYRA_BACKUP_STORAGE_DIR=%s\nNOYRA_BACKUP_STORAGE_MODE=dedicated_mount\nNOYRA_BACKUP_STORAGE_SOURCE=%s\n' \
    "$backup_dir" "$source" > "$temporary"
  chown root:root -- "$temporary"
  chmod 0644 -- "$temporary"
  mv -Tf -- "$temporary" "$BACKUP_STORAGE_IDENTITY"
}

stop_old_service() {
  service_observed=true
  if systemctl is-active --quiet noyra; then
    service_active=true
    systemctl stop noyra
    service_was_stopped=true
    local deadline=$((SECONDS + 45))
    while (( SECONDS < deadline )); do
      if ! systemctl is-active --quiet noyra; then
        return 0
      fi
      sleep 1
    done
    echo 'Noyra did not stop within 45 seconds; refusing to switch releases.' >&2
    return 1
  fi
}

migrate_database_before_switch() {
  [[ -f "$DATA_DIR/noyra.sqlite3" ]] || return 0
  [[ -x "$release_root/.venv/bin/python" ]] || {
    echo 'The staged release has no usable migration Python.' >&2
    return 1
  }
  migration_started=true
  runuser --user=noyra --group=noyra -- /usr/bin/env \
    NOYRA_DATA_DIR="$DATA_DIR" \
    "$release_root/.venv/bin/python" -I - "$DATA_DIR/noyra.sqlite3" <<'PY'
import sys
from pathlib import Path

from noyra.core.database import Database

Database(Path(sys.argv[1]), strict_schema_contract=True)
PY
}

verify_service_user_import() {
  runuser --user=noyra --group=noyra -- "$1" -I -c \
    'import noyra; from noyra.core.database import Database; from noyra.service import ServiceSettings; assert noyra.__version__ and Database and ServiceSettings'
}

verify_release_schema_contract() {
  local release_path="$1"
  [[ -x "$release_path/.venv/bin/python" && -f "$DATA_DIR/noyra.sqlite3" ]] || return 1
  "$release_path/.venv/bin/python" -I - "$DATA_DIR/noyra.sqlite3" <<'PY'
import inspect
import sys
from pathlib import Path

from noyra.core.database import Database

path = Path(sys.argv[1])
parameters = inspect.signature(Database).parameters
if "strict_schema_contract" in parameters:
    Database(path, initialize=False, strict_schema_contract=True)
else:
    # Releases from before the strict contract API can still perform their
    # read-only open check during rollback; readiness below remains the final
    # compatibility gate for those releases.
    Database(path, initialize=False)
PY
}

start_and_check() {
  local port started code
  port="$(env_value NOYRA_PORT 8765)"
  [[ "$port" =~ ^[0-9]+$ ]] || { echo 'NOYRA_PORT is invalid.' >&2; return 1; }
  systemctl start noyra || return 1
  started=$SECONDS
  while (( SECONDS - started < ready_timeout )); do
    if systemctl is-active --quiet noyra &&
      code="$(curl --noproxy '*' --silent --max-time 3 --output /dev/null --write-out '%{http_code}' \
        "http://127.0.0.1:${port}/health/ready")" && [[ "$code" == 200 ]]; then
      return 0
    fi
    sleep 1
  done
  echo "Noyra release did not become ready within ${ready_timeout}s." >&2
  return 1
}

restore_pointers_after_failure() {
  if [[ -n "$old_current" ]]; then
    atomic_pointer "$CURRENT_LINK" "$old_current" || return 1
    [[ "$(read_pointer "$CURRENT_LINK")" == "$old_current" ]] || return 1
  elif [[ -L "$CURRENT_LINK" ]]; then
    rm -f -- "$CURRENT_LINK"
  fi
  if [[ -n "$old_previous" ]]; then
    atomic_pointer "$PREVIOUS_LINK" "$old_previous" || return 1
    [[ "$(read_pointer "$PREVIOUS_LINK")" == "$old_previous" ]] || return 1
  elif [[ -L "$PREVIOUS_LINK" ]]; then
    rm -f -- "$PREVIOUS_LINK"
  fi
}

restore_profile_dropin_after_failure() {
  [[ "$profile_dropin_changed" == true ]] || return 0
  if [[ "$profile_dropin_backup_exists" == true ]]; then
    mv -f -- "$profile_dropin_backup" "$PROFILE_DROPIN" || true
  else
    rm -f -- "$PROFILE_DROPIN"
  fi
  profile_dropin_changed=false
}

on_error() {
  local status=${1:-$?}
  failure_handled=true
  trap - ERR
  if [[ "$CONTROL_LAYOUT_CHANGED" == true ]]; then
    systemctl stop noyra >/dev/null 2>&1 || true
  fi
  # Revoke service-account access before any failure recovery restarts Noyra.
  cleanup_staging
  if [[ "$cleanup_failed" == true ]]; then
    echo 'Upgrade cleanup did not restore a safe backup boundary; leaving Noyra stopped.' >&2
    service_was_stopped=false
    status=1
  fi
  if [[ "$UPGRADE_COMPONENTS_CHANGED" == true ]]; then
    if ! noyra_upgrade_components_restore \
      "$UPGRADE_RUNNER" "$UPGRADE_PATH_UNIT" "$UPGRADE_RUNNER_UNIT" "$UPGRADE_RECOVER_UNIT" \
      "$UNIT_FILE" "$SIGNER_UNIT" "$STORAGE_DROPIN" \
      "$SOAK_COLLECTOR" "$SOAK_SERVICE_UNIT" "$SOAK_TIMER_UNIT" "${managed_unlock[@]}"; then
      upgrade_components_restored=false
      echo 'Failed to restore root upgrade components; Noyra will remain stopped.' >&2
      status=1
    fi
  fi
  if [[ "$MIGRATION_COMPONENTS_CHANGED" == true ]]; then
    if ! noyra_migration_components_restore \
      "$MIGRATION_RUNNER" "$MIGRATION_AGENT_UNIT" "$MIGRATION_RUNNER_UNIT" \
      "$TARGET_ACTIVATION_RUNNER" "$TARGET_ACTIVATION_UNIT" \
      "$TARGET_ACTIVATION_PATH_UNIT" "$TARGET_ACTIVATION_RECOVER_UNIT" "$MIGRATION_RUNNER_PY" \
      "$TARGET_ACTIVATION_TIMER_UNIT"; then
      migration_components_restored=false
      echo 'Failed to restore migration agent components; Noyra will remain stopped.' >&2
      status=1
    fi
  fi
  if ! noyra_control_layout_restore; then
    cleanup_failed=true
    service_was_stopped=false
    echo 'Control state could not be safely restored; retaining data and leaving Noyra stopped.' >&2
    status=1
  fi
  if [[ "$switched" == true ]]; then
    local restored=true
    # Never repoint current at a binary that cannot open the migrated data.
    # Keep the compatible release stopped for recovery; this is NOT readiness.
    if ! systemctl stop noyra >/dev/null 2>&1; then
      restored=false
      echo 'Could not stop the selected release. Check the service before recovery.' >&2
    elif [[ "$backup_restore_verified" == true && ! -f "$DATA_DIR/noyra.sqlite3" ]]; then
      restored=false
      database_recovery_required=true
      echo 'Migrated data is unavailable. Verify the mount before recovery.' >&2
    elif [[ -n "$old_current" && -f "$DATA_DIR/noyra.sqlite3" ]] &&
      ! verify_release_schema_contract "$RELEASES_DIR/$old_current"; then
      restored=false
      database_recovery_required=true
      echo 'Previous release failed the schema contract check after rollback assessment; leaving Noyra stopped.' >&2
      if [[ "$migration_completed" == true && "$backup_restore_verified" == true &&
            "$(read_pointer "$CURRENT_LINK")" == "$release_id" ]] &&
         verify_release_schema_contract "$RELEASES_DIR/$release_id"; then
        echo 'Migrated data matches the selected release. Verify service readiness before resuming.' >&2
      else
        echo 'Compatibility is unconfirmed. Inspect the verified backup before any restart.' >&2
      fi
    elif ! restore_pointers_after_failure; then
      restored=false
      echo 'Failed to restore the previous release pointers; service will remain stopped.' >&2
    fi
    if [[ "$upgrade_components_restored" != true || "$migration_components_restored" != true ]]; then
      restored=false
    fi
    restore_profile_dropin_after_failure
    if [[ "$service_active" == true && "$restored" == true && "$cleanup_failed" == false ]]; then
      systemctl daemon-reload >/dev/null 2>&1 || true
      systemctl start noyra >/dev/null 2>&1 || true
    fi
    if [[ "$restored" == true ]]; then
      echo "Upgrade failed after pointer switch; old release ${old_current:-unknown} was restored." >&2
    else
      echo 'Upgrade failed; inspect the selected release and database compatibility before restart.' >&2
    fi
    if [[ -n "$backup_path" ]]; then
      echo "The data backup is at ${backup_path}. Keep the service stopped until migration compatibility is confirmed; restore data manually if the new release ran migrations." >&2
    fi
  elif [[ "$release_published" == true ]]; then
    # Migrations can succeed before component publication fails. Never restart
    # schema-incompatible old code or discard the only compatible new runtime.
    local old_data_compatible=true
    if [[ "$migration_started" == true && ! -f "$DATA_DIR/noyra.sqlite3" ]]; then
      old_data_compatible=false
      database_recovery_required=true
      service_was_stopped=false
      echo 'Database unavailable after migration started; retaining both releases and leaving Noyra stopped.' >&2
    elif [[ "$migration_started" == true ]]; then
      if [[ -z "$old_current" ]] || ! verify_release_schema_contract "$RELEASES_DIR/$old_current"; then
        old_data_compatible=false
        database_recovery_required=true
        service_was_stopped=false
        echo 'Database may require the new schema; keeping the new release and leaving Noyra stopped. Restore a verified backup before starting incompatible old code.' >&2
      fi
    fi
    if [[ "$old_data_compatible" == true ]]; then
      local release_cleanup_safe=true cleanup_mounts mount_target
      # A filesystem boundary alone does not protect a same-device bind mount
      # or a mount covering the deletion operand itself. Refuse both before rm.
      if ! cleanup_mounts="$(findmnt --list --noheadings --raw --output TARGET)" || \
        [[ -z "$cleanup_mounts" ]]; then
        release_cleanup_safe=false
        echo 'Could not inspect release cleanup mounts; keeping the failed release.' >&2
      else
        while IFS= read -r mount_target; do
          # findmnt --raw escapes whitespace and backslashes as hexadecimal.
          printf -v mount_target '%b' "$mount_target"
          if [[ "$mount_target" == "$release_root" || "$mount_target" == "$release_root/"* ]]; then
            release_cleanup_safe=false
            echo "Mount at or below failed release; refusing cleanup: $release_root" >&2
            break
          fi
        done <<< "$cleanup_mounts"
      fi
      if [[ "$release_cleanup_safe" != true ]] || \
        ! rm -rf --one-file-system -- "$release_root"; then
        cleanup_failed=true
        service_was_stopped=false
        status=1
        echo 'Failed release cleanup is incomplete; leaving Noyra stopped. Inspect retained paths before retrying.' >&2
      fi
    fi
    if [[ "$legacy_moved" == true ]]; then
      mkdir -p -- "$RELEASES_DIR/$legacy_id"
      mv -- "$RELEASES_DIR/$legacy_id/.venv" "$INSTALL_DIR/.venv" || true
      rmdir -- "$RELEASES_DIR/$legacy_id" 2>/dev/null || true
      legacy_moved=false
    fi
    restore_profile_dropin_after_failure
    if [[ "$service_was_stopped" == true && "$upgrade_components_restored" == true && "$migration_components_restored" == true ]]; then
      systemctl start noyra >/dev/null 2>&1 || true
    fi
  elif [[ "$legacy_moved" == true ]]; then
    mkdir -p -- "$RELEASES_DIR/$legacy_id"
    mv -- "$RELEASES_DIR/$legacy_id/.venv" "$INSTALL_DIR/.venv" || true
    rmdir -- "$RELEASES_DIR/$legacy_id" 2>/dev/null || true
    legacy_moved=false
    restore_profile_dropin_after_failure
    if [[ "$service_was_stopped" == true && "$upgrade_components_restored" == true && "$migration_components_restored" == true ]]; then
      systemctl start noyra >/dev/null 2>&1 || true
    fi
  elif [[ "$service_was_stopped" == true && "$upgrade_components_restored" == true && "$migration_components_restored" == true ]]; then
    systemctl start noyra >/dev/null 2>&1 || true
  fi
  if [[ "${2:-}" != from-exit ]]; then exit "$status"; fi
  return "$status"
}
trap on_error ERR

install -d -o root -g root -m 0755 "$INSTALL_DIR" "$RELEASES_DIR"
validate_native_config_paths
ensure_storage_identity
if [[ -L "$LOCK_FILE" || ( -e "$LOCK_FILE" && ! -f "$LOCK_FILE" ) ]]; then
  echo "Installer lock is not a regular file: $LOCK_FILE" >&2
  exit 1
fi
if [[ ! -e "$LOCK_FILE" ]]; then
  install -o root -g root -m 0600 /dev/null "$LOCK_FILE"
else
  chown root:root "$LOCK_FILE"
  chmod 0600 "$LOCK_FILE"
fi
exec 9>"$LOCK_FILE"
flock -n 9 || { echo 'Another Noyra installation or rollback is already running.' >&2; exit 1; }

if [[ "$rollback" == true ]]; then
  old_current=""
  old_previous=""
  validate_pointer_path "$CURRENT_LINK"
  validate_pointer_path "$PREVIOUS_LINK"
  if [[ -L "$CURRENT_LINK" ]]; then old_current="$(read_pointer "$CURRENT_LINK")"; fi
  if [[ -L "$PREVIOUS_LINK" ]]; then old_previous="$(read_pointer "$PREVIOUS_LINK")"; fi
  [[ -n "$old_current" && -n "$old_previous" ]] || { echo 'No usable current and previous releases are available.' >&2; exit 1; }
  [[ "$old_current" != "$old_previous" ]] || { echo 'Current and previous releases are identical; refusing rollback.' >&2; exit 1; }
  install_phase=rollback_compatibility
  if [[ -f "$DATA_DIR/noyra.sqlite3" ]]; then
    verify_release_schema_contract "$RELEASES_DIR/$old_previous" || {
      echo 'Previous code is incompatible with current data. Restore a compatible cold backup using the recovery procedure; no code pointer was changed.' >&2
      exit 1
    }
  fi
  stop_old_service
  if [[ -f "$DATA_DIR/noyra.sqlite3" ]]; then
    verify_release_schema_contract "$RELEASES_DIR/$old_previous"
  fi
  install_phase=rollback_switch
  switched=true
  if [[ -n "$old_current" ]]; then
    atomic_pointer "$PREVIOUS_LINK" "$old_current"
  fi
  atomic_pointer "$CURRENT_LINK" "$old_previous"
  if [[ "$service_active" == true ]]; then
    if start_and_check; then
      readiness_verified=true
    else
      echo 'Rollback selected the previous code but readiness failed; service remains stopped.' >&2
      on_error 1
    fi
  fi
  install_phase=rollback_complete
  echo "Rolled back Noyra code to release: $old_previous"
  exit 0
fi

if [[ -z "$release_id" ]]; then
  commit="$(git -C "$SOURCE_DIR" rev-parse --verify --short=12 HEAD 2>/dev/null || true)"
  if [[ -n "$commit" ]]; then
    release_id="source-${commit}-$(date -u +%Y%m%d%H%M%S)"
  else
    release_id="source-$(date -u +%Y%m%d%H%M%S)-$$"
  fi
fi
source_sha=""
if command -v git >/dev/null 2>&1; then
  source_sha="$(git -C "$SOURCE_DIR" rev-parse --verify 'HEAD^{commit}' 2>/dev/null || true)"
  [[ "$source_sha" =~ ^[0-9a-f]{40,64}$ ]] || source_sha=""
fi
assert_safe_segment "$release_id" release_id
release_root="$RELEASES_DIR/$release_id"
if [[ -e "$release_root" || -L "$release_root" ]]; then
  release_id="${release_id}-$$-$RANDOM"
  assert_safe_segment "$release_id" release_id
  release_root="$RELEASES_DIR/$release_id"
fi
[[ ! -e "$release_root" && ! -L "$release_root" ]] || { echo "Release already exists: $release_id" >&2; exit 1; }

old_current=""
old_previous=""
validate_pointer_path "$CURRENT_LINK"
validate_pointer_path "$PREVIOUS_LINK"
if [[ -L "$CURRENT_LINK" ]]; then old_current="$(read_pointer "$CURRENT_LINK")"; fi
if [[ -L "$PREVIOUS_LINK" ]]; then old_previous="$(read_pointer "$PREVIOUS_LINK")"; fi
[[ -n "$old_current" || -z "$old_previous" ]] || {
  echo 'Previous release exists without a current release; refusing installation.' >&2
  exit 1
}
if [[ -z "$old_current" && -d "$INSTALL_DIR/.venv" ]]; then
  [[ ! -L "$INSTALL_DIR/.venv" ]] || { echo 'Legacy .venv symlink is unsupported; migrate it manually.' >&2; exit 1; }
  legacy_venv="$INSTALL_DIR/.venv"
fi
configured_cloud_bucket="$(env_value NOYRA_ARCHIVE_S3_BUCKET '')"
if [[ "$profile" == base && -n "$configured_cloud_bucket" ]]; then
  echo 'S3 archive is configured; install with --profile cloud instead of base.' >&2
  exit 1
fi
if [[ -n "$old_current" || -n "$legacy_venv" ]]; then
  command -v runuser >/dev/null 2>&1 || {
    echo 'runuser is required before stopping Noyra for the encrypted upgrade backup.' >&2
    exit 1
  }
  assert_absolute_backup_dir
fi
assert_absolute_backup_dir
ensure_backup_storage_identity
# This dependency-free space check runs before pip; the full storage/restore
# budget below uses the newly installed package, never system or previous code.
install_phase=bootstrap_space
python3 -I - "$RELEASES_DIR" <<'PY'
import shutil
import sys

if shutil.disk_usage(sys.argv[1]).free < 2_500_000_000:
    raise SystemExit("deployment_release_headroom_insufficient")
PY

# Pin all package, lockfile and deployment inputs before building. An ignored
# extra source file must never inherit HEAD's version or external-gate evidence.
if [[ -n "$source_sha" ]]; then
  install_phase=source_snapshot
  source_snapshot="$(mktemp -d "$RELEASES_DIR/.source-${release_id}.XXXXXX")"
  noyra_snapshot_release_source "$SOURCE_DIR" "$source_sha" "$source_snapshot"
  SOURCE_DIR="$source_snapshot"
fi

# Build at the final immutable path, but do not select it with current/previous
# until every check succeeds. Relocating a venv breaks generated entrypoints.
# cleanup_staging owns this unpublished path until publication below.
staging="$release_root"
install_phase=build_release
# Only public, root-owned program artifacts use 0022. Never widen data/key modes
# or recursively chmod a release (it may contain private deployment artifacts).
(
  trap - EXIT ERR
  umask 0022
  # The systemd upgrader protects /root, including pip's default wheel cache.
  export PIP_NO_CACHE_DIR=1
  python3 -m venv "$staging/.venv"
  "$staging/.venv/bin/python" -m pip install --require-hashes --requirement "$SOURCE_DIR/requirements.lock"
  if [[ "$profile" == cloud ]]; then
    "$staging/.venv/bin/python" -m pip install --require-hashes --requirement "$SOURCE_DIR/requirements-cloud.lock"
  fi
  "$staging/.venv/bin/python" -m pip install --no-deps --no-build-isolation "$SOURCE_DIR"
  "$staging/.venv/bin/python" -m pip check
  "$staging/.venv/bin/python" -c 'from noyra.service import ServiceSettings; assert ServiceSettings'
  noyra_install_release_scripts "$SOURCE_DIR" "$staging"
)
install_phase=service_user_import_staged
verify_service_user_import "$staging/.venv/bin/python"
install_phase=storage_preflight
"$staging/.venv/bin/python" -I "$SOURCE_DIR/scripts/deployment-maintenance.py" preflight \
  --releases "$RELEASES_DIR" --backups "$backup_dir" --data "$DATA_DIR"
install_phase=cold_backup
stop_old_service

# A cold encrypted backup is mandatory before replacing an active release.
if [[ -n "$old_current" || -n "$legacy_venv" ]]; then
  backup_keyring="$BACKUP_KEYRING"
  backup_data_root="$(env_value NOYRA_DATA_DIR "$DATA_DIR")"
  backup_at_rest_mode="$(env_value NOYRA_AT_REST_MODE required)"
  backup_backend="$(env_value NOYRA_VOLUME_ENCRYPTION_BACKEND auto)"
  backup_attestation="$(env_value NOYRA_VOLUME_ATTESTATION_PATH '')"
  if [[ -L "$backup_dir" || ( -e "$backup_dir" && ! -d "$backup_dir" ) ]]; then
    echo "Backup directory must be a real directory: $backup_dir" >&2
    false
  fi
  assert_stable_backup_dir
  chown root:root -- "$backup_dir"
  chmod 0700 -- "$backup_dir"
  [[ "$(stat -c '%u:%g:%a' -- "$backup_dir" 2>/dev/null || true)" == '0:0:700' ]] || false
  backup_device="$(stat -c '%d' -- "$backup_dir")"
  backup_inode="$(stat -c '%i' -- "$backup_dir")"
  noyra_uid="$(id -u noyra)"
  noyra_gid="$(id -g noyra)"
  [[ "$noyra_uid" != 0 && "$noyra_gid" != 0 ]] || {
    echo 'The noyra service account must use non-root UID and GID values.' >&2
    false
  }
  # A hard kill cannot run the EXIT trap; remove only our root-level staging
  # names bearing our root-owned marker before opening a new service-writable
  # staging directory.
  assert_backup_dir_identity
  cleanup_stale_backup_staging
  assert_backup_dir_identity
  assert_stable_backup_dir
  # The service needs directory traversal only while writing the per-run
  # staging directory. It never receives list or write access to the archive
  # directory itself, and cleanup restores the root-only contract.
  backup_dir_exposed=true
  chown "root:$noyra_gid" "$backup_dir"
  chmod 0710 "$backup_dir"
  assert_backup_dir_identity
  backup_staging="$(mktemp -d "$backup_dir/.noyra-staging.XXXXXX")"
  printf '%s\n' 'noyra-upgrade-staging-v1' > "$backup_staging/.noyra-staging-marker"
  chown root:root "$backup_staging/.noyra-staging-marker"
  chmod 0600 "$backup_staging/.noyra-staging-marker"
  backup_lock_path="$backup_staging/.noyra-staging.lock"
  install -o root -g root -m 0600 /dev/null -- "$backup_lock_path"
  chown "root:$noyra_gid" "$backup_staging"
  # The backup process fsyncs its parent directory after publishing the
  # encrypted file, so the service group needs read/write/execute here.
  # Marker and lock files remain root-only and the directory is removed or
  # returned to 0700 before the installer continues.
  chmod 1770 "$backup_staging"
  assert_backup_dir_identity
  backup_label="${old_current:-legacy}"
  backup_path="$backup_dir/noyra-${backup_label}-$(date -u +%Y%m%dT%H%M%SZ).noyra-backup"
  staged_backup="$backup_staging/backup.noyra-backup"
  # The staged runtime validates and can read both the existing and its own
  # control layout, including schema migrations performed during this run.
  backup_python="$staging/.venv/bin/python"
  [[ -x "$backup_python" ]] || { echo "Current release has no usable Python." >&2; false; }
  [[ "$backup_data_root" = "$DATA_DIR" ]] || {
    echo 'NOYRA_DATA_DIR must remain /var/lib/noyra for the native Ubuntu installer.' >&2
    false
  }
  [[ "$backup_keyring" = "$BACKUP_KEYRING" ]] || {
    echo 'NOYRA_BACKUP_KEYRING_PATH must remain /etc/noyra/backup-keyring.json for the native Ubuntu installer.' >&2
    false
  }
  ensure_backup_keyring "$backup_python"
  backup_env=(NOYRA_DATA_DIR="$backup_data_root" NOYRA_AT_REST_MODE="$backup_at_rest_mode" NOYRA_VOLUME_ENCRYPTION_BACKEND="$backup_backend" NOYRA_VOLUME_ATTESTATION_PATH="$backup_attestation" NOYRA_BACKUP_KEYRING_PATH="$backup_keyring")
  flock --exclusive -- "$backup_lock_path" runuser --user=noyra --group=noyra -- /usr/bin/env "${backup_env[@]}" "$backup_python" -m noyra backup --output "$staged_backup"
  chown root:root "$backup_staging"
  chmod 0700 "$backup_staging"
  [[ -f "$staged_backup" && ! -L "$staged_backup" ]] || {
    echo 'Encrypted upgrade backup did not produce a regular file.' >&2
    false
  }
  staged_metadata="$(stat -c '%u:%g:%a:%h:%d' -- "$staged_backup" 2>/dev/null || true)"
  [[ "$staged_metadata" == "$noyra_uid:$noyra_gid:600:1:$backup_device" ]] || {
    echo 'Encrypted upgrade backup ownership or inode metadata is unsafe.' >&2
    false
  }
  [[ ! -e "$backup_path" && ! -L "$backup_path" ]] || {
    echo "Backup destination already exists: $backup_path" >&2
    false
  }
  chown root:root "$staged_backup"
  chmod 0600 "$staged_backup"
  mv -Tf -- "$staged_backup" "$backup_path"
  rm -f -- "$backup_lock_path"
  backup_lock_path=""
  rm -f -- "$backup_staging/.noyra-staging-marker"
  rmdir -- "$backup_staging"
  backup_staging=""
  restore_backup_dir
  backup_dir_exposed=false
  sync -d "$backup_dir" 2>/dev/null || sync 2>/dev/null || true
  "$staging/.venv/bin/python" -I "$SOURCE_DIR/scripts/deployment-maintenance.py" verify-backup \
    --releases "$RELEASES_DIR" --backups "$backup_dir" --data "$DATA_DIR" --backup "$backup_path"
  backup_restore_verified=true
fi

"$staging/.venv/bin/python" - "$INSTALL_DIR" "$source_sha" "$staging" <<'PY'
import sys
from pathlib import Path
from noyra.core.release_assurance import controlled_text, verify_evidence
from noyra.core.types import strict_json_loads

install_root, sha, staging = sys.argv[1:]
evidence = Path(install_root) / "upgrade/verified" / sha / "external-gates.json"
if sha and evidence.exists():
    raw = controlled_text(evidence, maximum=256_000)
    key = controlled_text(Path("/etc/noyra/release-evidence-public-key"), maximum=128).strip()
    verify_evidence(strict_json_loads(raw), sha, key)
    output = Path(staging) / ".noyra-external-gates.json"
    output.write_text(raw, encoding="utf-8")
    output.chmod(0o644)
PY
"$staging/.venv/bin/python" - <<'PY'
import noyra
from noyra.service import ServiceSettings

assert noyra.__version__
assert ServiceSettings
PY
if [[ "$profile" == cloud ]]; then
  "$staging/.venv/bin/python" -c 'import boto3; assert boto3.__version__'
else
  if "$staging/.venv/bin/python" -c 'import boto3' >/dev/null 2>&1; then
    echo 'Base profile unexpectedly contains cloud dependency boto3.' >&2
    exit 1
  fi
fi

if [[ -n "$legacy_venv" ]]; then
  legacy_id="legacy-$(date -u +%Y%m%d%H%M%S)-$$"
  assert_safe_segment "$legacy_id" legacy_id
  mkdir -p -- "$RELEASES_DIR/$legacy_id"
  mv -- "$legacy_venv" "$RELEASES_DIR/$legacy_id/.venv"
  legacy_moved=true
  old_current="$legacy_id"
  legacy_venv=""
fi

# The environment already lives at its final path; publishing never moves it.
staging=""
release_published=true
if [[ -n "$source_sha" ]]; then
  printf '%s\n' "$source_sha" > "$release_root/.noyra-source-sha"
  chown root:root "$release_root/.noyra-source-sha"
  chmod 0644 "$release_root/.noyra-source-sha"
fi
chown -R root:root "$release_root"
chmod 0755 "$release_root" "$release_root/.venv" "$release_root/.venv/bin"

ensure_backup_keyring "$release_root/.venv/bin/python"

# Migrate the durable database while the old pointer is still intact.  A
# failed or partially applied migration must be checked against the old schema
# before any recovery restart; never overwrite durable data automatically.
install_phase=service_user_import
verify_service_user_import "$release_root/.venv/bin/python"
install_phase=migrate_database
migrate_database_before_switch
migration_completed=true

install_phase=publish_components
noyra_control_layout_snapshot "$DATA_DIR" \
  "$DATA_DIR/upgrade" "$DATA_DIR/upgrade/requests" "$DATA_DIR/upgrade/processing" \
  "$UPGRADE_HANDOFF_LOCK" "$DATA_DIR/upgrade/status.json" \
  "$DATA_DIR/migration" "$DATA_DIR/migration/source" "$DATA_DIR/migration/source/epoch" \
  "$DATA_DIR/migration/fences" "$DATA_DIR/migration/requests" "$DATA_DIR/migration/status" \
  "$DATA_DIR/migration/restored" \
  "$DATA_DIR/migration/target-activation" "$DATA_DIR/migration/target-activation/requests" \
  "$DATA_DIR/migration/target-activation/status" "$DATA_DIR/migration/target-activation/state" \
  "$DATA_DIR/migration/target-activation/state/rollback" \
  "$DATA_DIR/migration/target-activation/state/activations" \
  "$DATA_DIR/migration/target-activation/state/control.lock"
ensure_upgrade_state_layout
noyra_control_layout_record_file "$UPGRADE_HANDOFF_LOCK"

LIBEXEC_DIR=/usr/local/libexec
UPGRADE_RUNNER="$LIBEXEC_DIR/noyra-upgrade-runner.sh"
UPGRADE_COMPONENT_BACKUP_DIR="$INSTALL_DIR/.upgrade-components.$$.$RANDOM"
# Update only the stock pre-watcher helper. Keep local customizations intact.
if [[ -f "$UNLOCK_HELPER" && ! -L "$UNLOCK_HELPER" &&
      "$(stat -c '%u:%g:%a:%h' "$UNLOCK_HELPER")" == 0:0:755:1 &&
      "$(sha256sum "$UNLOCK_HELPER" | cut -d' ' -f1)" == d946b6a47a8d9c3f3c770a4d9b5b596d20893aca5274b57dc64fd180f3cf3faa ]]; then
  managed_unlock+=("$UNLOCK_HELPER")
fi
noyra_upgrade_components_snapshot \
  "$UPGRADE_COMPONENT_BACKUP_DIR" "$UPGRADE_RUNNER" "$UPGRADE_PATH_UNIT" \
  "$UPGRADE_RUNNER_UNIT" "$UPGRADE_RECOVER_UNIT" "$UNIT_FILE" "$SIGNER_UNIT" "$STORAGE_DROPIN" \
  "$SOAK_COLLECTOR" "$SOAK_SERVICE_UNIT" "$SOAK_TIMER_UNIT" "${managed_unlock[@]}"
noyra_upgrade_components_mark_changed
if (( ${#managed_unlock[@]} )); then
  install -o root -g root -m 0755 "$SOURCE_DIR/scripts/unlock-ubuntu-single-disk-storage.sh" "$UNLOCK_HELPER"
fi
systemctl stop noyra-soak.timer >/dev/null 2>&1 || true
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra.service" "$UNIT_FILE"
for upgrade_file in \
  "$UPGRADE_RUNNER" \
  "$UPGRADE_PATH_UNIT" \
  "$UPGRADE_RUNNER_UNIT" \
  "$UPGRADE_RECOVER_UNIT" \
  "$SIGNER_UNIT" \
  "$SOAK_COLLECTOR" \
  "$SOAK_SERVICE_UNIT" \
  "$SOAK_TIMER_UNIT"; do
  if [[ -L "$upgrade_file" || ( -e "$upgrade_file" && ! -f "$upgrade_file" ) ]]; then
    echo "Upgrade system file must be regular and not a symlink: $upgrade_file" >&2
    exit 1
  fi
done
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-signer.service" "$SIGNER_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/scripts/noyra-soak-collector.py" "$SOAK_COLLECTOR"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-soak.service" "$SOAK_SERVICE_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-soak.timer" "$SOAK_TIMER_UNIT"
# Older single-disk helpers installed a mountpoint condition here. The native
# service now validates storage explicitly and supports system-disk directories,
# so remove only this known generated drop-in.
if [[ -L "$STORAGE_DROPIN" || ( -e "$STORAGE_DROPIN" && ! -f "$STORAGE_DROPIN" ) ]]; then
  echo "Storage drop-in must be a regular file: $STORAGE_DROPIN" >&2
  on_error 1
fi
rm -f -- "$STORAGE_DROPIN"
install -d -o root -g root -m 0755 "$LIBEXEC_DIR"
install -o root -g root -m 0750 "$SOURCE_DIR/scripts/upgrade-ubuntu-runner.sh" "$UPGRADE_RUNNER"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-upgrade.path" "$UPGRADE_PATH_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-upgrade.service" "$UPGRADE_RUNNER_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-upgrade-recover.service" \
  "$UPGRADE_RECOVER_UNIT"
MIGRATION_COMPONENT_BACKUP_DIR="$INSTALL_DIR/.migration-components.$$.$RANDOM"
noyra_migration_components_snapshot \
  "$MIGRATION_COMPONENT_BACKUP_DIR" "$MIGRATION_RUNNER" "$MIGRATION_AGENT_UNIT" \
  "$MIGRATION_RUNNER_UNIT" "$TARGET_ACTIVATION_RUNNER" "$TARGET_ACTIVATION_UNIT" \
  "$TARGET_ACTIVATION_PATH_UNIT" "$TARGET_ACTIVATION_RECOVER_UNIT" "$MIGRATION_RUNNER_PY" \
  "$TARGET_ACTIVATION_TIMER_UNIT"
noyra_migration_components_mark_changed
for migration_file in "$MIGRATION_RUNNER" "$MIGRATION_AGENT_UNIT" "$MIGRATION_RUNNER_UNIT" \
  "$TARGET_ACTIVATION_RUNNER" "$TARGET_ACTIVATION_UNIT" "$TARGET_ACTIVATION_PATH_UNIT" \
  "$TARGET_ACTIVATION_RECOVER_UNIT" "$MIGRATION_RUNNER_PY" "$TARGET_ACTIVATION_TIMER_UNIT"; do
  if [[ -L "$migration_file" || ( -e "$migration_file" && ! -f "$migration_file" ) ]]; then
    echo "Migration system file must be regular and not a symlink: $migration_file" >&2
    exit 1
  fi
done
install -d -o root -g root -m 0755 "$LIBEXEC_DIR"
install -d -o root -g noyra -m 0750 "$CONFIG_DIR/migration"
install -d -o noyra -g noyra -m 0700 "$DATA_DIR/migration-agent"
install -d -o noyra -g noyra -m 0700 "$DATA_DIR/migration-agent/restored"
install -d -o root -g noyra -m 0750 "$DATA_DIR/migration"
install -d -o noyra -g noyra -m 0700 "$DATA_DIR/migration/source"
chown noyra:noyra "$DATA_DIR/migration/source"
chmod 0700 "$DATA_DIR/migration/source"
install -d -o root -g noyra -m 0750 "$DATA_DIR/migration/fences"
install -d -o noyra -g noyra -m 0700 "$DATA_DIR/migration/requests"
install -d -o root -g noyra -m 0750 "$DATA_DIR/migration/status"
install -d -o root -g noyra -m 0750 "$DATA_DIR/migration/restored"
install -d -o root -g noyra -m 0750 "$DATA_DIR/migration/target-activation"
install -d -o root -g noyra -m 0730 "$DATA_DIR/migration/target-activation/requests"
install -d -o root -g noyra -m 0750 "$DATA_DIR/migration/target-activation/status"
noyra_control_layout_prepare_activation_state "$DATA_DIR"
source_epoch_file="$DATA_DIR/migration/source/epoch"
if [[ -L "$source_epoch_file" || ( -e "$source_epoch_file" && ! -f "$source_epoch_file" ) ]]; then
  echo 'Migration source epoch must be a regular file and not a symlink' >&2
  on_error 1
fi
if [[ ! -e "$source_epoch_file" ]]; then
  source_epoch='uninitialized'
  if [[ -f "$DATA_DIR/noyra.sqlite3" ]]; then
    source_epoch="$($release_root/.venv/bin/python - "$DATA_DIR/noyra.sqlite3" <<'PY'
import sqlite3
import sys

try:
    with sqlite3.connect(sys.argv[1]) as connection:
        row = connection.execute(
            "SELECT version FROM runtime_state ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
except sqlite3.Error:
    row = None
print(f"runtime-{int(row[0])}" if row is not None else "uninitialized")
PY
)"
  fi
  printf '%s\n' "$source_epoch" | install -o noyra -g noyra -m 0600 /dev/stdin "$source_epoch_file"
else
  chown noyra:noyra "$source_epoch_file"
  chmod 0600 "$source_epoch_file"
fi
noyra_control_layout_record_file "$source_epoch_file"
if [[ -e "$CONFIG_DIR/migration/identity.json" || -L "$CONFIG_DIR/migration/identity.json" ]]; then
  if [[ -L "$CONFIG_DIR/migration/identity.json" || ! -f "$CONFIG_DIR/migration/identity.json" ]]; then
    echo 'Migration identity must be a regular file and not a symlink' >&2
    exit 1
  fi
  chown root:noyra "$CONFIG_DIR/migration/identity.json"
  chmod 0640 "$CONFIG_DIR/migration/identity.json"
fi
install -o root -g root -m 0750 "$SOURCE_DIR/scripts/noyra-migration-runner.sh" "$MIGRATION_RUNNER"
install -o root -g root -m 0750 "$SOURCE_DIR/scripts/noyra-migration-runner.py" "$MIGRATION_RUNNER_PY"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-migration-agent.service" "$MIGRATION_AGENT_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-migration-runner.service" "$MIGRATION_RUNNER_UNIT"
install -o root -g root -m 0750 "$SOURCE_DIR/scripts/noyra-target-activation-runner.py" "$TARGET_ACTIVATION_RUNNER"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-target-activation.service" "$TARGET_ACTIVATION_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-target-activation.path" "$TARGET_ACTIVATION_PATH_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-target-activation.timer" "$TARGET_ACTIVATION_TIMER_UNIT"
install -o root -g root -m 0644 "$SOURCE_DIR/deploy/systemd/noyra-target-activation-recover.service" "$TARGET_ACTIVATION_RECOVER_UNIT"
if [[ ! -f "$CONFIG_DIR/noyra.env" ]]; then
  install -o root -g noyra -m 0640 "$SOURCE_DIR/deploy/noyra.env.example" "$CONFIG_DIR/noyra.env"
fi
public_hash_key_file="$(env_value NOYRA_PUBLIC_HASH_KEY_FILE "$DATA_DIR/secrets/public-post-ip-hash.key")"
if [[ "$public_hash_key_file" == "$DATA_DIR/secrets/public-post-ip-hash.key" ]]; then
  if [[ -L "$public_hash_key_file" || ( -e "$public_hash_key_file" && ! -f "$public_hash_key_file" ) ]]; then
    echo 'Public anti-abuse hash key must be a regular file, not a symlink.' >&2
    on_error 1
  fi
  if [[ ! -e "$public_hash_key_file" ]]; then
    runuser --user=noyra --group=noyra -- "$release_root/.venv/bin/python" - "$public_hash_key_file" <<'PY'
import os
import secrets
import sys

path = os.fsencode(sys.argv[1])
descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    os.write(descriptor, secrets.token_urlsafe(48).encode("ascii"))
    os.fsync(descriptor)
finally:
    os.close(descriptor)
PY
  fi
  hash_key_metadata="$(stat -c '%U:%G:%a:%h' -- "$public_hash_key_file" 2>/dev/null || true)"
  [[ "$hash_key_metadata" == 'noyra:noyra:600:1' ]] || {
    echo 'Public anti-abuse hash key must be noyra:noyra mode 0600 and not hard-linked.' >&2
    on_error 1
  }
fi
if [[ -L "$PROFILE_DROPIN_DIR" ]]; then
  echo "Profile drop-in directory cannot be a symlink: $PROFILE_DROPIN_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0755 "$PROFILE_DROPIN_DIR"
if [[ -L "$PROFILE_DROPIN" ]]; then
  echo "Profile drop-in cannot be a symlink: $PROFILE_DROPIN" >&2
  exit 1
fi
if [[ -e "$PROFILE_DROPIN" ]]; then
  [[ -f "$PROFILE_DROPIN" ]] || { echo "Profile drop-in is not a regular file: $PROFILE_DROPIN" >&2; exit 1; }
  cp -- "$PROFILE_DROPIN" "$profile_dropin_backup"
  chown root:root "$profile_dropin_backup"
  chmod 0644 "$profile_dropin_backup"
  profile_dropin_backup_exists=true
fi
profile_dropin_tmp="$PROFILE_DROPIN.tmp.$$.$RANDOM"
printf '[Service]\nEnvironment=NOYRA_INSTALL_PROFILE=%s\n' "$profile" > "$profile_dropin_tmp"
chown root:root "$profile_dropin_tmp"
chmod 0644 "$profile_dropin_tmp"
mv -Tf -- "$profile_dropin_tmp" "$PROFILE_DROPIN"
profile_dropin_changed=true

install_phase=switch_release
switched=true
if [[ -n "$old_current" ]]; then
  # Record the rollback target before publishing current.
  atomic_pointer "$PREVIOUS_LINK" "$old_current"
fi
atomic_pointer "$CURRENT_LINK" "$release_id"

systemctl daemon-reload
systemctl enable noyra-upgrade-recover.service >/dev/null
systemctl enable --now noyra-upgrade.path >/dev/null
systemctl enable noyra-target-activation.path >/dev/null
systemctl restart noyra-target-activation.path
if [[ "$MIGRATION_AGENT_WAS_ENABLED" == true ]]; then
  systemctl enable noyra-migration-agent.service >/dev/null
  if [[ "$MIGRATION_AGENT_WAS_ACTIVE" == true ]]; then
    systemctl restart noyra-migration-agent.service
  fi
fi
if [[ "$(env_value NOYRA_PROFILE development)" == "production" ]]; then
  preflight_python="$INSTALL_DIR/current/.venv/bin/python"
  preflight_script="$INSTALL_DIR/current/scripts/preflight-production.py"
  [[ -x "$preflight_python" ]] || { echo 'Production preflight Python is missing.' >&2; on_error 1; }
  [[ -f "$preflight_script" ]] || { echo 'Production preflight script is missing.' >&2; on_error 1; }
  runuser --user=noyra --group=noyra -- "$preflight_python" "$preflight_script" \
    --env-file "$CONFIG_DIR/noyra.env" || {
    echo 'Production preflight failed; refusing to start the new release.' >&2
    on_error 1
  }
fi
if [[ "$service_active" == true || "$start_requested" == true ]]; then
  install_phase=start_and_readiness
  if start_and_check; then
    readiness_verified=true
  else
    echo 'New release failed readiness; assessing rollback compatibility.' >&2
    on_error 1
  fi
fi

soak_log_dir=/var/log/noyra
if [[ -L "$soak_log_dir" || ( -e "$soak_log_dir" && ! -d "$soak_log_dir" ) ]]; then
  echo 'Soak log directory must be a real directory.' >&2
  on_error 1
fi
if [[ -d "$soak_log_dir" ]]; then
  [[ "$(stat -c '%u:%g' -- "$soak_log_dir")" == "0:$(id -g noyra)" ]] || {
    echo 'Soak log directory has an unexpected owner.' >&2
    on_error 1
  }
  chmod 0750 "$soak_log_dir"
else
  install -d -o root -g noyra -m 0750 "$soak_log_dir"
fi
systemctl daemon-reload
systemctl enable --now noyra-soak.timer

write_recovery_manifest "$release_root/.venv/bin/python"

echo "Installed Noyra profile: $profile"
echo "Release: $release_id"
if [[ -n "$old_current" ]]; then
  echo "Previous release: $old_current"
fi
if [[ -n "$backup_path" ]]; then
  echo "Cold backup: $backup_path"
fi
echo "Recovery manifest: $RECOVERY_MANIFEST"
if [[ "$readiness_verified" == true ]]; then
  echo 'Service started and readiness passed.'
else
  echo 'Release and data installed; service intentionally left stopped. Readiness has NOT been verified.'
  echo 'Review /etc/noyra/noyra.env, then run: systemctl enable --now noyra'
fi
rm -f -- "$profile_dropin_backup"
noyra_upgrade_components_commit
noyra_migration_components_commit
CONTROL_LAYOUT_CHANGED=false
if [[ "$readiness_verified" == true ]]; then
  maintenance_backup=()
  if [[ -n "$backup_path" ]]; then maintenance_backup=(--backup "$backup_path"); fi
  "$release_root/.venv/bin/python" -I "$release_root/scripts/deployment-maintenance.py" mark-release \
    --releases "$RELEASES_DIR" --backups "$backup_dir" --release "$release_id" "${maintenance_backup[@]}" || \
    echo 'Release retention marker deferred; no unmarked artifacts will be removed.' >&2
  # Retention failures do not turn a successfully installed release into a rollback.
  "$release_root/.venv/bin/python" -I "$release_root/scripts/deployment-maintenance.py" gc \
    --releases "$RELEASES_DIR" --backups "$backup_dir" --apply --lock-fd 9 || \
    echo 'Deployment retention deferred; current and previous releases remain available.' >&2
fi

install_phase=complete
