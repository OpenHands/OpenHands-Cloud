#!/usr/bin/env bash
# Opt-in Sysbox support for AKS. Runs on the host of a dedicated Ubuntu 24.04 node
# (nsenter from the sysbox-aks-eval DaemonSet; see README.md). It installs Sysbox
# from staged nestybox artifacts and registers sysbox-runc with the node's
# containerd 2.x through reconcile_containerd.py.
#
# This is not the k0s path in charts/infra/files/install-sysbox.sh: AKS has no
# drop-in watcher, so this script edits /etc/containerd/config.toml through one
# managed block and restarts containerd itself.
#
# States, all fail closed (the scheduling gate stays shut):
#   refused   unknown or mixed host state, or containerd's dump of the
#             candidate lacks sysbox-runc. These checks run before any host
#             change; the pod retries with backoff, read-only
#   failed    runtime did not register within the bound. Rollback removes the
#             block, checks the restored bytes against the expected sha256,
#             restarts containerd and probes live CRI and service health, all
#             within bounds. FAILED records each stage (restore, restart, probe)
#             and says result=recovered only if all three passed;
#             result=recovered-not-durable if the restored bytes are live but
#             their directory fsync failed; otherwise result=unrecovered. If
#             apply failed before any restart, containerd never loaded the
#             candidate and is proved through the live CRI instead of
#             restarted. Either way later runs do nothing until the node is
#             replaced
#   verified  /run/openhands-sysbox-aks/verified exists; the node-gate container
#             also needs kubelet to report the handler before opening the gate
#
# Runtime guard: containerd's BinaryName for sysbox-runc is the root-owned
# wrapper GUARD (sysbox-runc-guard.sh). Until `verified` exists for the
# current boot, it refuses create/run/restore/start before the real
# /usr/bin/sysbox-runc runs, and passes discovery (features, --version), state
# and cleanup through. /run is tmpfs, so after a reboot every Sysbox workload
# start fails on this node until this script has verified the new boot. It is
# deleted at the start of every run and on drift, so the same holds then.
set -euo pipefail

SYSBOX_VERSION="${SYSBOX_VERSION:?}"
RUN_DIR=/run/openhands-sysbox-aks
STAGE="$RUN_DIR/stage"
STATE_DIR=/var/lib/openhands-sysbox-aks
VERIFIED="$RUN_DIR/verified"
FAILED="$STATE_DIR/FAILED"
CONFIG=/etc/containerd/config.toml
GUARD=/usr/local/sbin/openhands-sysbox-runc-guard
GUARD_SRC="$STAGE/sysbox-runc-guard.sh"
RECONCILE=(python3 -I "$STAGE/reconcile_containerd.py" --config "$CONFIG" --state-dir "$STATE_DIR")
REGISTER_TIMEOUT_SECONDS="${REGISTER_TIMEOUT_SECONDS:-120}"
RESTART_TIMEOUT_SECONDS="${RESTART_TIMEOUT_SECONDS:-120}"
ROLLBACK_PROBE_TIMEOUT_SECONDS="${ROLLBACK_PROBE_TIMEOUT_SECONDS:-120}"
POLL_SECONDS="${POLL_SECONDS:-3}"
# Unchanged config: re-probe a running containerd this long before restarting it.
UNCHANGED_PROBE_SECONDS="${UNCHANGED_PROBE_SECONDS:-15}"

log() { echo "==> $*"; }
refuse() { echo "REFUSED: $*" >&2; exit 1; }

umask 022

