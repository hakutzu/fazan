# Fazan

A Telegram bot for **Fazan**, a Romanian word-chain elimination game: each player must answer
with a word starting with the last two letters of the previous word; getting it wrong (reused
word, wrong prefix, timeout) adds a penalty letter toward spelling **F-A-Z-A-N**, and completing
it eliminates you. Last player standing wins.

## Setup

```bash
python -m venv venv
# Windows:
venv\Scripts\activate
# Linux/macOS:
source venv/bin/activate

pip install -r requirements.txt
```

> **Note:** `python-telegram-bot[job-queue]` (with the extra) is required, not optional --
> the bot depends on `JobQueue` for every turn timer and countdown. Installing plain
> `python-telegram-bot` leaves `application.job_queue` as `None` and `/fazan` crashes
> immediately with `AttributeError: 'NoneType' object has no attribute 'run_once'`.

1. Copy `.env.example` to `.env` and fill in your real bot token from [@BotFather](https://t.me/BotFather):
   ```bash
   cp .env.example .env
   ```
2. Set your Telegram group's chat ID in `ALLOWED_GROUP_IDS` near the top of `faz2.1.py`.
3. Run it:
   ```bash
   python faz2.1.py
   ```

The SQLite database (`rankings.db`) and its schema are created automatically on first run.

## Commands

**Players**
| Command | Description |
|---|---|
| `/start` | Rules and command list |
| `/fazan` | Create a lobby for a new game |
| `/join` | Join a waiting lobby (or tap the "🎮 Alătură-te" button) |
| `/leave` | Leave a lobby before the game starts |
| `/cancel` | Instantly cancel your own lobby (host only, before the game starts) |
| `/pas` | Skip your turn (or tap "⏭️ Trece") — costs a penalty letter |
| `/info` | Current game/lobby status |
| `/profil` | Your stats: wins, win rate, current streak, longest word ever |
| `/top` | Leaderboard by wins for this chat |
| `/istoric` | Last 5 completed games in this chat |

**Admin** (chat administrators/creator only)
| Command | Description |
|---|---|
| `/stopgame` | Force-stop the current game |
| `/resetscor` | Wipe all player stats for this chat |
| `/setconfig turntimer <seconds>` | Change the per-turn timer (persists across restarts) |
| `/setconfig lobbytimeout <minutes>` | Change how long a lobby waits before auto-cancelling |
| `/kick` (as a reply to the player's message) | Remove a stuck/AFK player from an active game |

## Development

Run the test suite (64 tests covering game logic, message formatting/merging, DB migrations,
logging setup, and every command handler) with:

```bash
pip install pytest  # already in requirements.txt
python -m pytest test_faz2_1.py -v
```

Tests never touch the real `rankings.db` or the network (dexonline.ro lookups and Telegram
calls are mocked/monkeypatched) — safe to run anytime.

### Notes on the design
- **Zero pip dependencies beyond the four listed** — `python-telegram-bot`, `httpx`, `pytz`,
  `python-dotenv`.
- **Message volume is kept low on purpose.** Telegram caps a bot around ~20 messages/minute to
  a single group; most turn resolutions send exactly *one* new message (merging the
  accept/penalty/timeout notice into the next turn announcement) plus up to 3 in-place *edits*
  for the countdown, rather than several separate messages per turn.
- **`WordValidator` reuses one persistent `httpx.AsyncClient`** for dexonline.ro lookups instead
  of opening a new connection per word.
- **Per-chat settings** (`/setconfig`) are cached in `bot_data` but persisted to the
  `chat_config` table, so they survive a restart.
- `init_db()` migrates an older `rankings.db` (from before the longest-word columns and the
  `game_history`/`chat_config` tables existed) in place, without touching existing rows.
- Logs go to both stdout and a rotating file, `fazan.log` (capped at ~2 MB, 3 backups kept),
  so a crash overnight is still debuggable after the console/screen session's scrollback is gone.

### Running it persistently (Linux)
`fazan_watchdog.sh` starts the bot in a detached `screen` session and is a no-op if it's
already running. Wire it into cron for auto-start-on-boot and auto-restart-on-crash (same
screen+cron pattern as this account's other bots -- no systemd):
```
crontab -e
# add:
@reboot /home/haku/fazan/fazan_watchdog.sh
* * * * * /home/haku/fazan/fazan_watchdog.sh
```
See `SETUP.txt` for the full walkthrough.

### Known limitation
Active games live in memory only (`GameManager`) -- if the bot process restarts mid-game
(crash, server reboot, a manual update), the game is lost with no notice to players. Player
stats, game history, and settings all persist fine (they're in the DB); only the *live* game
state doesn't. Fixing that would mean serializing game state and rescheduling timer jobs on
startup -- a real project of its own, not done here since it hasn't been an actual problem yet.
