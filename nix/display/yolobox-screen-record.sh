#!/usr/bin/env bash
# Records the virtual display to an mp4 under ~/artifacts, as a transient unit of the agent's
# user manager: one unit name, so one recording, which outlives the shell that started it.

unit=yolobox-screen-record

die() {
  echo "yolobox-screen-record: $1" >&2
  [ -z "${2:-}" ] || cat "$2" >&2
  exit 1
}

prop() {
  systemctl --user show -p "$1" --value "$unit.service"
}

# Removes a finished unit, which holds the name until then. One that stopped cleanly is
# already gone, and systemctl fails on it.
unload() {
  case "$(prop ActiveState)" in
    active) systemctl --user stop "$unit.service" ;;
    failed) systemctl --user reset-failed "$unit.service" ;;
  esac
}

# The unit's ready signal: ffmpeg's first progress block, written once it records. The pipe is
# then drained, or ffmpeg logs an error when it finishes.
announce() {
  local line
  while IFS= read -r line; do
    if [ "$line" = progress=continue ]; then
      systemd-notify --ready
      cat >/dev/null
    fi
  done
}

# The unit's main process: exec, so that ffmpeg gets the stop signal and leaves its status.
record() {
  exec ffmpeg -nostdin -loglevel error -progress pipe:3 -f x11grab \
    -video_size 1920x1080 -framerate 15 -i "${DISPLAY:-:0}" -c:v libx264 \
    -preset ultrafast -pix_fmt yuv420p "$1" 3> >(announce)
}

cmd_start() {
  local dir stem out n=1 status state
  dir="${YOLOBOX_ARTIFACTS:-$HOME/artifacts}"
  # The unit does not run in the caller's directory.
  [[ "$dir" == /* ]] || dir="$PWD/$dir"
  mkdir -p "$dir"
  [ -w "$dir" ] || die "cannot write to $dir"
  stem="$dir/screen-$(date +%Y%m%d-%H%M%S)"
  out=$stem
  while [ -e "$out.mp4" ] || [ -e "$out.log" ]; do
    n=$((n + 1))
    out="$stem-$n"
  done
  # An assignment, so that a user manager out of reach ends this with systemctl's words.
  state="$(prop SubState)"
  case "$state" in exited | failed) unload ;; esac

  # Type=notify makes systemd-run return once ffmpeg records, or fail; it fails when another
  # recording holds the unit name. RemainAfterExit keeps ffmpeg's status for stop; 255 is how
  # ffmpeg exits after the SIGINT that finalizes the mp4. The description carries the file's name.
  if ! systemd-run --user --quiet --unit="$unit" --description="$out.mp4" \
    --setenv=PATH="$PATH" --setenv=DISPLAY="${DISPLAY:-:0}" \
    -p Type=notify -p NotifyAccess=all -p RemainAfterExit=yes -p SuccessExitStatus=255 \
    -p KillMode=mixed -p KillSignal=SIGINT -p TimeoutStartSec=10 -p TimeoutStopSec=20 \
    -p StandardOutput=null -p StandardError="append:$out.log" \
    -- "$BASH" "${BASH_SOURCE[0]}" _record "$out.mp4"; then
    case "$(prop SubState)" in dead | exited | failed) ;; *) die "already recording" ;; esac
    status="$(prop Result), status $(prop ExecMainStatus)"
    unload
    die "ffmpeg did not start recording ($status), log follows:" "$out.log"
  fi
  echo "$out.mp4"
}

cmd_stop() {
  local out log result status state ended=''
  state="$(prop SubState)"
  case "$state" in
    dead) die "not recording" ;;
    exited | failed) ended='it had already ended on its own, ' ;;
  esac
  out="$(prop Description)"
  log="${out%.mp4}.log"
  [ -n "$ended" ] || systemctl --user stop "$unit.service"
  # A unit that stopped cleanly is gone, and reads as success and status 0.
  result="$(prop Result)"
  status="$(prop ExecMainStatus)"
  unload
  echo "$out"
  # A silent ok would hide a cut short or unplayable mp4.
  if [ -n "$ended" ] || [ "$result" != success ] || [ -s "$log" ]; then
    die "the recording may be incomplete ($ended$result, status $status), log follows:" "$log"
  fi
}

case "${1:-}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  _record) record "$2" ;;
  *)
    echo "usage: yolobox-screen-record {start|stop}" >&2
    exit 1
    ;;
esac