# --- path safety: checked before anything is written ------------------------
# A directory is trusted only if it is a real directory (not a symlink), owned
# by root, and not writable by group or other, and so is every ancestor up to
# TRUST_TOP. Nothing is re-owned or re-permissioned to make a check pass: an
# unexpected state is refused and left as found.
TRUST_TOP=/
secure_dir() {
  local meta
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  meta="$(stat -c '%u %a' -- "$1" 2>/dev/null)" || return 1
  [ "${meta%% *}" = 0 ] && [ $(( 0${meta##* } & 022 )) -eq 0 ]
}
secure_chain() {
  local d="$1"
  while :; do
    secure_dir "$d" || return 1
    if [ "$d" = "$TRUST_TOP" ] || [ "$d" = / ]; then return 0; fi
    d="${d%/*}"; d="${d:-/}"
  done
}
# The runtime guard trusts `verified` only as a root-owned file that group and
# other cannot write, in a directory with the same properties. kubelet creates
# RUN_DIR (hostPath DirectoryOrCreate) as root 0755; anything else is refused
# here. The guard refuses the same states on its own, so refusing before the
# stale receipt is removed still fails closed.
secure_chain "$RUN_DIR" || refuse "$RUN_DIR (or a parent) is a symlink, not root-owned, or writable by group/other"
secure_dir "$STAGE" || refuse "$STAGE is a symlink, not root-owned, or writable by group/other"
rm -f "$VERIFIED"
mkdir -p "$STATE_DIR" && chmod 0700 "$STATE_DIR"
[ ! -e "$FAILED" ] || { cat "$FAILED" >&2; refuse "an earlier run failed and rolled back on this node; replace the node"; }

# --- host identity: only the evaluated platform ------------------------------
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = "24.04" ] || refuse "host is ${PRETTY_NAME:-unknown}, not Ubuntu 24.04"
systemctl is-active --quiet containerd || refuse "containerd.service is not active"
ctr_version="$(containerd --version 2>/dev/null || true)"
[[ "$ctr_version" =~ [[:space:]]v?2\.[0-9]+\.[0-9]+ ]] || refuse "containerd 2.x required, found: ${ctr_version:-none}"
command -v crictl >/dev/null || refuse "crictl not found on host"
python3 -I -c 'import tomllib' 2>/dev/null || refuse "host python3 with tomllib (>= 3.11) is required"
log "host: $PRETTY_NAME, $ctr_version"

# --- refuse unknown containerd state BEFORE installing anything -------------
set +e; "${RECONCILE[@]}" plan; rc=$?; set -e
case "$rc" in 0|10) ;; *) refuse "containerd config is not in a state this helper owns (plan exit $rc)";; esac

# --- check containerd's own reading of the candidate before replacing -------
# `containerd config dump` loads the candidate the way the daemon would. A
# version = 2 file is migrated first, so this shows where sysbox-runc really
# lands. The live file is untouched if this fails.
candidate="$STATE_DIR/candidate-config.toml"
set +e; "${RECONCILE[@]}" render --out "$candidate"; rc=$?; set -e
case "$rc" in 0|10) ;; *) refuse "could not render candidate config (exit $rc)";; esac
containerd --config "$candidate" config dump > "$STATE_DIR/candidate-dump.toml" \
  || refuse "containerd cannot load the candidate config"
python3 -I "$STAGE/reconcile_containerd.py" verify-dump < "$STATE_DIR/candidate-dump.toml" \
  || refuse "containerd would not register sysbox-runc from the candidate config"
rm -f "$candidate"

# --- prerequisites (shared, distro-neutral chart check) ----------------------
if ! bash "$STAGE/check-sysbox-host.sh"; then
  [ "${INSTALL_MISSING_HOST_PACKAGES:-false}" = true ] || refuse "Sysbox host prerequisites missing"
  log "installing missing prerequisite packages (rsync fuse3) on this eval node"
  DEBIAN_FRONTEND=noninteractive timeout 300 apt-get install -y --no-install-recommends rsync fuse3
  bash "$STAGE/check-sysbox-host.sh" || refuse "Sysbox host prerequisites still missing"
fi

