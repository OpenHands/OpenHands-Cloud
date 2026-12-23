#!/bin/sh
# AKS Sysbox runtime guard. Installed root-owned (0755) by install-sysbox-aks.sh as
# /usr/local/sbin/openhands-sysbox-runc-guard and registered as the BinaryName
# of the sysbox-runc containerd runtime. containerd's runc shim calls it for
# every OCI runtime operation.
#
# Fail closed: create, run, restore and start are refused, before
# /usr/bin/sysbox-runc runs, unless the installer verified Sysbox in THIS boot.
# The receipt is the installer's verified file, which lives on tmpfs, is
# written atomically only after the live CRI check passes, and is deleted on
# any drift. It must be a root-owned regular file, not writable by group or
# other, in a directory with the same properties, its boot_id must equal the
# current kernel boot_id, and its checked epoch must be fresh: at most MAX_AGE
# (90s, the registrar's VERIFIED_MAX_AGE_SECONDS; the installer rewrites it
# every 30s while healthy) old and at most 5s in the future. A missing,
# repeated, malformed or out-of-range checked value counts as unverified, so
# a stalled or killed installer stops new workload starts within 90s even
# though the file itself survives until reboot.
#
# Always passed through, so containerd can register the handler and clean up:
# --version/--help (no subcommand), features, state, delete, kill, list, ps,
# events, pause, resume, update, exec, help. Any other operation, and anything
# this parser cannot classify, is refused while unverified.
#
# This guard only acts on the node. It does not stop the scheduler binding a
# pod, and it does not prevent CNI or sandbox-network errors that happen
# before the runtime is called.
REAL=/usr/bin/sysbox-runc
RECEIPT=/run/openhands-sysbox-aks/verified
BOOT_ID=/proc/sys/kernel/random/boot_id
MAX_AGE=90
MAX_SKEW=5

verified() {
  [ -f "$RECEIPT" ] && [ ! -L "$RECEIPT" ] || return 1
  # "uid mode" for the receipt and its directory.
  meta=$(stat -c '%u %a' -- "$RECEIPT" "${RECEIPT%/*}" 2>/dev/null) || return 1
  set -- $meta
  [ "$#" -eq 4 ] || return 1
  while [ "$#" -ge 2 ]; do
    [ "$1" = 0 ] || return 1
    case "$2" in *[!0-7]*|'') return 1 ;; esac
    [ $(( 0$2 & 022 )) -eq 0 ] || return 1
    shift 2
  done
  IFS= read -r line < "$RECEIPT" || [ -n "$line" ] || return 1
  want= checked= seen=
  for word in $line; do
    case "$word" in
      boot_id=*) want=${word#boot_id=} ;;
      checked=*) checked=${word#checked=}; seen=x$seen ;;
    esac
  done
  IFS= read -r boot < "$BOOT_ID" || return 1
  [ -n "$want" ] && [ "$want" = "$boot" ] || return 1
  # Exactly one checked value: decimal digits, no leading zero (shell
  # arithmetic would read it as octal), at most 12 digits (no overflow).
  [ "$seen" = x ] || return 1
  case "$checked" in ''|0*|*[!0-9]*) return 1 ;; esac
  [ "${#checked}" -le 12 ] || return 1
  epoch=$(date +%s) || return 1
  case "$epoch" in ''|*[!0-9]*) return 1 ;; esac
  [ "$checked" -le $((epoch + MAX_SKEW)) ] && [ $((epoch - checked)) -le "$MAX_AGE" ]
}

# The runc subcommand: the first argument that is neither a global flag nor
# the value of one of runc's value-taking global flags.
subcommand() {
  skip=
  for arg in "$@"; do
    if [ -n "$skip" ]; then skip=; continue; fi
    case "$arg" in
      --root|--log|--log-format|--criu|--rootless) skip=1 ;;
      -*) ;;
      *) printf '%s' "$arg"; return 0 ;;
    esac
  done
}

refuse() {
  op=$(printf '%s' "$1" | tr -cd 'A-Za-z0-9._-')
  msg="openhands-sysbox-runc-guard: refusing '$op': Sysbox is not verified for the current boot on this node (no valid $RECEIPT); waiting for install-sysbox-aks.sh to verify it"
  echo "$msg" >&2
  # runc reports errors through --log; the shim reads it back for the error it returns.
  log= fmt= skip=
  for arg in "$@"; do
    case "$skip" in
      log) log=$arg; skip=; continue ;;
      fmt) fmt=$arg; skip=; continue ;;
    esac
    case "$arg" in
      --log) skip=log ;;
      --log=*) log=${arg#--log=} ;;
      --log-format) skip=fmt ;;
      --log-format=*) fmt=${arg#--log-format=} ;;
    esac
  done
  if [ -n "$log" ] && [ "$fmt" = json ]; then
    printf '{"level":"error","msg":"%s","time":"%s"}\n' "$msg" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$log" 2>/dev/null
  fi
  exit 1
}

if verified; then
  exec "$REAL" "$@"
fi
sub=$(subcommand "$@")
case "$sub" in
  ''|features|state|delete|kill|list|ps|events|pause|resume|update|exec|help) exec "$REAL" "$@" ;;
  *) refuse "${sub}" "$@" ;;
esac
