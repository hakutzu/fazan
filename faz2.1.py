import os
import random
import logging
from logging.handlers import RotatingFileHandler
import sqlite3
import asyncio
import re
from typing import Dict, List, Set, Optional, Tuple
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
import traceback
import pytz
import httpx

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Message, BotCommand
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest

# --- Configuration ---
load_dotenv()

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Nu a fost găsit niciun token pentru bot. Setează TELEGRAM_BOT_TOKEN în fișierul .env.")

DATABASE_FILE: str = "rankings.db"
ALLOWED_GROUP_IDS: List[int] = [-1002742652495] # Replace with your group chat ID(s)

# Game settings (defaults -- can be overridden per-chat with /setconfig, see get_turn_timer_seconds
# / get_lobby_timeout_minutes below; overrides are persisted in the chat_config table)
TURN_TIMER_SECONDS: int = 120  # 2 minutes
LOBBY_TIMEOUT_MINUTES: int = 10
WINS_PER_GAME = 1

# /setconfig bounds. Only a lower bound (> 0) was enforced before -- an admin fat-fingering
# (or a prank) "/setconfig turntimer 999999" was accepted outright and would leave a chat's
# games effectively frozen (a 999999s turn timer) until someone noticed and fixed it.
MIN_TURN_TIMER_SECONDS = 10
MAX_TURN_TIMER_SECONDS = 600  # 10 minutes
MIN_LOBBY_TIMEOUT_MINUTES = 1
MAX_LOBBY_TIMEOUT_MINUTES = 60
ROMANIA_TZ = pytz.timezone('Europe/Bucharest')

# Romanian language specific rules
BLOCKING_SUFFIXES = {
    'nt', 'rd', 'rt', 'nd', 'ct', 'pt', 'gd', 'rg', 'lm', 'lp', 'lț', 'mf',
    'mt', 'nct', 'ncs', 'ndv', 'ngh', 'ns', 'nș', 'nț', 'ps', 'sc', 'st',
    'șc', 'șt', 'țt', 'vl', 'zm'
}

# Player-facing command menu (Telegram's native "/" autocomplete list). Admin-only commands
# (stopgame, resetscor, setconfig, kick) are deliberately left out of this public menu --
# they're still documented in /start's help text, but listing them here would just invite
# non-admins to try them (the bot still enforces the permission check either way).
COMMANDS = [
    BotCommand("start", "Reguli și comenzi disponibile"),
    BotCommand("fazan", "Creează un lobby pentru un joc nou"),
    BotCommand("join", "Intră într-un joc care așteaptă jucători"),
    BotCommand("leave", "Părăsește lobby-ul înainte să înceapă jocul"),
    BotCommand("cancel", "Anulează lobby-ul tău (doar organizatorul)"),
    BotCommand("pas", "Sari peste rândul tău (primești o penalizare)"),
    BotCommand("info", "Vezi starea jocului curent"),
    BotCommand("profil", "Vezi statisticile tale"),
    BotCommand("top", "Vezi clasamentul după victorii"),
    BotCommand("istoric", "Vezi ultimele jocuri din acest chat"),
]

# --- Logging Setup ---
LOG_FILE = "fazan.log"

def _configure_logging():
    """Log to stdout (for the live screen/console session) AND to a rotating file, so a
    crash overnight is still debuggable after the session's scrollback is gone."""
    root = logging.getLogger()
    if any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        return  # already configured (e.g. re-imported) -- don't add a duplicate file handler.
        # NOTE: deliberately checking for OUR specific handler type here, not "any handler at
        # all" -- pytest (and other tools) attach their own root-logger handlers before this
        # module is even imported, and an "if root.handlers" check would wrongly treat that as
        # "already configured" and skip adding ours.
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

_configure_logging()
logger = logging.getLogger(__name__)

# --- Filter ---
allowed_group_filter = filters.Chat(chat_id=ALLOWED_GROUP_IDS)

# --- Romanian Unicode Normalization ---
# Some keyboards / older text sources produce the legacy cedilla forms s-cedilla / t-cedilla /
# S-cedilla / T-cedilla (U+015F/U+0163/U+015E/U+0162) instead of the correct comma-below forms
# s-comma / t-comma / S-comma / T-comma (U+0219/U+021B/U+0218/U+021A). The two look identical in
# almost every font, but are different codepoints -- so a correctly-spelled word could get
# rejected by the input validator, or be treated as a "different" word than an earlier
# submission that happened to use the other Unicode variant. Normalize as early as possible.
_CEDILLA_TO_COMMA_BELOW = str.maketrans({
    'ş': 'ș', 'ţ': 'ț', 'Ş': 'Ș', 'Ţ': 'Ț',
})

def normalize_romanian(text: str) -> str:
    """Convert legacy cedilla s/t characters to the correct comma-below forms."""
    return text.translate(_CEDILLA_TO_COMMA_BELOW)

# --- Word Input Validator ---
_DIACRITIC_FOLD = str.maketrans({
    'ă': 'a', 'â': 'a', 'î': 'i', 'ș': 's', 'ț': 't',
    'Ă': 'A', 'Â': 'A', 'Î': 'I', 'Ș': 'S', 'Ț': 'T',
})

def fold_diacritics(text: str) -> str:
    """Fold ă/â/î/ș/ț to their plain-Latin base letters, for the required-prefix check only.
    Not everyone can type diacritics on their phone/keyboard, so a player who types the right
    word but plain "tacut" instead of "tăcut" must not get penalized at the prefix gate for a
    mismatch that's diacritics-only. The dexonline lookup right after already does its own
    (much stronger) autocorrection for the full word -- this just gets them past this earlier,
    plain-string prefix comparison so that lookup actually gets a chance to run."""
    return text.translate(_DIACRITIC_FOLD)

def is_valid_word_input(text: str) -> bool:
    """Check if the input is a single valid word (only Romanian letters, no emojis, numbers, or multiple words)."""
    if not text or not text.strip():
        return False

    cleaned_text = text.strip()

    if ' ' in cleaned_text or '\t' in cleaned_text or '\n' in cleaned_text:
        return False

    romanian_pattern = re.compile(r'^[a-zA-ZăâîșțĂÂÎȘȚ]+$')
    if not romanian_pattern.match(cleaned_text):
        return False

    if len(cleaned_text) < 2 or len(cleaned_text) > 30:
        return False

    return True