# --- install Sysbox from staged artifacts (mirrors the chart installer) ------
[ -f "$STAGE/bin/sysbox-runc" ] || refuse "staged sysbox binaries missing in $STAGE/bin"
cur="$(sysbox-runc --version 2>/dev/null | awk '/^[[:space:]]*version:/ {print $2}' || true)"
if [ "$cur" = "$SYSBOX_VERSION" ] && systemctl is-active --quiet sysbox-mgr && systemctl is-active --quiet sysbox-fs; then
  log "sysbox $SYSBOX_VERSION already installed and active"
else
  log "installing sysbox $SYSBOX_VERSION (found: ${cur:-none})"
  systemctl stop sysbox 2>/dev/null || true
  install -m 0755 "$STAGE/bin/sysbox-mgr" "$STAGE/bin/sysbox-fs" "$STAGE/bin/sysbox-runc" /usr/bin/
  install -D -m 0644 "$STAGE/systemd/99-sysbox-sysctl.conf" /etc/sysctl.d/99-sysbox-sysctl.conf
  install -D -m 0644 "$STAGE/systemd/50-sysbox-mod.conf" /etc/modules-load.d/50-sysbox-mod.conf
  sysctl -e -p /etc/sysctl.d/99-sysbox-sysctl.conf || true
  modprobe configfs 2>/dev/null || true
  install -m 0644 "$STAGE/systemd/sysbox.service" "$STAGE/systemd/sysbox-mgr.service" \
    "$STAGE/systemd/sysbox-fs.service" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable sysbox.service sysbox-mgr.service sysbox-fs.service
  systemctl restart sysbox
fi
systemctl is-active --quiet sysbox-mgr || refuse "sysbox-mgr not active"
systemctl is-active --quiet sysbox-fs || refuse "sysbox-fs not active"

# --- runtime guard: must be in place before BinaryName points at it ---------
# Root-owned, 0755, byte-identical to the staged copy, in a directory chain
# only root can write. The directory is checked BEFORE anything is written to
# it; an insecure or symlinked directory is refused and left untouched. The
# copy goes to a unique temp file in the same directory and is renamed over
# the guard, so a concurrent shim never sees a partial file; a failed install
# removes its temp file.
GUARD_DIR="${GUARD%/*}"
guard_intact() {
  secure_chain "$GUARD_DIR" && [ -f "$GUARD" ] && [ ! -L "$GUARD" ] && cmp -s "$GUARD_SRC" "$GUARD" \
    && [ "$(stat -c '%u %g %a' -- "$GUARD")" = "0 0 755" ]
}
install_guard() {
  local tmp
  tmp="$(mktemp -- "$GUARD_DIR/.openhands-sysbox-runc-guard.XXXXXX")" || return 1
  if cat -- "$GUARD_SRC" > "$tmp" && chown root:root -- "$tmp" && chmod 0755 -- "$tmp" \
      && cmp -s -- "$GUARD_SRC" "$tmp" && mv -fT -- "$tmp" "$GUARD"; then
    return 0
  fi
  rm -f -- "$tmp"
  return 1
}
[ -f "$GUARD_SRC" ] && [ ! -L "$GUARD_SRC" ] || refuse "staged runtime guard missing in $STAGE"
if ! guard_intact; then
  if [ -e "$GUARD_DIR" ] || [ -L "$GUARD_DIR" ]; then
    secure_chain "$GUARD_DIR" \
      || refuse "$GUARD_DIR (or a parent) is a symlink, not root-owned, or writable by group/other; runtime guard not written"
  else
    secure_chain "${GUARD_DIR%/*}" || refuse "parent of $GUARD_DIR is not a secure root-owned directory; not creating it"
    install -d -o root -g root -m 0755 -- "$GUARD_DIR"
  fi
  log "installing runtime guard $GUARD"
  install_guard || refuse "could not install the runtime guard at $GUARD (temp file removed)"
fi
guard_intact || refuse "runtime guard $GUARD is not a root-owned 0755 copy of the staged guard"

