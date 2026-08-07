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

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"; }

# screen -list prints lines like "12345.fazan\t(Detached)" — matching
# ".fazan<whitespace>" avoids a false match on e.g. a "fazan2" session.
if screen -list 2>/dev/null | grep -q "\.${SCREEN_NAME}[[:space:]]"; then
    exit 0  # already running, nothing to do
fi

log "Not running — starting ${SCRIPT} in screen session '${SCREEN_NAME}'"

cd "$PROJECT_DIR" || { log "ERROR: could not cd to $PROJECT_DIR — check PROJECT_DIR at the top of this script"; exit 1; }

screen -dmS "$SCREEN_NAME" python3 "$SCRIPT"
sleep 2

if screen -list 2>/dev/null | grep -q "\.${SCREEN_NAME}[[:space:]]"; then
    log "Started successfully"
else
    log "ERROR: screen session did not come up — check that 'screen' and python3 are installed, and that $SCRIPT runs cleanly from $PROJECT_DIR"
fi