# --- Word Validator ---
@dataclass
class WordValidator:
    """Validates words using dexonline.ro API, handling diacritics and caching."""
    valid_cache: Dict[str, str] = field(default_factory=dict)
    invalid_cache: Set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Reused across every lookup instead of opening a brand-new httpx.AsyncClient (and paying a
    # fresh TLS handshake) on every single word check -- this ran on every turn of every game.
    # See https://www.python-httpx.org/async/ -- reusing one long-lived client is the documented
    # best practice for connection pooling.
    #
    # follow_redirects=True matters here specifically: dexonline resolves some non-diacritic /
    # inflected forms via a bare HTTP 301 (e.g. /definitie/parinti/json -> .../p%C4%83rinte/json)
    # rather than via the JSON "fullTextSearch" suggestion field below. httpx does NOT follow
    # redirects by default. Without this, raise_for_status() actually raises on that bare 301
    # (confirmed against the live API) -- and since HTTPStatusError isn't a TransportError, it
    # skipped the retry path entirely and fell straight to "invalid", wrongly rejecting real
    # Romanian words a player typed without diacritics.
    client: httpx.AsyncClient = field(default_factory=lambda: httpx.AsyncClient(timeout=10.0, follow_redirects=True))

    async def is_valid(self, word: str) -> Tuple[bool, Optional[str]]:
        word = word.lower()
        async with self.lock:
            if word in self.valid_cache: return True, self.valid_cache[word]
            if word in self.invalid_cache: return False, None
        is_valid, corrected_word = await self._check_api(word)
        async with self.lock:
            if is_valid:
                self.valid_cache[word] = corrected_word
                if corrected_word != word:
                    self.valid_cache[corrected_word] = corrected_word
            else:
                self.invalid_cache.add(word)
        return is_valid, corrected_word

    async def _check_api(self, word: str, max_attempts: int = 2, retry_delay: float = 1.5) -> Tuple[bool, Optional[str]]:
        """Look up `word` against dexonline.ro.

        Retries once (after a short delay) on a transient network failure --
        httpx.TransportError covers timeouts, dropped connections, DNS hiccups, etc. -- so a
        genuinely correct word doesn't get wrongly rejected by a one-off network blip mid-game.
        A definitive "not a word" answer (a normal response with no definitions) is NOT
        retried -- that's dexonline's real answer, not a failure, and retrying it would just
        be a wasted round-trip. An HTTP error status (raise_for_status()) also isn't retried
        here -- that's not a TransportError, and blindly retrying a 4xx wouldn't change it.
        """
        for attempt in range(1, max_attempts + 1):
            try:
                response = await self.client.get(f"https://dexonline.ro/definitie/{word}/json")
                response.raise_for_status()
                data = response.json()
                if data.get("definitions"):
                    logger.info(f"Validated '{word}' as a real word via API.")
                    # Prefer dexonline's own canonical spelling (data["word"]) over the raw
                    # input: when a redirect was followed above, "word" is still whatever the
                    # player typed, but the confirmed-valid entry may be a different inflected
                    # form (e.g. "parinti" redirects to, and is only actually confirmed valid
                    # as, "părinte") -- storing the raw text would put a not-actually-verified
                    # spelling into used_words / last_word.
                    return True, data.get("word", word)
                if data.get("fullTextSearch") and data["fullTextSearch"].get("results"):
                    suggestion = data["fullTextSearch"]["results"][0].get("word")
                    if suggestion:
                        logger.info(f"Found suggestion '{suggestion}' for '{word}'. Validating suggestion...")
                        suggestion_response = await self.client.get(f"https://dexonline.ro/definitie/{suggestion}/json")
                        suggestion_response.raise_for_status()
                        suggestion_data = suggestion_response.json()
                        if suggestion_data.get("definitions"):
                            logger.info(f"Suggestion '{suggestion}' is valid. Accepting it in place of '{word}'.")
                            return True, suggestion_data.get("word", suggestion)
                logger.info(f"Validated '{word}' as NOT a real word via API.")
                return False, None  # a real, definitive answer -- don't retry this
            except httpx.TransportError as e:
                if attempt < max_attempts:
                    logger.warning(
                        f"Network error checking word '{word}' (attempt {attempt}/{max_attempts}): {e} "
                        f"-- retrying in {retry_delay}s"
                    )
                    await asyncio.sleep(retry_delay)
                    continue
                logger.error(f"Network error checking word '{word}' after {max_attempts} attempts - assuming invalid: {e}")
                return False, None
            except Exception as e:
                logger.error(f"Error checking word '{word}': {e}")
                return False, None
        return False, None  # unreachable in practice, keeps type checkers happy

    async def aclose(self):
        await self.client.aclose()

# --- Database Management ---
@contextmanager
def get_db_connection():
    conn = None
    try:
        conn = sqlite3.connect(DATABASE_FILE, check_same_thread=False)
        yield conn
    except sqlite3.Error as e:
        logger.error(f"Eroare bază de date: {e}")
        # Re-raise instead of swallowing: previously any DB failure (locked file, disk
        # full, corruption, etc.) was only logged, and callers like log_win()/reset_all_scores()
        # would silently return as if the write had succeeded. Now it propagates to the
        # caller -- and, inside handlers, to the bot's global error_handler -- so a failed
        # write is at least visible instead of pretending everything was saved.
        raise
    finally:
        if conn: conn.close()

def init_db():
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS player_stats (
                    chat_id TEXT, user_id INTEGER, username TEXT,
                    total_wins INTEGER DEFAULT 0, games_played INTEGER DEFAULT 0,
                    longest_word TEXT DEFAULT '',
                    longest_word_length INTEGER DEFAULT 0,
                    PRIMARY KEY (chat_id, user_id)
                )
            ''')
            # Migrate databases created before the longest-word columns existed.
            existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(player_stats)").fetchall()}
            if "longest_word" not in existing_cols:
                cursor.execute("ALTER TABLE player_stats ADD COLUMN longest_word TEXT DEFAULT ''")
            if "longest_word_length" not in existing_cols:
                cursor.execute("ALTER TABLE player_stats ADD COLUMN longest_word_length INTEGER DEFAULT 0")

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS game_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    winner_user_id INTEGER,
                    winner_username TEXT,
                    ended_at TEXT NOT NULL,
                    longest_word TEXT,
                    longest_word_length INTEGER DEFAULT 0
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS chat_config (
                    chat_id TEXT PRIMARY KEY,
                    turn_timer INTEGER,
                    lobby_timeout INTEGER
                )
            ''')
            conn.commit()
            logger.info("Baza de date a fost inițializată cu succes.")

def log_win(chat_id: int, user_id: int, username: str):
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO player_stats (chat_id, user_id, username, total_wins, games_played)
                VALUES (?, ?, ?, 1, 1)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                username = excluded.username,
                total_wins = total_wins + 1
            ''', (str(chat_id), user_id, username))
            conn.commit()

def log_game_played(chat_id: int, user_id: int, username: str):
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO player_stats (chat_id, user_id, username, games_played) VALUES (?, ?, ?, 1)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                username = excluded.username,
                games_played = games_played + 1
            ''', (str(chat_id), user_id, username))
            conn.commit()

def update_longest_word(chat_id: int, user_id: int, username: str, word: str):
    """Record a player's personal-best longest word for this chat, if this one is longer."""
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT longest_word_length FROM player_stats WHERE chat_id = ? AND user_id = ?',
                (str(chat_id), user_id)
            )
            row = cursor.fetchone()
            current_best = (row[0] if row else 0) or 0
            if len(word) > current_best:
                cursor.execute('''
                    INSERT INTO player_stats (chat_id, user_id, username, longest_word, longest_word_length)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    username = excluded.username,
                    longest_word = excluded.longest_word,
                    longest_word_length = excluded.longest_word_length
                ''', (str(chat_id), user_id, username, word, len(word)))
                conn.commit()

def log_game_history(chat_id: int, winner_user_id: Optional[int], winner_username: Optional[str],
                      longest_word: str, longest_word_length: int):
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            ended_at = datetime.now(ROMANIA_TZ).isoformat()
            cursor.execute('''
                INSERT INTO game_history (chat_id, winner_user_id, winner_username, ended_at, longest_word, longest_word_length)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (str(chat_id), winner_user_id, winner_username, ended_at, longest_word, longest_word_length))
            conn.commit()

def get_recent_games(chat_id: int, limit: int = 5) -> List[Tuple]:
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT winner_username, ended_at, longest_word, longest_word_length
                FROM game_history WHERE chat_id = ? ORDER BY id DESC LIMIT ?
            ''', (str(chat_id), limit))
            return cursor.fetchall()
    return []

def get_current_win_streak(chat_id: int, user_id: int) -> int:
    """Count consecutive most-recent wins by user_id in this chat (0 if they didn't win the last game)."""
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT winner_user_id FROM game_history WHERE chat_id = ? ORDER BY id DESC',
                (str(chat_id),)
            )
            streak = 0
            for (winner_id,) in cursor.fetchall():
                if winner_id == user_id:
                    streak += 1
                else:
                    break
            return streak
    return 0

