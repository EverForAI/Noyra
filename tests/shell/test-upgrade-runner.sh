#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
runner="$root/scripts/upgrade-ubuntu-runner.sh"
[[ -f "$runner" ]] || fail 'upgrade runner is missing'

test_root="$(mktemp -d "${TMPDIR:-/tmp}/noyra-upgrade-runner.XXXXXX")"
cleanup() { rm -rf --one-file-system -- "$test_root"; }
trap cleanup EXIT

# Keep the fixture independent of host Git filters and line endings.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export NOYRA_UPGRADE_TEST_MODE=1
export NOYRA_UPGRADE_TEST_ROOT="$test_root"
export NOYRA_UPGRADE_TEST_REMOTE_URL="$test_root/origin.git"

git init --bare -q "$NOYRA_UPGRADE_TEST_REMOTE_URL"
work="$test_root/work"
git init -q "$work"
git -C "$work" config user.email 'noyra-test@example.invalid'
git -C "$work" config user.name 'Noyra runner test'
printf 'safe\n' > "$work/source.txt"
mkdir -p "$work/scripts"
cat > "$work/scripts/install-ubuntu.sh" <<'INSTALLER'
#!/usr/bin/env bash
set -euo pipefail
[[ "$1" == --profile && "$2" == base ]]
[[ "$3" == --release-id && "$4" =~ ^github-[0-9a-f]{7}-[0-9]{14}$ ]]
printf '%s\n' "$4" >> "$NOYRA_UPGRADE_TEST_ROOT/installer.called"
mkdir -p "$NOYRA_UPGRADE_TEST_ROOT/opt/noyra/releases"
if [[ "${NOYRA_UPGRADE_TEST_INSTALL_DELAY:-0}" == 1 ]]; then sleep 2; fi
release="$NOYRA_UPGRADE_TEST_ROOT/opt/noyra/releases/$4"
mkdir "$release"
printf '%s\n' "$NOYRA_UPGRADE_TEST_TARGET_SHA" > "$release/.noyra-source-sha"
if [[ "${NOYRA_UPGRADE_TEST_READY:-0}" == 1 ]]; then
  printf '%s\n' '{"format":"noyra-verified-install/v1","readiness":"passed"}' > \
    "$release/.noyra-verified-install.json"
fi
ln -sfn "releases/$4" "$NOYRA_UPGRADE_TEST_ROOT/opt/noyra/current"
INSTALLER
chmod 0755 "$work/scripts/install-ubuntu.sh"
git -C "$work" add source.txt scripts/install-ubuntu.sh
git -C "$work" commit -qm 'safe update'
target_sha="$(git -C "$work" rev-parse HEAD)"
git -C "$work" branch -M main
git -C "$work" remote add origin "$NOYRA_UPGRADE_TEST_REMOTE_URL"
git -C "$work" push -q -u origin main

source="$test_root/source"
mkdir -p "$test_root/bin"

cat > "$test_root/bin/curl" <<'CURL'
#!/usr/bin/env bash
echo 200
CURL
chmod 0755 "$test_root/bin/curl"
export PATH="$test_root/bin:$PATH"
export NOYRA_UPGRADE_TEST_TARGET_SHA="$target_sha"

request_dir="$test_root/state/requests"
mkdir -p "$request_dir"
handoff_lock="$test_root/state/manager.lock"
: > "$handoff_lock"
write_request() {
  local sha="$1" task="$2"
  printf '{"task_id":"%s","target_sha":"%s","requested_at":"2026-10-01T00:00:00Z"}\n' \
    "$task" "$sha" > "$request_dir/pending.json"
}

write_request "$target_sha" 'task-valid-0001'
export NOYRA_UPGRADE_TEST_INSTALL_DELAY=1
export NOYRA_UPGRADE_TEST_READY=1
exec 8>"$handoff_lock"
flock -x 8
bash "$runner" &
runner_pid=$!
sleep 0.25
if [[ ! -f "$request_dir/pending.json" ]]; then
  flock -u 8
  wait "$runner_pid" || true
  fail 'runner consumed a request while the manager handoff lock was held'
fi
flock -u 8
exec 8>&-
for _ in $(seq 1 40); do
  [[ -f "$test_root/state/status.json" ]] && break
  sleep 0.05