# --- register the runtime; bounded wait; roll back on failure ----------------
# Every CRI call is bounded: crictl's own deadline plus an outer timeout.
cri_info() { timeout 20 crictl --runtime-endpoint unix:///run/containerd/containerd.sock --timeout 15s info 2>/dev/null; }
registered() {
  systemctl is-active --quiet containerd \
    && cri_info | python3 -I "$STAGE/reconcile_containerd.py" verify-cri
}
wait_registered() {
  local deadline=$((SECONDS + ${1:-$REGISTER_TIMEOUT_SECONDS}))
  while [ "$SECONDS" -lt "$deadline" ]; do registered && return 0; sleep "$POLL_SECONDS"; done
  return 1
}
# Recovered means: containerd and kubelet active, and the live CRI ready with
# runc and without sysbox-runc. A service that is merely "active" is not enough.
restored_healthy() {
  systemctl is-active --quiet containerd && systemctl is-active --quiet kubelet \
    && cri_info | python3 -I "$STAGE/reconcile_containerd.py" verify-cri-restored >/dev/null
}
# Rollback before any restart: give the running containerd a short bound to
# answer the CRI probe for the pre-apply state.
wait_restored_briefly() {
  local deadline=$((SECONDS + UNCHANGED_PROBE_SECONDS))
  while [ "$SECONDS" -lt "$deadline" ]; do restored_healthy && return 0; sleep "$POLL_SECONDS"; done
  return 1
}
wait_restored() {
  local deadline=$((SECONDS + ROLLBACK_PROBE_TIMEOUT_SECONDS))
  while [ "$SECONDS" -lt "$deadline" ]; do restored_healthy && return 0; sleep "$POLL_SECONDS"; done
  return 1
}
# Never fails (set -e/pipefail): an unreadable or missing file is "unreadable".
config_sha() {
  local out
  if out="$(sha256sum "$CONFIG" 2>/dev/null)" && [ -n "$out" ]; then echo "${out%% *}"; else echo unreadable; fi
}
write_failed() {  # cause result restore restart probe actual
  printf 'time=%s cause="%s" result=%s restore=%s restart=%s probe=%s expected_sha256=%s actual_sha256=%s\n' \
    "$(date -u +%FT%TZ)" "$1" "$2" "$3" "$4" "$5" "$EXPECTED_RESTORED_SHA256" "$6" > "$FAILED"
}

# Roll back after a failed registration. Each stage is checked and recorded
# separately, and "recovered" is written only when all of them pass.
# $2 = loaded (default): containerd was restarted after apply and may have
# loaded the candidate. not-loaded: apply failed before any restart, so the
# running containerd still has the pre-apply config; it is then proved healthy
# through the live CRI instead of restarted, and is never restarted while the
# candidate bytes are still on disk.
rollback() {
  local cause="$1" loaded="${2:-loaded}" restore=ok restart=ok probe=ok before actual result rc restart_ok
  log "$cause; rolling back"
  # Only touch bytes this helper can account for: its own candidate, or the
  # already-restored base. Anything else (a concurrent edit, an unreadable
  # file) is left as found and recorded.
  before="$(config_sha)"
  if [ "$before" = "$CANDIDATE_SHA256" ]; then
    set +e; "${RECONCILE[@]}" remove; rc=$?; set -e
    case "$rc" in
      0|10) ;;
      4) restore="ok-not-durable:dir-fsync-failed" ;;  # restored bytes live; durability not certified
      *) restore="failed:remove-exit-$rc" ;;
    esac
  elif [ "$before" = unreadable ]; then
    restore="failed:config-unreadable"
  elif [ "$before" != "$EXPECTED_RESTORED_SHA256" ]; then
    restore="failed:unknown-config-bytes-left-in-place"
  fi
  actual="$(config_sha)"
  case "$restore" in
    ok|ok-not-durable:*)
      if [ "$actual" != "$EXPECTED_RESTORED_SHA256" ]; then
        if [ "$actual" = unreadable ]; then restore="failed:config-unreadable"; else restore="failed:config-sha256-mismatch"; fi
      fi ;;
  esac
  if [ "$loaded" = not-loaded ] && [ "$restore" != ok ] && [ "${restore#ok-not-durable:}" = "$restore" ]; then
    # The candidate (or unknown bytes) may still be on disk: restarting now
    # would load exactly what is being rolled back. Leave containerd running
    # its pre-apply config and only report its state.
    restart="skipped:restore-failed-and-candidate-never-loaded"
    restored_healthy || probe="failed:not-healthy"
  elif [ "$loaded" = not-loaded ] && wait_restored_briefly; then
    # containerd never loaded the candidate and the live CRI already proves
    # the pre-apply state (runc ready, no sysbox-runc): no restart needed.
    restart="skipped:candidate-never-loaded"
  else
    # Recovery is attempted whatever the restore outcome, within bounds. A
    # partial or failed restart can leave the unit failed or start-limited.
    systemctl reset-failed containerd >/dev/null 2>&1 || true
    timeout "$RESTART_TIMEOUT_SECONDS" systemctl restart containerd || restart="failed:restart"
    wait_restored || probe="failed:not-healthy-within-${ROLLBACK_PROBE_TIMEOUT_SECONDS}s"
  fi
  case "$restart" in ok|skipped:candidate-never-loaded) restart_ok=1 ;; *) restart_ok= ;; esac
  if [ "$restore" = ok ] && [ -n "$restart_ok" ] && [ "$probe" = ok ]; then
    result=recovered
  elif [ "${restore#ok-not-durable:}" != "$restore" ] && [ -n "$restart_ok" ] && [ "$probe" = ok ]; then
    result=recovered-not-durable
  else
    result=unrecovered
  fi
  write_failed "$cause" "$result" "$restore" "$restart" "$probe" "$actual"
  if [ "$result" = recovered ]; then
    log "rollback complete: block removed, bytes verified, containerd healthy without sysbox-runc"
    exit 1
  fi
  if [ "$result" = recovered-not-durable ]; then
    echo "ROLLBACK NOT DURABLE: restored bytes are live and containerd is healthy without sysbox-runc, but the directory fsync failed; replace this node" >&2
    exit 2
  fi
  echo "ROLLBACK INCOMPLETE: restore=$restore restart=$restart probe=$probe; replace this node" >&2
  exit 2
}