def get_player_stats(user_id: int, chat_id: int) -> Dict:
    stats = {"total_wins": 0, "games_played": 0, "win_rate": 0.0, "longest_word": "", "longest_word_length": 0}
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT total_wins, games_played, longest_word, longest_word_length FROM player_stats WHERE user_id = ? AND chat_id = ?',
                (user_id, str(chat_id))
            )
            result = cursor.fetchone()
            if result:
                stats["total_wins"], stats["games_played"], longest_word, longest_word_length = result
                stats["longest_word"] = longest_word or ""
                stats["longest_word_length"] = longest_word_length or 0
    if stats["games_played"] > 0:
        stats["win_rate"] = round((stats["total_wins"] / stats["games_played"]) * 100, 2)
    return stats

def get_top_players_by_wins(chat_id: int, limit: int = 10) -> List[Tuple[str, int]]:
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('SELECT username, total_wins FROM player_stats WHERE chat_id = ? ORDER BY total_wins DESC LIMIT ?', (str(chat_id), limit))
            return cursor.fetchall()
    return []

def reset_all_scores(chat_id: int):
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM player_stats WHERE chat_id = ?', (str(chat_id),))
            conn.commit()
            logger.info(f"All stats have been reset for chat_id: {chat_id}")

def save_chat_config(chat_id: int, turn_timer: Optional[int] = None, lobby_timeout: Optional[int] = None):
    """Persist a /setconfig change so it survives a bot restart."""
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('INSERT INTO chat_config (chat_id) VALUES (?) ON CONFLICT(chat_id) DO NOTHING', (str(chat_id),))
            if turn_timer is not None:
                cursor.execute('UPDATE chat_config SET turn_timer = ? WHERE chat_id = ?', (turn_timer, str(chat_id)))
            if lobby_timeout is not None:
                cursor.execute('UPDATE chat_config SET lobby_timeout = ? WHERE chat_id = ?', (lobby_timeout, str(chat_id)))
            conn.commit()

def load_all_chat_configs() -> Dict[int, Dict[str, int]]:
    """Read every persisted per-chat override, for populating bot_data at startup."""
    result: Dict[int, Dict[str, int]] = {}
    with get_db_connection() as conn:
        if conn:
            cursor = conn.cursor()
            cursor.execute('SELECT chat_id, turn_timer, lobby_timeout FROM chat_config')
            for chat_id_str, turn_timer, lobby_timeout in cursor.fetchall():
                entry = {}
                if turn_timer is not None:
                    entry["turn_timer"] = turn_timer
                if lobby_timeout is not None:
                    entry["lobby_timeout"] = lobby_timeout
                if entry:
                    result[int(chat_id_str)] = entry
    return result

# --- Game State and Logic ---
@dataclass
class FazanGame:
    host_id: int
    players: List[Dict]
    player_sequence: List[int]
    current_player_index: int = 0
    last_word: Optional[str] = None
    used_words: Set[str] = field(default_factory=set)
    penalties: Dict[int, str] = field(default_factory=dict)
    eliminated_players: Set[int] = field(default_factory=set)
    is_lobby: bool = True
    timer_scheduled: bool = False
    longest_word: str = ""  # longest word played THIS game, for the /istoric record

    def get_current_player_id(self) -> int:
        if not self.player_sequence:
            return -1
        return self.player_sequence[self.current_player_index]

    def get_current_player_name(self) -> str:
        current_id = self.get_current_player_id()
        if current_id == -1:
            return "Necunoscut"
        return next((p['name'] for p in self.players if p['id'] == current_id), "Necunoscut")

    def next_turn(self):
        if len(self.player_sequence) > 0:
            self.current_player_index = (self.current_player_index + 1) % len(self.player_sequence)

    def remove_player(self, player_id: int):
        if player_id in self.player_sequence:
            removed_index = self.player_sequence.index(player_id)
            self.player_sequence.remove(player_id)

            if removed_index < self.current_player_index:
                self.current_player_index -= 1
            elif removed_index == self.current_player_index:
                if self.current_player_index >= len(self.player_sequence) and len(self.player_sequence) > 0:
                    self.current_player_index = 0

    def get_required_prefix(self) -> Optional[str]:
        if self.last_word and len(self.last_word) >= 2:
            return self.last_word[-2:].lower()
        return None

    def record_word(self, word: str):
        if len(word) > len(self.longest_word):
            self.longest_word = word

# --- Central Game Manager ---
class GameManager:
    def __init__(self):
        self._games: Dict[int, FazanGame] = {}
        self._locks: Dict[int, asyncio.Lock] = {}

    async def get_lock(self, chat_id: int) -> asyncio.Lock:
        if chat_id not in self._locks:
            self._locks[chat_id] = asyncio.Lock()
        return self._locks[chat_id]

    async def get_game(self, chat_id: int) -> Optional[FazanGame]:
        return self._games.get(chat_id)

    async def create_lobby(self, chat_id: int, host_id: int, host_name: str):
        game = FazanGame(host_id=host_id, players=[{'id': host_id, 'name': host_name}], player_sequence=[])
        self._games[chat_id] = game
        logger.info(f"Lobby Fazan creat în chat-ul {chat_id} de {host_name}.")

    async def end_game(self, chat_id: int):
        if chat_id in self._games:
            del self._games[chat_id]
            logger.info(f"Jocul de Fazan s-a terminat în chat-ul {chat_id}.")

# --- Per-chat configuration (admin-adjustable via /setconfig) ---
# Cached in bot_data at startup (via load_all_chat_configs) but the source of truth is the
# chat_config table, so overrides survive a bot restart. Read helpers fall back to the
# module-level defaults above when no override has been set for a given chat.
def get_turn_timer_seconds(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    return context.bot_data.get("chat_config", {}).get(chat_id, {}).get("turn_timer", TURN_TIMER_SECONDS)

def get_lobby_timeout_minutes(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    return context.bot_data.get("chat_config", {}).get(chat_id, {}).get("lobby_timeout", LOBBY_TIMEOUT_MINUTES)

# --- Helper Functions ---
def escape_markdown(text: str) -> str:
    """Helper function to escape Telegram's MarkdownV2 characters."""
    # NOTE: '<' isn't actually a reserved MarkdownV2 character (unlike '>', which is,
    # for blockquotes) -- it was included here by mistake. Escaping a non-reserved
    # character risks Telegram rejecting the message ("can't parse entities"), so drop it.
    #
    # '\' itself must be escaped too, even though Telegram's reserved-character list
    # doesn't spell it out explicitly -- it's the escape character, so a literal backslash
    # left bare (e.g. in a player's display name) would either swallow whatever character
    # follows it or risk a parse error. Escaping it here also means every backslash that
    # survives into the final text is part of an intentional \X pair, which is what makes
    # _strip_markdown_escapes()'s "just remove every backslash" plain-text fallback safe --
    # without this, a literal backslash in a name would sail through unescaped and then get
    # silently deleted by that fallback instead of shown.
    escape_chars = r'\_*[]()~`>#+-=|{}.!'
    return ''.join(f'\\{char}' if char in escape_chars else char for char in text)

def _strip_markdown_escapes(text: str) -> str:
    """Best-effort plain-text fallback: drop MarkdownV2 escape backslashes."""
    return text.replace('\\', '')

async def safe_send_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, **kwargs) -> Optional[Message]:
    """context.bot.send_message(), but falls back to plain text if MarkdownV2 parsing fails
    instead of raising -- a bad escape shouldn't be able to derail a turn."""
    try:
        return await context.bot.send_message(chat_id, text, **kwargs)
    except BadRequest as e:
        msg = str(e).lower()
        if "parse" in msg or "entit" in msg:
            logger.warning(f"MarkdownV2 parse failed, retrying as plain text: {e}")
            kwargs.pop("parse_mode", None)
            return await context.bot.send_message(chat_id, _strip_markdown_escapes(text), **kwargs)
        raise

async def safe_reply_text(message: Message, text: str, **kwargs) -> Optional[Message]:
    """message.reply_text(), with the same MarkdownV2 fallback as safe_send_message."""
    try:
        return await message.reply_text(text, **kwargs)
    except BadRequest as e:
        msg = str(e).lower()
        if "parse" in msg or "entit" in msg:
            logger.warning(f"MarkdownV2 parse failed on reply, retrying as plain text: {e}")
            kwargs.pop("parse_mode", None)
            return await message.reply_text(_strip_markdown_escapes(text), **kwargs)
        raise

async def safe_edit_message_text(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, text: str, **kwargs) -> None:
    """context.bot.edit_message_text(), tolerating the routine failure modes: the message
    already showing this exact text, the message having been deleted, or a parse error."""
    try:
        await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, **kwargs)
    except BadRequest as e:
        msg = str(e).lower()
        if "not modified" in msg:
            return
        if "parse" in msg or "entit" in msg:
            kwargs.pop("parse_mode", None)
            try:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=_strip_markdown_escapes(text), **kwargs)
            except BadRequest as e2:
                logger.warning(f"Could not edit message {message_id} in {chat_id} even as plain text: {e2}")
            return
        logger.warning(f"Could not edit message {message_id} in {chat_id}: {e}")

