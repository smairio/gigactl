# gigactl-cli-lib.sh — the plumbing gfan and gkbd share.
#
# Sourced, not executed. The caller sets TOOL (its own name, for messages) and
# `set -euo pipefail` before sourcing. The file lives next to the scripts in a
# checkout and in /usr/lib/gigactl once packaged; each script resolves it in that
# order. It exists because this plumbing drifted the moment it was duplicated —
# gfan grew a prop() helper while gkbd inlined the identical busctl call, within
# a single commit.

BUS=io.github.smairio.gigactl
OBJ=/io/github/smairio/gigactl
IFACE=$BUS.Control

# Overridable only so cli/ can exercise both modes as an ordinary user in a tmp
# directory; the defaults are the real locations. LOCK is the same path the
# daemon's ec.py takes — a different one would serialise nothing. Its folder is
# for root alone; see lock_ec.
LOCK=${GIGACTL_EC_LOCK:-/run/gigactl/ec.lock}
LOCK_WAIT=${GIGACTL_LOCK_WAIT:-10}

die() { echo "$TOOL: $*" >&2; exit 1; }

# --- which mode ---------------------------------------------------------------

# Sets MODE to daemon or direct. Anything short of a definite "the daemon is not
# running" refuses instead of falling back: the daemon is the single writer of
# the EC, and "could not tell" must never quietly become "wrote behind its back".
detect_mode() {
  command -v busctl >/dev/null 2>&1 || \
    die "busctl not found, so there is no way to tell whether the gigactl daemon is running — refusing to touch the EC behind its back. (busctl ships with systemd.)"
  local answer
  if ! answer=$(busctl --system call org.freedesktop.DBus /org/freedesktop/DBus \
                  org.freedesktop.DBus NameHasOwner s "$BUS" 2>&1); then
    die "cannot tell whether the gigactl daemon is running ($answer) — refusing to touch the EC behind its back."
  fi
  case "$answer" in
    "b true")  MODE=daemon ;;
    "b false") MODE=direct ;;
    *) die "cannot tell whether the gigactl daemon is running (busctl answered: $answer) — refusing to touch the EC behind its back." ;;
  esac
}

# Both modes implement the same verbs as <mode>_<verb>; this is the only place
# the choice is acted on, so no command can reach for the wrong backend.
op() { "${MODE}_$1" "${@:2}"; }

# --- daemon mode ----------------------------------------------------------------

# Call a control method. On failure CALL_ERROR holds the daemon's message and the
# return is non-zero — for the one caller (gfan's split-duty path) that has a
# recovery of its own. Everything else uses call(), which dies.
try_call() {
  local method=$1; shift
  if CALL_ERROR=$(busctl --system call "$BUS" "$OBJ" "$IFACE" "$method" "$@" 2>&1); then
    return 0
  fi
  CALL_ERROR=${CALL_ERROR#Call failed: }
  return 1
}

call() {
  try_call "$@" && return 0
  case "${CALL_ERROR,,}" in
    *authoriz*|*authenticat*)
      # polkit lets an active local session do this with no password; a remote
      # (SSH) session has no polkit agent to ask — but root is authorized
      # outright, so sudo is the remedy there.
      die "the daemon refused $1: $CALL_ERROR (from SSH or another remote session, re-run with sudo)" ;;
    *)
      die "the daemon refused $1: $CALL_ERROR" ;;
  esac
}

prop() { busctl --system get-property "$BUS" "$OBJ" "$IFACE" "$1" 2>/dev/null; }

# Strip busctl's type prefix and quotes from a string property.
unquote_s() { local v=${1#s \"}; echo "${v%\"}"; }

warn() { echo "$TOOL: warning: $*" >&2; }

# Say so when the daemon is being told things the Embedded Controller is not
# doing. EcStatus is empty while writes land and one plain sentence when they do
# not, so there is nothing to phrase here — the daemon already said it.
#
# A daemon too old to know the property fails the read, which is not evidence of
# a problem: an older daemon is silent, not broken.
warn_if_ec_stuck() {
  local status
  status=$(prop EcStatus) || return 0
  status=$(unquote_s "$status")
  [ -n "$status" ] || return 0
  warn "$status"
}

# --- direct mode ----------------------------------------------------------------

# Hold the daemon's own EC lock for a whole write-and-verify sequence, so
# concurrent direct invocations serialise instead of interleaving three-write
# mailbox commands.
#
# Only root may hold it. flock needs nothing but an open file, so a lock any
# user can open is a lock any user can hold for ever, and the daemon would wait
# on it with the fans wherever they were. So the folder is made for root alone,
# as the daemon's unit makes it, and anything else found there is refused. In a
# folder only we can write, nothing changes between these checks and the open;
# the checks on the file itself catch a mistake made as root.
lock_ec() {
  local dir=${LOCK%/*} mode
  mkdir -m 0700 "$dir" 2>/dev/null || true   # already there: judged below
  if [ -L "$dir" ] || [ ! -d "$dir" ]; then
    unsafe_lock "$dir is not a plain folder"
  fi
  [ -O "$dir" ] || unsafe_lock "$dir belongs to another user"
  mode=$(stat -c %a "$dir") || die "cannot check the EC lock folder $dir"
  if (( 8#$mode & 8#077 )); then
    unsafe_lock "other users can open $dir"
  fi
  if [ -L "$LOCK" ]; then
    unsafe_lock "it is a symbolic link"
  fi
  if [ -e "$LOCK" ] && [ ! -f "$LOCK" ]; then
    unsafe_lock "it is not a plain file"
  fi
  exec 9>>"$LOCK" || die "cannot open the EC lock $LOCK"
  # /dev/fd/9 is the file just opened, whatever the path names by now.
  [ -O /dev/fd/9 ] || unsafe_lock "it belongs to another user"
  flock -w "$LOCK_WAIT" 9 || \
    die "another gigactl EC writer is holding the lock $LOCK — try again."
}

# The same sentence the daemon puts in EcStatus for a lock it will not trust.
unsafe_lock() {
  die "the EC lock $LOCK is not safe to use: $1. Remove the folder with 'sudo rm -r ${LOCK%/*}'; it is made again, safely, on the next try."
}