# The bytes a rollback must restore (the current file without the managed
# block, which also covers a block left by an earlier run), and the exact bytes
# apply will write. Both are rendered from the same read, just before apply.
expected="$STATE_DIR/expected-restored-config.toml"
applied="$STATE_DIR/expected-applied-config.toml"
pre_apply_sha="$(config_sha)"
[ "$pre_apply_sha" != unreadable ] || refuse "cannot read $CONFIG"
set +e; "${RECONCILE[@]}" render-base --out "$expected"; rc=$?; set -e
case "$rc" in 0|10) ;; *) refuse "cannot compute the rollback target (exit $rc)";; esac
set +e; "${RECONCILE[@]}" render --out "$applied"; rc=$?; set -e
case "$rc" in 0|10) ;; *) refuse "cannot compute the applied config (exit $rc)";; esac
EXPECTED_RESTORED_SHA256="$(sha256sum "$expected" | cut -d' ' -f1)"
CANDIDATE_SHA256="$(sha256sum "$applied" | cut -d' ' -f1)"
[ "$(config_sha)" = "$pre_apply_sha" ] || refuse "$CONFIG changed while the rollback target was computed"

set +e; "${RECONCILE[@]}" apply; rc=$?; set -e
post_apply_sha="$(config_sha)"
# An error can come after the atomic replace (for example the directory
# fsync). Decide from the bytes, not the exit code alone.
if [ "$rc" -ne 0 ] && [ "$rc" -ne 10 ] && [ "$post_apply_sha" = "$pre_apply_sha" ]; then
  refuse "apply failed without writing (exit $rc); $CONFIG unchanged"