def cancel_jobs_with_prefix(context: ContextTypes.DEFAULT_TYPE, prefix: str):
    jobs = [job for job in context.job_queue.jobs() if job.name and job.name.startswith(prefix)]
    for job in jobs:
        job.schedule_removal()
        logger.info(f"Cancelled job: {job.name}")

async def cancel_all_jobs_for_chat(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Cancel all jobs for a specific chat."""
    for prefix in (f"turn_timer_{chat_id}", f"start_game_{chat_id}", f"lobby_timeout_{chat_id}"):
        cancel_jobs_with_prefix(context, prefix)

async def lobby_timeout_expired(context: ContextTypes.DEFAULT_TYPE):
    """Cancels a game if the lobby doesn't fill up in time."""
    chat_id = context.job.chat_id
    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)

    async with lock:
        game = await game_manager.get_game(chat_id)
        if game and game.is_lobby:
            logger.info(f"Lobby for game in chat {chat_id} expired.")
            lobby_timeout_minutes = get_lobby_timeout_minutes(context, chat_id)
            await safe_send_message(
                context,
                chat_id,
                f"⏰ Jocul de Fazan a fost anulat deoarece nu s-au alăturat suficienți jucători în cele {lobby_timeout_minutes} minute alocate."
            )
            await game_manager.end_game(chat_id)

async def finalize_game_start(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.chat_id
    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)

    async with lock:
        game = await game_manager.get_game(chat_id)
        if not game or not game.is_lobby:
            return

        await cancel_all_jobs_for_chat(context, chat_id)

        if len(game.players) < 2:
            await safe_send_message(context, chat_id, "Nu s-au strâns suficienți jucători. Joc anulat.")
            await game_manager.end_game(chat_id)
            return

        game.is_lobby = False
        game.player_sequence = [p['id'] for p in game.players]
        random.shuffle(game.player_sequence)
        game.current_player_index = 0

        player_mentions = [f"[{escape_markdown(p['name'])}](tg://user?id={p['id']})" for p in game.players]
        player_list_str = ", ".join(player_mentions)
        start_note = f"🚀 *Jocul a început\\!* 🚀\n\nJucători: {player_list_str}"

        # merged into the first turn announcement instead of a separate message (see announce_turn)
        await announce_turn(context, chat_id, prefix_note=start_note)

async def announce_time_warning(context: ContextTypes.DEFAULT_TYPE):
    """Updates the current turn-card message in place with a shrinking countdown, instead of
    sending a brand-new message for each of the 90s/60s/30s marks. Cuts the number of new
    messages the bot posts per turn (helping stay under Telegram's ~20 msg/min group limit),
    and edits don't re-notify players the way a new message does."""
    job = context.job
    chat_id = job.chat_id
    data = job.data
    player_id = data['player_id']
    remaining_time = data['remaining_time']
    message_id = data['message_id']
    body_text = data['body_text']

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)

    async with lock:
        game = await game_manager.get_game(chat_id)
        if game and not game.is_lobby and game.get_current_player_id() == player_id:
            updated_text = f"{body_text}\n\n⏳ Mai ai {remaining_time} secunde\\!"
            await safe_edit_message_text(context, chat_id, message_id, updated_text, parse_mode=ParseMode.MARKDOWN_V2)

async def turn_timer_expired(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    chat_id = job.chat_id
    player_id = job.data['player_id']

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)

    async with lock:
        game = await game_manager.get_game(chat_id)
        if game and not game.is_lobby and game.get_current_player_id() == player_id:
            player_name = game.get_current_player_name()
            note = f"⏰ Timpul a expirat pentru {escape_markdown(player_name)}\\! Primește o penalizare\\."
            # merged into handle_penalty's own message instead of sending separately
            await handle_penalty(context, chat_id, player_id, start_new_round=True, prefix_note=note)

async def handle_penalty(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    player_id: int,
    start_new_round: bool = False,
    advance_turn: bool = True,
    prefix_note: Optional[str] = None,
):
    """Apply a penalty letter to player_id.

    start_new_round: whether the required-prefix chain resets (True) or the last valid
        word still constrains the next player (False -- e.g. a rejected word doesn't count).
    advance_turn: whether this call should move play to the next player. Leave this True
        unless the caller already advanced the turn itself before calling here (the
        blocking-suffix path in handle_word_message does this). If the player ends up
        eliminated, remove_player() already repositions the turn pointer past them, so we
        must NOT also call next_turn() -- doing both was silently skipping an extra player.
        And if advance_turn is left False when nothing repositioned the pointer (as used to
        happen for timeouts and /pas), the SAME player is announced again instead of the
        turn actually passing on.
    prefix_note: an already-MarkdownV2-escaped note (e.g. "word already used", "chose to
        pass") to fold into the same message as the penalty/elimination notice and the next
        turn announcement, instead of sending it as its own separate message.
    """
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game:
        return

    penalty_word = "FAZAN"
    current_penalty = game.penalties.get(player_id, "")
    if len(current_penalty) < len(penalty_word):
        game.penalties[player_id] = current_penalty + penalty_word[len(current_penalty)]

    player_name = next((p['name'] for p in game.players if p['id'] == player_id), "Jucător")
    penalty_status = game.penalties[player_id]

    note_parts = [prefix_note] if prefix_note else []

    eliminated = False
    if penalty_status == penalty_word:
        eliminated = True
        note_parts.append(f"☠️ {escape_markdown(player_name)} a format `{penalty_status}` și a fost eliminat\\!")
        game.eliminated_players.add(player_id)
        game.remove_player(player_id)

        if len(game.player_sequence) <= 1:
            await safe_send_message(context, chat_id, "\n\n".join(note_parts), parse_mode=ParseMode.MARKDOWN_V2)
            await handle_game_win(context, chat_id)
            return
    else:
        note_parts.append(f"⚠️ *{escape_markdown(player_name)}* are acum: `{penalty_status}`")

    if start_new_round:
        game.last_word = None

    # Advance the turn exactly once: remove_player() already moved the pointer past an
    # eliminated player, so only call next_turn() ourselves when nobody was eliminated AND
    # the caller hasn't already advanced the turn on its own.
    if advance_turn and not eliminated:
        game.next_turn()

    await announce_turn(context, chat_id, prefix_note="\n\n".join(note_parts))

