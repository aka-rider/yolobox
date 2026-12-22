# shellcheck shell=bash
# Run in the initrd over ssh by `yo up`: reads the passphrase on stdin and answers systemd's
# password asks with it. Exit 0, with YOLOBOX_UNLOCK_UNLOCKED_LINE as the last line, is an open
# disk with its root mounted. YOLOBOX_UNLOCK_EXIT_WRONG_KEY and _ENCRYPT_FAILED are their
# verdicts, _UNEXPECTED is everything else, with the reason on stderr.
shopt -s nullglob
# inotifywait's and the journal's words are matched below.
export LC_ALL=C
WRONG_KEY="${YOLOBOX_UNLOCK_EXIT_WRONG_KEY:?}"
ENCRYPT_FAILED="${YOLOBOX_UNLOCK_EXIT_ENCRYPT_FAILED:?}"
UNEXPECTED="${YOLOBOX_UNLOCK_EXIT_UNEXPECTED:?}"
LUKS_DEVICE="${YOLOBOX_UNLOCK_LUKS_DEVICE:?}"
# Opens the disk; the other encrypts it first, on the seed's first boot.
UNIT="${YOLOBOX_UNLOCK_UNIT:?}"
ENCRYPT_UNIT="${YOLOBOX_UNLOCK_ENCRYPT_UNIT:?}"
ASK_DIR="${YOLOBOX_ASK_DIR:?}"
: "${YOLOBOX_UNLOCK_REPLY_PASSWORD:?}" "${YOLOBOX_UNLOCK_UNLOCKED_LINE:?}"

die() {
  echo "yolobox-unlock: ${*:2}" >&2
  exit "$1"
}

# die_of CODE UNIT MESSAGE...: the unit's own words first.
die_of() {
  journalctl -u "$2" -n 20 -o cat --no-pager >&2
  die "$1" "${@:3}"
}

# -E carries the ERR trap into functions, where most commands run.
set -E
trap 'die "$UNEXPECTED" "unexpected failure (exit $?) at line ${LINENO}: ${BASH_COMMAND}"' ERR

# Either child left behind would hold the ssh session open. The start gets SIGKILL: bash loses
# a TERM that lands between its fork and the exec of systemctl.
watch_pid=
start_pid=
trap 'kill "$watch_pid" 2>/dev/null || true; kill -KILL "$start_pid" 2>/dev/null || true' EXIT

IFS= read -r key || true
[ -n "$key" ] || die "$UNEXPECTED" "no passphrase on stdin"

# The file each answered ask came in (systemd removes it only later). The same id in another
# file means the asker rejected the answer.
declare -A replied=()

# Answers each unanswered ask. A file can vanish at any point: it is skipped.
reply_pending() {
  local f socket id
  for f in "$ASK_DIR"/ask.*; do
    if ! socket=$(sed -n 's/^Socket=//p' "$f" 2>/dev/null) ||
      ! id=$(sed -n 's/^Id=//p' "$f" 2>/dev/null); then
      echo "yolobox-unlock: ${f} could not be read, skipped" >&2
    elif [ "${replied[$id]:-$f}" != "$f" ]; then
      die "$WRONG_KEY" "the passphrase does not open ${LUKS_DEVICE}:" \
        "${id} asked again after it was answered"
    elif [ -n "${replied[$id]:-}" ]; then
      :
    elif printf '%s' "$key" | "$YOLOBOX_UNLOCK_REPLY_PASSWORD" 1 "$socket"; then
      replied[$id]=$f
      echo "yolobox-unlock: answered id=${id}"
    else
      [ ! -e "$f" ] || die "$UNEXPECTED" "reply to ${id} failed"
      echo "yolobox-unlock: ${id} was withdrawn before the reply, skipped" >&2
    fi
  done
}

# Ends only on a failure. The watch is set before the first scan, so no ask slips between them:
# inotifywait's startup lines are the first events, hence no -q.
watch_asks() {
  local line inotify_pid
  exec 3< <(inotifywait -m -e create -e moved_to --format event "$ASK_DIR" 2>&1)
  inotify_pid=$!
  trap 'kill "$inotify_pid" 2>/dev/null || true' EXIT
  while IFS= read -r line <&3; do
    case "$line" in
      "Setting up watches.") ;;
      "Watches established." | event) reply_pending ;;
      *) die "$UNEXPECTED" "$line" ;;
    esac
  done
  die "$UNEXPECTED" "the ask-password watch ended"
}

encrypt_failed="the in-place encryption of ${LUKS_DEVICE} failed"
# A failed encryption is never run again: the box is recreated.
if systemctl is-failed --quiet "$ENCRYPT_UNIT"; then
  die_of "$ENCRYPT_FAILED" "$ENCRYPT_UNIT" "$encrypt_failed"
fi

if ! systemctl is-active --quiet "$UNIT"; then
  # Only so the watch cannot fail before systemd's first ask creates the directory.
  mkdir -p "$ASK_DIR"
  # A wrong passphrase on an earlier `yo up` left the unit failed (tries=1), and its lines in
  # the journal, which are not this attempt's verdict.
  systemctl reset-failed "$UNIT"
  cursor=$(journalctl -n 1 --show-cursor -o cat --no-pager | sed -n 's/^-- cursor: //p')
  [ -n "$cursor" ] ||
    die "$UNEXPECTED" "the journal named no cursor to read the open's lines after"
  # The start posts the asks and its exit code is the verdict, so it runs beside the watch:
  # whichever ends first decides.
  systemctl start "$UNIT" &
  start_pid=$!
  watch_asks &
  watch_pid=$!
  rc=0
  wait -n -p ended "$watch_pid" "$start_pid" || rc=$?
  if [ "$ended" = "$watch_pid" ]; then
    watch_pid=
    exit "$rc"
  fi
  start_pid=
  if [ "$rc" != 0 ]; then
    if systemctl is-failed --quiet "$ENCRYPT_UNIT"; then
      die_of "$ENCRYPT_FAILED" "$ENCRYPT_UNIT" "$encrypt_failed"
    fi
    # Read whole: after a cursor, journalctl -n keeps the oldest lines, not the newest.
    log=$(journalctl -u "$UNIT" --after-cursor="$cursor" -o cat --no-pager)
    # systemd-cryptsetup's words for a key that does not open the disk.
    [[ $log != *'Passphrase incorrect?'* ]] ||
      die "$WRONG_KEY" "the passphrase does not open ${LUKS_DEVICE}"
    die "$UNEXPECTED" "unlock failed (exit ${rc}): ${log}"
  fi
fi

# An open disk is not a booted one: join the mount job. A retry that works is no success:
# initrd.target is not restarted, so the box stays in emergency mode.
if ! systemctl start sysroot.mount || systemctl is-active --quiet emergency.target; then
  die_of "$UNEXPECTED" sysroot.mount "${LUKS_DEVICE} opened but sysroot.mount failed or needed" \
    "a retry; the box waits in its initrd emergency mode"
fi
echo "$YOLOBOX_UNLOCK_UNLOCKED_LINE"