done
[[ -f "$test_root/state/status.json" ]] || fail 'runner did not publish initial status'
status="$(cat "$test_root/state/status.json")"
[[ "$status" == *'"status":"running"'* ]] || fail 'runner did not expose running state'
# A duplicate activation while the installer runs must not start a second one.
bash "$runner"
status="$(cat "$test_root/state/status.json")"
[[ "$status" == *'"status":"running"'* ]] || fail 'duplicate activation changed the running status'
wait "$runner_pid"
status="$(cat "$test_root/state/status.json")"
[[ "$status" == *'"status":"completed"'* ]] || fail 'runner did not complete status'
[[ "$status" == *'"phase":"readiness_verified"'* ]] || fail 'runner did not report verified readiness'
[[ ! -e "$request_dir/pending.json" ]] || fail 'runner did not consume the request'
[[ -f "$test_root/installer.called" ]] || fail 'runner did not invoke the fixed installer'
[[ "$(wc -l < "$test_root/installer.called")" -eq 1 ]] || fail 'runner started more than one installer'
[[ "$(stat -c '%a' "$source/.git")" == 755 ]] || \
  fail 'root-owned source metadata is not readable by the application account'
[[ "$(stat -c '%a' "$source/.git/config")" == 644 ]] || \
  fail 'root-owned source metadata files are not readable by the application account'

# The second install is intentionally left stopped. The marker on the earlier
# release, even for the same commit, cannot verify the newly selected release.
# Release names have one-second timestamp precision; ensure the isolated fixture
# allocates a distinct directory for the second invocation.
sleep 1
write_request "$target_sha" 'task-stopped-0002'
NOYRA_UPGRADE_TEST_INSTALL_DELAY=0 NOYRA_UPGRADE_TEST_READY=0 bash "$runner"
status="$(cat "$test_root/state/status.json")"
[[ "$status" == *'"status":"completed"'* ]] || fail 'runner did not complete the stopped install'
[[ "$status" == *'"phase":"installed_not_verified"'* ]] || \
  fail 'runner reported readiness without evidence for the selected release'
[[ "$status" == *'"error_code":null'* ]] || fail 'stopped install was reported as an error'

# SHA validation happens before Git or the installer; metacharacters remain data.
rm -f "$test_root/installer.called"
injection_marker="$test_root/injection-ran"
write_request "\$(touch $injection_marker)" 'task-malicious-01'
if bash "$runner"; then fail 'runner accepted an invalid SHA'; fi
[[ ! -e "$injection_marker" ]] || fail 'request text was evaluated by a shell'
[[ ! -e "$test_root/installer.called" ]] || fail 'invalid SHA reached installer'
status="$(cat "$test_root/state/status.json")"
[[ "$status" == *'"status":"failed"'* ]] || fail 'invalid request did not publish failed state'
[[ "$status" == *'"error_code":"upgrade_target_invalid"'* ]] || \
  fail 'invalid request exposed an unstable error code'

# The root runner accepts only the official repository and is installed as a
# fixed systemd path/service pair without inheriting the application's secrets.
path_unit="$root/deploy/systemd/noyra-upgrade.path"
service_unit="$root/deploy/systemd/noyra-upgrade.service"
recover_unit="$root/deploy/systemd/noyra-upgrade-recover.service"
[[ -f "$path_unit" && -f "$service_unit" && -f "$recover_unit" ]] || \
  fail 'systemd trigger and recovery units are missing'
grep -Fq 'PathExists=/var/lib/noyra/upgrade/requests/pending.json' "$path_unit" || \
  fail 'systemd path trigger is not fixed to the pending request'
grep -Fq 'ExecStart=/usr/local/libexec/noyra-upgrade-runner.sh' "$service_unit" || \
  fail 'systemd runner executable is not fixed'
! grep -Eq 'EnvironmentFile=.*noyra\.env' "$service_unit" || \
  fail 'privileged runner inherits Noyra secrets'
grep -Fq 'ExecStart=/usr/local/libexec/noyra-upgrade-runner.sh --recover-only' "$recover_unit" || \
  fail 'boot recovery is not wired to the fixed runner'
grep -Fq '/etc/noyra/storage-identity.conf' "$runner" || \
  fail 'boot recovery does not honor the external storage identity'