async def handle_game_win(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game:
        return

    await cancel_all_jobs_for_chat(context, chat_id)

    if game.player_sequence:
        winner_id = game.player_sequence[0]
        try:
            winner = await context.bot.get_chat_member(chat_id, winner_id)
            winner_name = winner.user.full_name
            await asyncio.to_thread(log_win, chat_id, winner_id, winner_name)
            await asyncio.to_thread(log_game_history, chat_id, winner_id, winner_name, game.longest_word, len(game.longest_word))
            message_text = f"🏆 Joc terminat\\! 🏆\nCâștigătorul este {escape_markdown(winner_name)}\\! Felicitări\\!"
            await safe_send_message(context, chat_id, message_text, parse_mode=ParseMode.MARKDOWN_V2)
        except Exception as e:
            logger.error(f"Error getting winner info: {e}")
            await asyncio.to_thread(log_game_history, chat_id, None, None, game.longest_word, len(game.longest_word))
            await safe_send_message(context, chat_id, "🏆 Joc terminat! 🏆")
    else:
        await asyncio.to_thread(log_game_history, chat_id, None, None, game.longest_word, len(game.longest_word))
        await safe_send_message(context, chat_id, "Jocul s-a terminat fără niciun câștigător.")

    await game_manager.end_game(chat_id)

async def announce_turn(context: ContextTypes.DEFAULT_TYPE, chat_id: int, prefix_note: Optional[str] = None):
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game or game.is_lobby:
        return

    await cancel_all_jobs_for_chat(context, chat_id)

    player_id = game.get_current_player_id()
    if player_id == -1:
        logger.error("No current player found!")
        return

    try:
        player = await context.bot.get_chat_member(chat_id, player_id)
        player_name = player.user.full_name
    except Exception as e:
        logger.error(f"Error getting player info: {e}")
        player_name = game.get_current_player_name()

    remaining_line = f"👥 {len(game.player_sequence)} jucători rămași\n\n"
    prefix = game.get_required_prefix()
    if prefix:
        body_text = (
            f"{remaining_line}"
            f"👉 Este rândul lui *{escape_markdown(player_name)}*\n\n"
            f"Ultimul cuvânt: `{escape_markdown(game.last_word or 'Niciunul')}`\n"
            f"Trebuie să găsești un cuvânt care începe cu: `{prefix.upper()}`"
        )
    else:
        body_text = (
            f"{remaining_line}"
            f"👉 Este rândul lui *{escape_markdown(player_name)}* să înceapă jocul\\!\n\n"
            f"Poți începe cu orice cuvânt\\."
        )

    turn_timer = get_turn_timer_seconds(context, chat_id)
    full_text = f"{prefix_note}\n\n" if prefix_note else ""
    full_text += f"{body_text}\n\n⏰ Ai {turn_timer} secunde\\!"

    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⏭️ Trece", callback_data="pas")]])
    sent = await safe_send_message(context, chat_id, full_text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=keyboard)

    if sent is not None:
        warnings = [90, 60, 30]
        for time_left in warnings:
            if time_left < turn_timer:
                delay = turn_timer - time_left
                context.job_queue.run_once(
                    announce_time_warning,
                    delay,
                    chat_id=chat_id,
                    name=f"turn_timer_{chat_id}_warn_{time_left}",
                    data={'player_id': player_id, 'remaining_time': time_left, 'message_id': sent.message_id, 'body_text': body_text}
                )

    context.job_queue.run_once(
        turn_timer_expired,
        turn_timer,
        chat_id=chat_id,
        name=f"turn_timer_{chat_id}_final",
        data={'player_id': player_id}
    )

# --- Shared join/pass logic, used by both the /join & /pas commands and their inline buttons ---

async def _join_lobby(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, user_name: str) -> Optional[str]:
    """Add user_id to the current lobby. Returns an error message on failure, or None on
    success (the join announcement is sent from here)."""
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game or not game.is_lobby:
        return "Nu există niciun joc în așteptare. Creează unul nou cu /fazan."

    if user_id in {p['id'] for p in game.players}:
        return "Ești deja în joc."

    game.players.append({'id': user_id, 'name': user_name})
    await asyncio.to_thread(log_game_played, chat_id, user_id, user_name)

    if len(game.players) >= 2 and not game.timer_scheduled:
        game.timer_scheduled = True
        message_text = (
            f"👥 *S\\-au strâns suficienți jucători\\!*\n\n"
            f"Jocul va începe în 30 de secunde\\.\n"
            f"Alți jucători se pot alătura folosind `/join`\\."
        )
        await safe_send_message(context, chat_id, message_text, parse_mode=ParseMode.MARKDOWN_V2)
        context.job_queue.run_once(finalize_game_start, 30, chat_id=chat_id, name=f"start_game_{chat_id}")
    else:
        player_list = ", ".join([escape_markdown(p['name']) for p in game.players])
        message_text = f"✅ *{escape_markdown(user_name)}* s\\-a alăturat\\!\n\nJucători actuali: {player_list}"
        await safe_send_message(context, chat_id, message_text, parse_mode=ParseMode.MARKDOWN_V2)
    return None

async def _leave_lobby(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, user_name: str) -> Optional[str]:
    """Remove user_id from the current lobby (before the game has started)."""
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game or not game.is_lobby:
        return "Nu există niciun lobby activ din care să pleci."
    if user_id not in {p['id'] for p in game.players}:
        return "Nu ești în acest lobby."

    if user_id == game.host_id and len(game.players) == 1:
        await cancel_all_jobs_for_chat(context, chat_id)
        await game_manager.end_game(chat_id)
        await safe_send_message(context, chat_id, "👋 Lobby-ul a fost anulat (organizatorul a plecat și era singurul jucător).")
        return None

    game.players = [p for p in game.players if p['id'] != user_id]
    if game.timer_scheduled and len(game.players) < 2:
        # dropped back below the 2-player minimum after the 30s pre-start countdown had begun
        game.timer_scheduled = False
        cancel_jobs_with_prefix(context, f"start_game_{chat_id}")

    # If the host leaves but others remain, hand off host_id to the next player. Otherwise
    # host_id keeps pointing at someone no longer in game.players: /cancel checks
    # user_id != game.host_id, so it becomes permanently unusable (nobody left can match),
    # and info_command's next(...) lookup for the host's name has no default -- it would
    # raise StopIteration and crash /info outright.
    new_host_note = ""
    if user_id == game.host_id:
        game.host_id = game.players[0]['id']
        new_host_note = f" {escape_markdown(game.players[0]['name'])} este noul organizator\\."

    await safe_send_message(context, chat_id, f"👋 *{escape_markdown(user_name)}* a părăsit lobby\\-ul\\.{new_host_note}", parse_mode=ParseMode.MARKDOWN_V2)
    return None

async def _pass_turn(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, user_name: str) -> Optional[str]:
    """Skip user_id's turn (must currently be their turn)."""
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game or game.is_lobby or user_id != game.get_current_player_id():
        return "Nu este rândul tău sau nu există un joc activ."

    await cancel_all_jobs_for_chat(context, chat_id)
    note = f"*{escape_markdown(user_name)}* a ales să sară peste rând și primește o penalizare\\."
    await handle_penalty(context, chat_id, user_id, start_new_round=True, prefix_note=note)
    return None

# --- Inline button callbacks ---

async def join_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat_id = query.message.chat_id
    user = query.from_user

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        error = await _join_lobby(context, chat_id, user.id, user.full_name)
    await query.answer(text=error, show_alert=bool(error))

async def pas_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat_id = query.message.chat_id
    user = query.from_user

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        error = await _pass_turn(context, chat_id, user.id, user.full_name)
    await query.answer(text=error, show_alert=bool(error))

# --- Main Command Handlers ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat:
        return
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=(
            "👋 Bun venit la Jocul FAZAN\\!\n\n"
            "Comenzi de joc:\n"
            "`/fazan` \\- Creează un lobby pentru un joc nou\n"
            "`/join` \\- Intră într\\-un joc care așteaptă jucători\n"
            "`/leave` \\- Părăsește lobby\\-ul înainte să înceapă jocul\n"
            "`/cancel` \\- Anulează lobby\\-ul tău \\(doar organizatorul\\)\n"
            "`/pas` \\- Sari peste rândul tău \\(primești o penalizare\\)\n"
            "`/profil` \\- Vezi statisticile tale\n"
            "`/info` \\- Vezi starea jocului curent\n"
            "`/top` \\- Vezi clasamentul \\(după victorii\\)\n"
            "`/istoric` \\- Vezi ultimele jocuri din acest chat\n\n"
            "Comenzi Admin:\n"
            "`/stopgame` \\- Oprește forțat jocul curent\n"
            "`/resetscor` \\- Resetează statisticile tuturor jucătorilor\n"
            "`/setconfig turntimer <secunde>` \\- Schimbă timpul pe rundă\n"
            "`/setconfig lobbytimeout <minute>` \\- Schimbă timeout\\-ul lobby\\-ului\n"
            "`/kick` \\(ca răspuns la un mesaj\\) \\- Elimină un jucător dintr\\-un joc activ\n\n"
            "📝 *Reguli pentru cuvinte:*\n"
            "\\- Doar un singur cuvânt per mesaj\n"
            "\\- Doar litere românești \\(a\\-z, ă, â, î, ș, ț\\)\n"
            "\\- Fără emoji, numere sau alte caractere\n"
            "\\- Minimum 2 caractere, maximum 30\n\n"
            "🎮 *Cum se joacă:*\n"
            "\\- Primul jucător începe cu orice cuvânt\n"
            "\\- Următorul jucător trebuie să găsească un cuvânt care începe cu ultimele 2 litere\n"
            "\\- Dacă termini cu o combinație de litere grea, următorul jucător primește penalizare\n"
            "\\- Cine formează FAZAN este eliminat\\!"
        ),
        parse_mode=ParseMode.MARKDOWN_V2
    )

