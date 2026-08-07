#!/bin/bash
# Watchdog for faz2.1.py (Fazan bot): starts it in a detached `screen` session if
# it isn't already running. Safe to run repeatedly — it's a fast no-op check
# when the session is already alive. Used two ways via cron:
#   @reboot   -> starts it fresh when the machine boots
#   * * * * * -> runs every minute; if the process crashed (which takes the
#                whole screen session down with it), this notices within a
#                minute and restarts it.
#
# EDIT THIS if faz2.1.py lives somewhere other than ~/fazan on this machine:
PROJECT_DIR="/home/haku/fazan"

SCREEN_NAME="fazan"
SCRIPT="faz2.1.py"
LOG_FILE="$PROJECT_DIR/watchdog.log"
LOCK_FILE="$PROJECT_DIR/.watchdog.lock"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"; }

# Guard against overlapping cron invocations. Observed in practice: two ticks
# fired within the same second, both saw "not running" (since neither's
# freshly-started process was visible to pgrep yet), and both launched a
# fresh bot instance -- which would cause a Telegram 409 Conflict from two
# simultaneous pollers. flock makes a second overlapping invocation exit
# immediately instead of racing; the lock releases automatically on exit.
exec 200>"$LOCK_FILE"
flock -n 200 || exit 0

# Check the ACTUAL process, not screen's session list. `screen -list` (and even
# `screen -wipe`, which is supposed to prune these) can keep showing a stale
# "(Remote or dead)" entry for a session whose process has genuinely exited --
# observed in practice on this box -- which would fool a screen-list-based
# check into thinking the bot is still running when it isn't.
if pgrep -f "python3? ${SCRIPT}" > /dev/null 2>&1; then
    exit 0  # already running, nothing to do
fi

log "Not running — starting ${SCRIPT} in screen session '${SCREEN_NAME}'"

# Clear out any stale same-named screen session first, so `-dmS` below can
# create a fresh one cleanly instead of colliding with a dead leftover.
screen -wipe > /dev/null 2>&1
screen -S "$SCREEN_NAME" -X quit > /dev/null 2>&1

cd "$PROJECT_DIR" || { log "ERROR: could not cd to $PROJECT_DIR — check PROJECT_DIR at the top of this script"; exit 1; }

screen -dmS "$SCREEN_NAME" python3 "$SCRIPT"
sleep 2

if pgrep -f "python3? ${SCRIPT}" > /dev/null 2>&1; then
    log "Started successfully"
else
    log "ERROR: process did not come up — check that 'screen' and python3 are installed, and that $SCRIPT runs cleanly from $PROJECT_DIR"
fi