# On boot, a persisted active task becomes a stable interrupted status.
printf '{"task_id":"task-reboot-0001","status":"running","target_sha":"%s","started_at":"2026-10-01T00:00:00Z"}\n' \
  "$target_sha" > "$test_root/state/status.json"
bash "$runner" --recover-only
status="$(cat "$test_root/state/status.json")"
[[ "$status" == *'"status":"interrupted"'* ]] || fail 'boot recovery did not mark the interrupted task'
[[ "$status" == *'"error_code":"upgrade_interrupted"'* ]] || \
  fail 'boot recovery did not use the stable interrupted code'
recovered_status="$status"
bash "$runner" --recover-only
[[ "$(cat "$test_root/state/status.json")" == "$recovered_status" ]] || \
  fail 'repeated boot recovery changed an already interrupted task'

# The persisted data mount identity is checked against the current source,
# rather than merely checking that the mountpoint exists.
identity_root="$test_root/identity"
mkdir -p "$identity_root" "$test_root/storage-bin" "$test_root/data"
cat > "$identity_root/storage-identity.conf" <<IDENTITY
NOYRA_STORAGE_IDENTITY_FORMAT=noyra-storage-identity/v1
NOYRA_STORAGE_DATA_DIR=$test_root/data
NOYRA_STORAGE_MODE=dedicated_mount
NOYRA_STORAGE_SOURCE=/dev/expected
IDENTITY
cat > "$test_root/storage-bin/mountpoint" <<'MOUNTPOINT'
#!/usr/bin/env bash
exit 0
MOUNTPOINT
cat > "$test_root/storage-bin/findmnt" <<'FINDMNT'
#!/usr/bin/env bash
printf '%s %s\n' "${NOYRA_TEST_MOUNT_SOURCE:-/dev/expected}" "$NOYRA_TEST_MOUNT_TARGET"
FINDMNT
cat > "$test_root/storage-bin/stat" <<'STAT'
#!/usr/bin/env bash
if [[ "${*: -1}" == "$NOYRA_TEST_IDENTITY_PATH" ]]; then
  printf '%s\n' "${NOYRA_TEST_IDENTITY_METADATA:-0:1:640}"
else
  exec /usr/bin/stat "$@"
fi
STAT
chmod 0755 "$test_root/storage-bin/mountpoint" "$test_root/storage-bin/findmnt" \
  "$test_root/storage-bin/stat"
storage_function="$(sed -n '/^storage_identity_mount_available()/,/^ensure_native_storage_layout()/ { /^ensure_native_storage_layout()/d; p; }' "$runner")"
PATH="$test_root/storage-bin:$PATH" \
NOYRA_TEST_MOUNT_TARGET="$test_root/data" \
NOYRA_UPGRADE_TEST_IDENTITY_ROOT="$identity_root" \
NOYRA_TEST_IDENTITY_PATH="$identity_root/storage-identity.conf" \
bash -c "$storage_function; TEST_MODE=true; storage_identity_mount_available \"\$1\"" bash "$test_root/data" || \
  fail 'runner rejected the expected storage source'
if PATH="$test_root/storage-bin:$PATH" \
  NOYRA_TEST_MOUNT_SOURCE=/dev/wrong \
  NOYRA_TEST_MOUNT_TARGET="$test_root/data" \
  NOYRA_UPGRADE_TEST_IDENTITY_ROOT="$identity_root" \
  NOYRA_TEST_IDENTITY_PATH="$identity_root/storage-identity.conf" \
  bash -c "$storage_function; TEST_MODE=true; storage_identity_mount_available \"\$1\"" bash "$test_root/data"; then
  fail 'runner accepted a wrong storage source'
fi
for metadata in 1000:1:640 0:2:640 0:1:660 0:1:646; do
  if PATH="$test_root/storage-bin:$PATH" \
    NOYRA_TEST_IDENTITY_METADATA="$metadata" \
    NOYRA_TEST_MOUNT_TARGET="$test_root/data" \
    NOYRA_UPGRADE_TEST_IDENTITY_ROOT="$identity_root" \
    NOYRA_TEST_IDENTITY_PATH="$identity_root/storage-identity.conf" \
    bash -c "$storage_function; TEST_MODE=true; storage_identity_mount_available \"\$1\"" bash "$test_root/data"; then
    fail "runner accepted unsafe identity metadata: $metadata"
  fi