async def fazan_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not update.message or not user:
        return

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)

    async with lock:
        if await game_manager.get_game(chat_id):
            await update.message.reply_text("Un joc este deja în desfășurare sau în așteptare. Folosește `/join` pentru a te alătura.")
            return

        await game_manager.create_lobby(chat_id, user.id, user.full_name)
        await asyncio.to_thread(log_game_played, chat_id, user.id, user.full_name)

        lobby_timeout_minutes = get_lobby_timeout_minutes(context, chat_id)
        context.job_queue.run_once(
            lobby_timeout_expired,
            lobby_timeout_minutes * 60,
            chat_id=chat_id,
            name=f"lobby_timeout_{chat_id}"
        )

        message_text = (
            f"📣 *Lobby creat de {escape_markdown(user.full_name)}\\!*\n\n"
            f"Se așteaptă cel puțin încă un jucător\\.\n\n"
            f"Alătură\\-te cu `/join`\\. Jocul se va anula automat în {lobby_timeout_minutes} minute dacă nu începe\\."
        )
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🎮 Alătură-te", callback_data="join")]])
        await safe_reply_text(update.message, message_text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=keyboard)

async def join_fazan_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not update.message or not user:
        return

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        error = await _join_lobby(context, chat_id, user.id, user.full_name)
    if error:
        await update.message.reply_text(error)

async def leave_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Leave the current lobby, before the game has started."""
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not update.message or not user:
        return

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        error = await _leave_lobby(context, chat_id, user.id, user.full_name)
    if error:
        await update.message.reply_text(error)

async def _cancel_lobby(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> Optional[str]:
    """Instantly cancel a lobby -- host only, and only before the game has started. Chat
    admins already have /stopgame for this (and for active games too); this is the
    self-service version for the host specifically, without needing admin rights."""
    game_manager: GameManager = context.bot_data["game_manager"]
    game = await game_manager.get_game(chat_id)
    if not game or not game.is_lobby:
        return "Nu există niciun lobby activ de anulat."
    if user_id != game.host_id:
        return "Doar organizatorul lobby-ului poate anula jocul (sau așteaptă timeout-ul)."

    await cancel_all_jobs_for_chat(context, chat_id)
    await game_manager.end_game(chat_id)
    return None

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Host-only: instantly cancel the lobby you created, before the game starts."""
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not update.message or not user:
        return

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        error = await _cancel_lobby(context, chat_id, user.id)
    if error:
        await update.message.reply_text(error)
        return
    await safe_send_message(
        context, chat_id,
        f"🚫 *{escape_markdown(user.full_name)}* a anulat lobby\\-ul\\.",
        parse_mode=ParseMode.MARKDOWN_V2
    )