fi
if [ "$post_apply_sha" != "$CANDIDATE_SHA256" ]; then
  # Neither the original nor our exact candidate: a concurrent edit or
  # corruption. Leave it as found; containerd has not been restarted on it.
  write_failed "apply exit $rc left unknown config bytes" unrecovered \
    "not-attempted:unknown-config-bytes-left-in-place" not-attempted not-attempted "$post_apply_sha"
  echo "APPLY UNACCOUNTED: $CONFIG is neither the original nor the candidate; not modified further; replace this node" >&2
  exit 2
fi
# containerd has not been restarted since apply, so it has not loaded these bytes.
if [ "$rc" -eq 4 ]; then
  rollback "apply replaced $CONFIG but its directory fsync failed (exit 4); the candidate was live but not certified durable" not-loaded
fi
[ "$rc" -eq 0 ] || [ "$rc" -eq 10 ] || rollback "apply exit $rc after writing the managed block" not-loaded
# rc 10: the bytes changed, so containerd must load them now. rc 0: the bytes
# were already in place; a running containerd may simply answer the CRI probe
# slowly or transiently, so re-probe for a short fixed bound before paying for
# a restart. If it still is not registered, restart and roll back as before.
restart_needed=
if [ "$rc" -eq 10 ]; then
  restart_needed="config changed"
elif ! wait_registered "$UNCHANGED_PROBE_SECONDS" >/dev/null; then
  restart_needed="config unchanged but sysbox-runc not registered within ${UNCHANGED_PROBE_SECONDS}s"
fi
if [ -n "$restart_needed" ]; then
  log "restarting containerd to load sysbox-runc ($restart_needed)"
  # A failed or hung restart must reach the rollback. Under set -e, a bare
  # `systemctl restart` would exit the script first and leave the block in place.
  if ! timeout "$RESTART_TIMEOUT_SECONDS" systemctl restart containerd; then
    rollback "containerd restart failed"
  elif ! wait_registered; then
    rollback "sysbox-runc not registered within ${REGISTER_TIMEOUT_SECONDS}s"
  fi
fi

# --- retain the effective host config and open the host-side gate ------------
install -m 0600 "$CONFIG" "$STATE_DIR/effective-config.toml"
containerd --config "$CONFIG" config dump > "$STATE_DIR/effective-dump.toml" 2>/dev/null || true
sha="$(config_sha)"
# Host evidence for the registrar: boot-scoped (boot_id; /run is tmpfs) and
# fresh (checked is rewritten on every healthy pass). Written atomically.
write_verified() {
  printf 'boot_id=%s checked=%s sysbox=%s config_sha256=%s\n' "$(cat /proc/sys/kernel/random/boot_id)" \
    "$(date +%s)" "$SYSBOX_VERSION" "$sha" > "$VERIFIED.tmp" && mv -f "$VERIFIED.tmp" "$VERIFIED"
}
healthy() {
  systemctl is-active --quiet sysbox-mgr && systemctl is-active --quiet sysbox-fs \
    && [ "$(config_sha)" = "$sha" ] && guard_intact && registered >/dev/null
}
write_verified
log "sysbox-runc registered on $(hostname); effective config retained in $STATE_DIR"

# Keep re-checking. On drift (services, CRI registration, config bytes or the
# guard), close the gate; never re-apply automatically. Deleting `verified`
# also makes the runtime guard refuse new workload starts.
while sleep "${VERIFY_INTERVAL_SECONDS:-30}"; do
  if healthy; then
    [ -f "$VERIFIED" ] || log "runtime healthy again"
    write_verified
  elif [ -f "$VERIFIED" ]; then
    log "sysbox runtime no longer healthy; closing gate"; rm -f "$VERIFIED"
  fi
done
