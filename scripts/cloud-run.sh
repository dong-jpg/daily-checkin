#!/bin/sh
# One unattended run on the cloud PC.
#
# The tool's own process lock rejects a second runner, so a timer that fires
# while a run is in progress exits instead of stacking sessions on one profile.
# An optional reader round is a disposable side action: it never blocks or
# extends the check-in run, and its failure never changes this script's result.
set -eu

MODE=checkin
if [ "$#" -gt 0 ]; then MODE="$1"; fi

DATA_DIR="${DAILY_CHECKIN_DATA_DIR:-}"
if [ -z "$DATA_DIR" ]; then DATA_DIR="$HOME/.local/share/daily-checkin"; fi

READER_DATA_DIR="${DAILY_CHECKIN_READER_DATA_DIR:-}"
if [ -z "$READER_DATA_DIR" ]; then READER_DATA_DIR="$DATA_DIR/reader"; fi

READER_ENABLED="${DAILY_CHECKIN_READER_ENABLED:-0}"
READER_BROWSER="${DAILY_CHECKIN_READER_BROWSER:-chromium}"

PYTHON="${DAILY_CHECKIN_PYTHON:-}"
if [ -z "$PYTHON" ]; then PYTHON=python3; fi

# A real display is what makes the Cap proof-of-work reliable; see deploy/README.
DAILY_CHECKIN_BROWSER_HEADLESS="${DAILY_CHECKIN_BROWSER_HEADLESS:-}"
if [ -z "$DAILY_CHECKIN_BROWSER_HEADLESS" ]; then
  if [ -n "${DISPLAY:-}" ]; then
    DAILY_CHECKIN_BROWSER_HEADLESS=0
  else
    DAILY_CHECKIN_BROWSER_HEADLESS=1
  fi
fi
export DAILY_CHECKIN_BROWSER_HEADLESS

run_site() {
  echo "[$(date -Is)] run --site rainyun --execute"
  "$PYTHON" -m daily_checkin --data-dir "$DATA_DIR" run --site rainyun --execute
}

run_renew() {
  echo "[$(date -Is)] renew --execute"
  "$PYTHON" -m daily_checkin --data-dir "$DATA_DIR" renew --execute
}

reader_run() {
  echo "[$(date -Is)] reader run-once"
  "$PYTHON" -m daily_checkin reader --data-dir "$READER_DATA_DIR" run-once \
    --enabled --trigger-id "${DAILY_CHECKIN_READER_TRIGGER_ID:-daily:$(date -u +%Y%m%dT%H%M%S)}" \
    --browser "$READER_BROWSER" --headless --max-run-seconds 300
}

# Fire-and-forget: the machine may pause as soon as the main task ends.
trigger_reader() {
  if [ "$READER_ENABLED" != "1" ]; then return 0; fi
  if ! command -v systemd-run >/dev/null 2>&1; then
    echo "[$(date -Is)] reader skipped: systemd-run is unavailable"
    return 0
  fi
  trigger_id="checkin:$(date -u +%Y%m%dT%H%M%S)"
  systemd-run --no-block --collect --unit=daily-checkin-reader-once \
    --property=Nice=10 --property=IOSchedulingClass=idle \
    --property=KillMode=control-group --property=TimeoutStopSec=30 \
    "$PYTHON" -m daily_checkin reader --data-dir "$READER_DATA_DIR" run-once \
      --enabled --trigger-id "$trigger_id" --browser "$READER_BROWSER" \
      --headless --max-run-seconds 300 \
    || echo "[$(date -Is)] reader trigger failed; the check-in result is unaffected"
  return 0
}

status=0
case "$MODE" in
  checkin) run_site || status=$? ;;
  renew) run_renew || status=$? ;;
  reader) reader_run || status=$? ;;
  both|all)
    run_site || echo "[$(date -Is)] check-in exited non-zero"
    run_renew || echo "[$(date -Is)] renew exited non-zero"
    ;;
  *)
    echo "usage: $0 [checkin|renew|both|reader|all]" >&2
    exit 2
    ;;
esac

if [ "$MODE" != "reader" ]; then
  trigger_reader
fi
exit "$status"