async def handle_word_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle word submissions during the game."""
    if not update.message or not update.effective_user:
        return

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    text = normalize_romanian(update.message.text.strip())

    if not is_valid_word_input(text):
        return

    game_manager: GameManager = context.bot_data["game_manager"]
    word_validator: WordValidator = context.bot_data["word_validator"]
    lock = await game_manager.get_lock(chat_id)

    word = text.lower()

    async with lock:
        game = await game_manager.get_game(chat_id)
        if not game or game.is_lobby:
            return

        if game.get_current_player_id() != user_id:
            return

        required_prefix = game.get_required_prefix()
        if required_prefix and not fold_diacritics(word).startswith(fold_diacritics(required_prefix)):
            note = f"❌ Cuvântul trebuie să înceapă cu `{required_prefix.upper()}`\\!"
            await handle_penalty(context, chat_id, user_id, prefix_note=note)
            return

    # The dexonline lookup can take 1-5s. Deliberately done OUTSIDE the lock -- holding a
    # per-chat lock for that long would freeze every other action in this chat (the turn
    # timer's callbacks, /info, /pas, another player's message) until it returns. Only the
    # actual game-state mutation below (fast, no I/O) needs the lock.
    is_valid, corrected_word = await word_validator.is_valid(word)
    if not is_valid:
        await safe_send_message(
            context,
            chat_id,
            f"❌ '{escape_markdown(word)}' nu este un cuvânt valid\\!",
            parse_mode=ParseMode.MARKDOWN_V2
        )
        # FIX: Do not penalize for an invalid word.
        return

    # Checked against the API-corrected spelling, not the raw input: used_words is
    # populated with final_word below, and dexonline autocorrection means a second
    # player retyping the same raw text (e.g. "masa") that the API corrects to the
    # same already-used word (e.g. "masă") must be caught as a duplicate too --
    # checking raw `word` here let that slip through.
    final_word = corrected_word if corrected_word else word

    async with lock:
        # Re-fetch and re-verify turn ownership: the game may have moved on while we were
        # waiting on the API above (a timeout fired, the player got /kicked, the game was
        # /stopgame'd, ...). No need to re-check required_prefix separately -- last_word
        # (and so get_required_prefix()) only ever changes together with whoever's turn it
        # is, so if get_current_player_id() is still user_id, the prefix hasn't moved either.
        game = await game_manager.get_game(chat_id)
        if not game or game.is_lobby or game.get_current_player_id() != user_id:
            return

        if final_word in game.used_words:
            note = f"❌ Cuvântul '{escape_markdown(final_word)}' a fost deja folosit\\!"
            await handle_penalty(context, chat_id, user_id, prefix_note=note)
            return

        await cancel_all_jobs_for_chat(context, chat_id)

        # BLOCKING_SUFFIXES mixes 2- and 3-character endings ('ct' alongside 'nct'), so a
        # plain final_word[-2:] check can never match the four 3-character entries -- check
        # the longer suffix first, since a match there is more specific.
        word_suffix_2 = final_word[-2:] if len(final_word) >= 2 else ""
        word_suffix_3 = final_word[-3:] if len(final_word) >= 3 else ""
        blocking_suffix = (
            word_suffix_3 if word_suffix_3 in BLOCKING_SUFFIXES
            else word_suffix_2 if word_suffix_2 in BLOCKING_SUFFIXES
            else None
        )
        if blocking_suffix:
            game.used_words.add(final_word)
            game.last_word = final_word
            game.record_word(final_word)
            await asyncio.to_thread(update_longest_word, chat_id, user_id, update.effective_user.full_name, final_word)

            note = (
                f"✅ '{escape_markdown(final_word)}' \\- Cuvânt acceptat\\!\n"
                f"⚠️ Terminarea '{blocking_suffix.upper()}' este blocantă\\!"
            )
            game.next_turn()
            next_player_id = game.get_current_player_id()
            # advance_turn=False: we already moved to next_player_id above, so handle_penalty
            # must not advance again -- that would skip that player entirely.
            await handle_penalty(context, chat_id, next_player_id, start_new_round=True, advance_turn=False, prefix_note=note)
            return

        game.used_words.add(final_word)
        game.last_word = final_word
        game.record_word(final_word)
        await asyncio.to_thread(update_longest_word, chat_id, user_id, update.effective_user.full_name, final_word)

        game.next_turn()
        # merged into the same message as the next turn's announcement, instead of sending
        # the "accepted!" confirmation separately
        await announce_turn(context, chat_id, prefix_note=f"✅ '{escape_markdown(final_word)}' \\- Cuvânt acceptat\\!")

async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show current game information."""
    if not update.message:
        return

    chat_id = update.effective_chat.id
    game_manager: GameManager = context.bot_data["game_manager"]

    game = await game_manager.get_game(chat_id)
    if not game:
        await update.message.reply_text("Nu există niciun joc activ în acest chat.")
        return

    if game.is_lobby:
        player_list = ", ".join([escape_markdown(p['name']) for p in game.players])
        message_text = (
            f"🎮 *Joc în așteptare*\n\n"
            f"Organizator: {escape_markdown(next(p['name'] for p in game.players if p['id'] == game.host_id))}\n"
            f"Jucători \\({len(game.players)}\\): {player_list}\n\n"
            f"Folosește `/join` pentru a te alătura\\!"
        )
    else:
        current_player_name = game.get_current_player_name()
        player_list = []
        for p in game.players:
            if p['id'] in game.eliminated_players:
                # MarkdownV2 strikethrough is a SINGLE tilde on each side (~text~), not
                # GitHub-style ~~text~~ -- doubling it opens and immediately closes two
                # empty strikethrough spans instead of wrapping the name, so eliminated
                # players' names weren't actually rendering struck-through at all.
                player_list.append(f"~{escape_markdown(p['name'])}~")
            else:
                penalty = game.penalties.get(p['id'], "")
                if penalty:
                    player_list.append(f"{escape_markdown(p['name'])} \\({escape_markdown(penalty)}\\)")
                else:
                    player_list.append(escape_markdown(p['name']))

        prefix = game.get_required_prefix()
        prefix_text = f"Următorul cuvânt trebuie să înceapă cu: `{prefix.upper()}`" if prefix else "Primul cuvânt \\- orice"

        message_text = (
            f"🎮 *Joc activ*\n\n"
            f"👥 {len(game.player_sequence)} jucători rămași\n"
            f"Rândul lui: *{escape_markdown(current_player_name)}*\n"
            f"Ultimul cuvânt: `{escape_markdown(game.last_word or 'Niciunul')}`\n"
            f"{prefix_text}\n\n"
            f"Jucători: {', '.join(player_list)}\n"
            f"Cuvinte folosite: {len(game.used_words)}"
        )

    await safe_reply_text(update.message, message_text, parse_mode=ParseMode.MARKDOWN_V2)

async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show player statistics."""
    if not update.message or not update.effective_user:
        return

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    user_name = update.effective_user.full_name

    stats = await asyncio.to_thread(get_player_stats, user_id, chat_id)
    streak = await asyncio.to_thread(get_current_win_streak, chat_id, user_id)
    longest_display = (
        f"`{escape_markdown(stats['longest_word'])}` \\({stats['longest_word_length']} litere\\)"
        if stats["longest_word"] else "niciunul încă"
    )

    message_text = (
        f"📊 *Profilul lui {escape_markdown(user_name)}*\n\n"
        f"🏆 Victorii: {stats['total_wins']}\n"
        f"🎮 Jocuri jucate: {stats['games_played']}\n"
        f"📈 Rata de câștig: {stats['win_rate']}%\n"
        f"🔥 Serie curentă de victorii: {streak}\n"
        f"📏 Cel mai lung cuvânt: {longest_display}"
    )

    await safe_reply_text(update.message, message_text, parse_mode=ParseMode.MARKDOWN_V2)

async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show leaderboard."""
    if not update.message:
        return

    chat_id = update.effective_chat.id
    top_players = await asyncio.to_thread(get_top_players_by_wins, chat_id, 10)

    if not top_players:
        await update.message.reply_text("Nu există încă statistici pentru acest chat.")
        return

    message_lines = ["🏆 *TOP 10 JUCĂTORI* 🏆\n"]
    for i, (username, wins) in enumerate(top_players, 1):
        medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"{i}\\."
        message_lines.append(f"{medal} {escape_markdown(username)} \\- {wins} victorii")

    message_text = "\n".join(message_lines)
    await safe_reply_text(update.message, message_text, parse_mode=ParseMode.MARKDOWN_V2)

async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the last few completed games in this chat."""
    if not update.message:
        return

    chat_id = update.effective_chat.id
    recent = await asyncio.to_thread(get_recent_games, chat_id, 5)
    if not recent:
        await update.message.reply_text("Nu există încă niciun joc încheiat în acest chat.")
        return

    lines = ["📜 *Ultimele jocuri*\n"]
    for winner_username, ended_at, longest_word, longest_word_length in recent:
        try:
            when = datetime.fromisoformat(ended_at).strftime("%d\\.%m %H:%M")
        except ValueError:
            when = escape_markdown(ended_at)
        winner_display = escape_markdown(winner_username) if winner_username else "necunoscut"
        word_note = f" \\(cel mai lung cuvânt: `{escape_markdown(longest_word)}`\\)" if longest_word else ""
        lines.append(f"🏆 {when} \\- {winner_display}{word_note}")

    await safe_reply_text(update.message, "\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)

async def stop_game_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to force stop current game."""
    if not update.message or not update.effective_user:
        return

    chat_id = update.effective_chat.id

    try:
        chat_member = await context.bot.get_chat_member(chat_id, update.effective_user.id)
        if chat_member.status not in ['administrator', 'creator']:
            await update.message.reply_text("Doar administratorii pot opri forțat un joc.")
            return
    except Exception:
        await update.message.reply_text("Nu pot verifica permisiunile tale.")
        return

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)

    async with lock:
        game = await game_manager.get_game(chat_id)
        if not game:
            await update.message.reply_text("Nu există niciun joc activ de oprit.")
            return

        await cancel_all_jobs_for_chat(context, chat_id)
        await game_manager.end_game(chat_id)
        await update.message.reply_text("🛑 Jocul a fost oprit forțat de un administrator.")