done

# A missing test storage root is an explicit skipped recovery, not a generic
# runner failure, and the recovery path must not recreate the directory.
rm -rf -- "$test_root/state"
bash "$runner" --recover-only
[[ ! -e "$test_root/state" ]] || fail 'recovery recreated unavailable storage'

# A root status refresh under umask 0027 must not replace the shared index.
(
  source "$root/scripts/lib/release-source.sh"
  umask 0027
  mkdir "$test_root/snapshot"
  chmod 0644 "$work/.git/index"
  touch -d '2001-01-01' "$work/source.txt"
  before="$(stat -c '%i:%a' "$work/.git/index")"
  noyra_snapshot_release_source "$work" "$(git -C "$work" rev-parse HEAD)" "$test_root/snapshot"
  [[ "$(stat -c '%i:%a' "$work/.git/index")" == "$before" ]] || fail 'snapshot replaced the shared Git index'
)

# Run the real readiness loop against a virtual clock without a system service.
(
  source <(sed -n '/^start_and_check() {$/,/^}$/p' "$root/scripts/install-ubuntu.sh")
  env_value() { echo 8765; }
  systemctl() { return 0; }
  SECONDS=0
  sleep() { SECONDS=$((SECONDS + 10)); }
  curl() { if (( SECONDS < 90 )); then echo 503; else echo 200; fi; }
  unset NOYRA_READY_TIMEOUT_SECONDS
  source <(sed -n '/^ready_timeout=/p' "$root/scripts/install-ubuntu.sh")
  [[ "$ready_timeout" -ge 300 ]] || fail 'default budget cannot cover a cold recheck'
  start_and_check || fail 'delayed integrity recovery failed'
  ready_timeout=2
  curl() { echo 302; }
  if start_and_check 2>/dev/null; then fail 'redirect counted as ready'; fi
  systemctl() { return 1; }
  curl() { echo 200; }
  if start_and_check; then fail 'start failure counted as ready'; fi
)

# Exercise actual error handling without touching real service units or pointers.
for mode in compatible incompatible unavailable stop_failed; do
  (
    source <(sed -n '/^on_error() {$/,/^}$/p' "$root/scripts/install-ubuntu.sh")
    CONTROL_LAYOUT_CHANGED=false UPGRADE_COMPONENTS_CHANGED=false MIGRATION_COMPONENTS_CHANGED=false
    cleanup_failed=false switched=true old_current=old release_id=new service_active=true
    migration_completed=true backup_restore_verified=true backup_path=verified
    upgrade_components_restored=true migration_components_restored=true
    database_recovery_required=false DATA_DIR="$test_root/db-$mode" RELEASES_DIR="$test_root/releases"
    mkdir "$DATA_DIR"
    if [[ "$mode" != unavailable ]]; then touch "$DATA_DIR/noyra.sqlite3"; fi
    cleanup_staging() { :; }
    noyra_control_layout_restore() { :; }
    restore_profile_dropin_after_failure() { :; }
    read_pointer() { echo new; }
    CURRENT_LINK=unused
    verify_release_schema_contract() { [[ "$mode" == compatible || "$1" == "$RELEASES_DIR/new" ]]; }
    restore_pointers_after_failure() { touch "$DATA_DIR/switched"; }
    systemctl() {
      if [[ "$1" == stop && "$mode" == stop_failed ]]; then return 1; fi
      if [[ "$1" == start ]]; then touch "$DATA_DIR/started"; fi
    }
    on_error 17 from-exit 2>/dev/null && fail 'failure became success' || [[ $? == 17 ]]
    if [[ "$mode" == compatible ]]; then
      [[ -f "$DATA_DIR/switched" && -f "$DATA_DIR/started" ]] || fail 'compatible rollback missing'
    else
      [[ ! -e "$DATA_DIR/switched" && ! -e "$DATA_DIR/started" ]] || fail 'unsafe rollback'
      [[ "$mode" == stop_failed || "$database_recovery_required" == true ]] || fail 'missing recovery flag'
    fi
  )
done

echo 'upgrade runner contract checks passed'