async def reset_scores_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to reset all player statistics."""
    if not update.message or not update.effective_user:
        return

    chat_id = update.effective_chat.id

    try:
        chat_member = await context.bot.get_chat_member(chat_id, update.effective_user.id)
        if chat_member.status not in ['administrator', 'creator']:
            await update.message.reply_text("Doar administratorii pot reseta statisticile.")
            return
    except Exception:
        await update.message.reply_text("Nu pot verifica permisiunile tale.")
        return

    await asyncio.to_thread(reset_all_scores, chat_id)
    await update.message.reply_text("🔄 Toate statisticile au fost resetate pentru acest chat.")

async def set_config_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to adjust per-chat settings: turn timer and lobby timeout. Persisted to
    the database so the values survive a bot restart."""
    if not update.message or not update.effective_user:
        return

    chat_id = update.effective_chat.id

    try:
        chat_member = await context.bot.get_chat_member(chat_id, update.effective_user.id)
        if chat_member.status not in ['administrator', 'creator']:
            await update.message.reply_text("Doar administratorii pot schimba setările.")
            return
    except Exception:
        await update.message.reply_text("Nu pot verifica permisiunile tale.")
        return

    args = context.args or []
    if len(args) != 2 or args[0] not in ("turntimer", "lobbytimeout"):
        await safe_reply_text(
            update.message,
            "Utilizare: `/setconfig turntimer <secunde>` sau `/setconfig lobbytimeout <minute>`",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    key, raw_value = args
    try:
        value = int(raw_value)
        if value <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Valoarea trebuie să fie un număr întreg pozitiv.")
        return

    # Bounds check, per key -- an unbounded value (e.g. "turntimer 999999") used to be
    # accepted outright and would leave a chat's games effectively frozen until someone
    # noticed and fixed it.
    if key == "turntimer":
        lo, hi, unit = MIN_TURN_TIMER_SECONDS, MAX_TURN_TIMER_SECONDS, "secunde"
    else:
        lo, hi, unit = MIN_LOBBY_TIMEOUT_MINUTES, MAX_LOBBY_TIMEOUT_MINUTES, "minute"
    if not (lo <= value <= hi):
        await update.message.reply_text(f"Valoarea trebuie să fie între {lo} și {hi} {unit}.")
        return

    chat_config = context.bot_data.setdefault("chat_config", {}).setdefault(chat_id, {})
    if key == "turntimer":
        chat_config["turn_timer"] = value
        await asyncio.to_thread(save_chat_config, chat_id, turn_timer=value)
        await update.message.reply_text(f"⏱️ Timpul pe rundă a fost setat la {value} secunde pentru acest chat (salvat permanent).")
    else:
        chat_config["lobby_timeout"] = value
        await asyncio.to_thread(save_chat_config, chat_id, lobby_timeout=value)
        await update.message.reply_text(f"⏱️ Timeout-ul lobby-ului a fost setat la {value} minute pentru acest chat (salvat permanent).")

async def kick_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: remove a stuck/AFK player from the ACTIVE game. Reply to one of their
    messages with /kick -- reusing remove_player() means this works correctly whether or not
    it's currently their turn."""
    if not update.message or not update.effective_user:
        return

    chat_id = update.effective_chat.id

    try:
        chat_member = await context.bot.get_chat_member(chat_id, update.effective_user.id)
        if chat_member.status not in ['administrator', 'creator']:
            await update.message.reply_text("Doar administratorii pot elimina un jucător.")
            return
    except Exception:
        await update.message.reply_text("Nu pot verifica permisiunile tale.")
        return

    if not update.message.reply_to_message or not update.message.reply_to_message.from_user:
        await update.message.reply_text("Răspunde la un mesaj al jucătorului pe care vrei să-l elimini cu /kick.")
        return
    target = update.message.reply_to_message.from_user

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        game = await game_manager.get_game(chat_id)
        if not game or game.is_lobby:
            await update.message.reply_text("Nu există niciun joc activ.")
            return
        if target.id not in game.player_sequence:
            await update.message.reply_text("Acest jucător nu face parte din jocul activ.")
            return

        await cancel_all_jobs_for_chat(context, chat_id)
        game.eliminated_players.add(target.id)
        game.remove_player(target.id)

        note = f"👢 *{escape_markdown(target.full_name)}* a fost eliminat de un administrator\\."
        if len(game.player_sequence) <= 1:
            await safe_send_message(context, chat_id, note, parse_mode=ParseMode.MARKDOWN_V2)
            await handle_game_win(context, chat_id)
            return

        await announce_turn(context, chat_id, prefix_note=note)

async def pas_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allows a player to skip their turn and receive a penalty."""
    chat_id = update.effective_chat.id
    user = update.effective_user
    if not update.message or not user: return

    game_manager: GameManager = context.bot_data["game_manager"]
    lock = await game_manager.get_lock(chat_id)
    async with lock:
        error = await _pass_turn(context, chat_id, user.id, user.full_name)
    if error:
        await update.message.reply_text(error)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Handle errors."""
    logger.error("Exception while handling an update:", exc_info=context.error)

    if isinstance(update, Update) and update.effective_chat:
        try:
            await context.bot.send_message(
                update.effective_chat.id,
                "❌ A apărut o eroare neașteptată. Te rog încearcă din nou."
            )
        except Exception:
            pass

async def _post_init(application: Application):
    """Register the native '/' command menu once the bot has started."""
    await application.bot.set_my_commands(COMMANDS)

async def _post_shutdown(application: Application):
    """Close the shared httpx client cleanly on shutdown."""
    word_validator: Optional[WordValidator] = application.bot_data.get("word_validator")
    if word_validator:
        await word_validator.aclose()

def main():
    """Start the bot."""
    try:
        init_db()

        application = (
            ApplicationBuilder()
            .token(BOT_TOKEN)
            .post_init(_post_init)
            .post_shutdown(_post_shutdown)
            .build()
        )

        application.bot_data["game_manager"] = GameManager()
        application.bot_data["word_validator"] = WordValidator()
        application.bot_data["chat_config"] = load_all_chat_configs()

        # Add command handlers
        application.add_handler(CommandHandler("start", start_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("fazan", fazan_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("join", join_fazan_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("leave", leave_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("cancel", cancel_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("info", info_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("profil", profile_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("top", top_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("istoric", history_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("stopgame", stop_game_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("resetscor", reset_scores_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("setconfig", set_config_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("kick", kick_command, filters=allowed_group_filter))
        application.add_handler(CommandHandler("pas", pas_command, filters=allowed_group_filter))

        # Inline button handlers (Join / Trece), alongside the equivalent text commands
        application.add_handler(CallbackQueryHandler(join_button_callback, pattern="^join$"))
        application.add_handler(CallbackQueryHandler(pas_button_callback, pattern="^pas$"))

        # Add message handler for word submissions
        application.add_handler(MessageHandler(
            filters.TEXT & ~filters.COMMAND & allowed_group_filter,
            handle_word_message
        ))

        # Add error handler
        application.add_error_handler(error_handler)

        logger.info("Bot started successfully!")
        print("🤖 Fazan Bot is running...")

        # Start the bot
        application.run_polling(allowed_updates=Update.ALL_TYPES)

    except Exception as e:
        logger.error(f"Failed to start bot: {e}")
        print(f"❌ Failed to start bot: {e}")

if __name__ == "__main__":
    main()
