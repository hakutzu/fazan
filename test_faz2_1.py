"""
Test suite for faz2.1.py (the Fazan Telegram word-game bot).

The filename has a dot in it, so it can't be imported with a normal `import` statement --
it's loaded by file path via importlib instead. Run with:

    python -m pytest test_faz2_1.py -v

These tests never touch Telegram's network, never touch dexonline.ro, and never touch a
real rankings.db -- DB tests point DATABASE_FILE at a throwaway temp file.
"""
import asyncio
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# A dummy token so the module's top-level `if not BOT_TOKEN: raise ValueError(...)` doesn't
# fire during import. load_dotenv() (called at module import time) does not override an
# already-set env var by default, so this survives even if a real .env exists alongside it.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "TEST-TOKEN-NOT-REAL")

_MODULE_PATH = Path(__file__).parent / "faz2.1.py"
_spec = importlib.util.spec_from_file_location("faz2_1_bot", _MODULE_PATH)
faz = importlib.util.module_from_spec(_spec)
sys.modules["faz2_1_bot"] = faz
_spec.loader.exec_module(faz)


# --------------------------------------------------------------------------- test helpers

def make_players(*names):
    """Return [(id, name), ...] with small sequential ids for readability in assertions."""
    return [(i + 1, name) for i, name in enumerate(names)]


def make_game_and_context(players, current_index=0):
    """Build a real FazanGame + GameManager + a mocked telegram context around it."""
    chat_id = -100999
    game = faz.FazanGame(
        host_id=players[0][0],
        players=[{'id': pid, 'name': name} for pid, name in players],
        player_sequence=[pid for pid, _ in players],
        current_player_index=current_index,
    )
    game.is_lobby = False

    game_manager = faz.GameManager()
    game_manager._games[chat_id] = game

    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.bot.get_chat_member = AsyncMock(side_effect=_fake_get_chat_member(players))
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    return game, game_manager, context, chat_id


def _fake_get_chat_member(players):
    names = {pid: name for pid, name in players}

    async def _get(chat_id, user_id):
        member = MagicMock()
        member.user.full_name = names.get(user_id, "Unknown")
        return member
    return _get


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------- FazanGame unit tests

def test_next_turn_wraps_around():
    game = faz.FazanGame(host_id=1, players=[], player_sequence=[10, 20, 30])
    assert game.get_current_player_id() == 10
    game.next_turn()
    assert game.get_current_player_id() == 20
    game.next_turn()
    assert game.get_current_player_id() == 30
    game.next_turn()
    assert game.get_current_player_id() == 10  # wrapped


def test_remove_current_player_advances_to_next_without_extra_call():
    """remove_player() alone (no next_turn()) should already point at the following player."""
    game = faz.FazanGame(host_id=1, players=[], player_sequence=[10, 20, 30, 40], current_player_index=1)
    assert game.get_current_player_id() == 20
    game.remove_player(20)  # eliminate the current player
    assert game.player_sequence == [10, 30, 40]
    assert game.get_current_player_id() == 30  # the player who was next, without calling next_turn()


def test_remove_current_player_wraps_when_it_was_the_last_index():
    game = faz.FazanGame(host_id=1, players=[], player_sequence=[10, 20, 30], current_player_index=2)
    assert game.get_current_player_id() == 30
    game.remove_player(30)
    assert game.player_sequence == [10, 20]
    assert game.get_current_player_id() == 10  # wrapped to the front


def test_remove_earlier_player_shifts_current_index_down():
    game = faz.FazanGame(host_id=1, players=[], player_sequence=[10, 20, 30, 40], current_player_index=2)
    assert game.get_current_player_id() == 30
    game.remove_player(10)  # remove someone BEFORE the current player
    assert game.player_sequence == [20, 30, 40]
    assert game.get_current_player_id() == 30  # unaffected, still points at 30


def test_get_required_prefix():
    game = faz.FazanGame(host_id=1, players=[], player_sequence=[1])
    assert game.get_required_prefix() is None
    game.last_word = "masa"
    assert game.get_required_prefix() == "sa"
    game.last_word = "a"  # single character: no prefix can be required
    assert game.get_required_prefix() is None


# ------------------------------------------------------------------ pure-function tests

@pytest.mark.parametrize("word,expected", [
    ("masa", True),
    ("șarpe", True),
    ("Șarpe", True),
    ("câine", True),
    ("a", False),          # too short (min 2)
    ("x" * 31, False),     # too long (max 30)
    ("", False),
    ("   ", False),
    ("doua cuvinte", False),   # contains a space
    ("cuvant1", False),        # digit
    ("cuvânt😀", False),       # emoji
])
def test_is_valid_word_input(word, expected):
    assert faz.is_valid_word_input(word) is expected


def test_normalize_romanian_converts_cedilla_to_comma_below():
    # legacy cedilla forms -> correct comma-below forms
    assert faz.normalize_romanian("şoarece") == "șoarece"
    assert faz.normalize_romanian("ţară") == "țară"
    assert faz.normalize_romanian("Şarpe") == "Șarpe"
    assert faz.normalize_romanian("Ţînțar") == "Țînțar"
    # already-correct text is unaffected
    assert faz.normalize_romanian("șoarece țară") == "șoarece țară"
    # mixed within one word
    assert faz.normalize_romanian("ştiinţă") == "știință"


def test_escape_markdown_escapes_reserved_chars_only():
    reserved = set(r'_*[]()~`>#+-=|{}.!')
    sample = "".join(sorted(reserved)) + "abc123<>"
    out = faz.escape_markdown(sample)
    for ch in reserved:
        assert f"\\{ch}" in out
    # '<' is NOT a reserved MarkdownV2 character -- must NOT be escaped
    assert "\\<" not in out
    # plain characters pass through untouched
    assert "abc123" in out


def test_info_command_uses_single_tilde_strikethrough_for_eliminated_players():
    """Regression test: MarkdownV2 strikethrough is ~text~ (single tilde), not GitHub-style
    ~~text~~ -- the doubled form opens and immediately closes two empty strikethrough spans
    instead of wrapping the name, so eliminated players' names weren't rendering
    struck-through at all."""
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)
    game.eliminated_players.add(2)

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message, effective_chat=MagicMock(id=chat_id))

    run(faz.info_command(update, context))

    sent_text = message.reply_text.call_args.args[0]
    assert "~P2~" in sent_text
    assert "~~P2~~" not in sent_text


def test_escape_markdown_also_escapes_a_literal_backslash():
    """Regression test: a literal backslash in content (e.g. a player's display name) must
    be escaped too -- it's the escape character, so a bare one left unescaped risks
    swallowing whatever follows it. It also makes _strip_markdown_escapes()'s "remove every
    backslash" plain-text fallback safe: every backslash reaching it is now guaranteed to be
    part of an intentional \\X escape pair, not a user's own literal character."""
    out = faz.escape_markdown("a\\b")
    assert out == "a\\\\b"
    # the fallback then degrades gracefully (drops the character) instead of crashing/parsing wrong
    assert faz._strip_markdown_escapes(out) == "ab"


# --------------------------------------------------------------- WordValidator (no network)

def test_word_validator_caches_and_only_hits_api_once_per_word():
    validator = faz.WordValidator()
    calls = []

    async def fake_check_api(word):
        calls.append(word)
        if word == "masa":
            return True, "masa"
        return False, None

    validator._check_api = fake_check_api

    assert run(validator.is_valid("masa")) == (True, "masa")
    assert run(validator.is_valid("masa")) == (True, "masa")   # cached, no 2nd API call
    assert run(validator.is_valid("nuexista")) == (False, None)
    assert run(validator.is_valid("nuexista")) == (False, None)  # cached too

    assert calls == ["masa", "nuexista"]


# ------------------------------------------------------------- handle_penalty regression tests
#
# These are the core bug-fix verifications. Before the fix:
#   - a penalty that ELIMINATES a player via the reused-word/wrong-prefix path (start_new_round
#     left False) would advance the turn TWICE (once via remove_player's index shift, once via
#     an unconditional next_turn() call) -- silently skipping the player who should've gone next.
#   - a penalty that does NOT eliminate anyone, via the timeout/`/pas` path (start_new_round=True),
#     never called next_turn() at all -- the SAME player was asked to go again instead of the
#     turn passing on.

def test_elimination_via_rejected_word_does_not_double_skip_a_player():
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=1)  # P2's turn
    game.penalties[2] = "FAZA"  # P2's next penalty letter completes "FAZAN" -> eliminated

    # mirrors how handle_word_message calls this for a reused word / wrong prefix:
    # start_new_round defaults False, advance_turn defaults True
    run(faz.handle_penalty(context, chat_id, 2))

    assert 2 in game.eliminated_players
    assert game.player_sequence == [1, 3]
    assert game.get_current_player_id() == 3, "should land on P3 (the very next player), not skip to P1"


def test_timeout_penalty_without_elimination_still_advances_turn():
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn

    # mirrors turn_timer_expired / pas_command: start_new_round=True, no prior penalties
    run(faz.handle_penalty(context, chat_id, 1, start_new_round=True))

    assert game.penalties[1] == "F"          # got a single penalty letter
    assert game.last_word is None            # chain reset, as intended
    assert game.get_current_player_id() == 2, "turn must move to P2, not stay on P1"


def test_pas_eventually_eliminates_and_still_advances_correctly():
    """/pas four times (no elimination) must each advance the turn; the 5th eliminates."""
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)

    for expected_letters, expected_next in [("F", 2)]:
        run(faz.handle_penalty(context, chat_id, 1, start_new_round=True))
        assert game.penalties[1] == expected_letters
        assert game.get_current_player_id() == expected_next

    # bring P1 back around and rack up the rest of F-A-Z-A "manually" to reach the 5th letter
    game.penalties[1] = "FAZA"
    game.current_player_index = game.player_sequence.index(1)
    run(faz.handle_penalty(context, chat_id, 1, start_new_round=True))  # completes FAZAN -> eliminated

    assert 1 in game.eliminated_players
    assert game.player_sequence == [2, 3]
    assert game.get_current_player_id() in (2, 3)  # game continues normally, not stuck


def test_advance_turn_false_does_not_double_advance_after_caller_pre_advanced():
    """Mirrors the blocking-suffix call site, which advances the turn itself before calling
    handle_penalty(..., advance_turn=False)."""
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn

    game.next_turn()  # simulate handle_word_message's pre-advance: P1 -> P2
    assert game.get_current_player_id() == 2

    run(faz.handle_penalty(context, chat_id, 2, start_new_round=True, advance_turn=False))

    assert game.penalties[2] == "F"
    assert game.get_current_player_id() == 2, "must stay on P2 -- advancing again would skip them"


def test_elimination_down_to_one_player_ends_the_game(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=1)  # P2's turn
    game.penalties[2] = "FAZA"

    run(faz.handle_penalty(context, chat_id, 2))  # eliminates P2, only P1 left -> game should end

    assert run(gm.get_game(chat_id)) is None


# ------------------------------------------------------------------------------- DB tests

def test_db_errors_propagate_instead_of_being_swallowed(tmp_path, monkeypatch):
    bogus_db = tmp_path / "not_a_real_sqlite_file.db"
    bogus_db.write_bytes(b"this is definitely not a valid sqlite database header")
    monkeypatch.setattr(faz, "DATABASE_FILE", str(bogus_db))

    with pytest.raises(sqlite3.DatabaseError):
        faz.get_player_stats(user_id=1, chat_id=-100)


def test_log_win_and_get_player_stats_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    faz.log_win(chat_id=-100, user_id=42, username="Ana")
    stats = faz.get_player_stats(user_id=42, chat_id=-100)

    assert stats["total_wins"] == 1
    assert stats["games_played"] == 1
    assert stats["win_rate"] == 100.0


def test_log_win_does_not_double_count_games_played(tmp_path, monkeypatch):
    """Regression test: a player who joins (log_game_played) and then wins (log_win)
    the same game should end up with games_played == 1, not 2. log_win() must only
    bump total_wins on the ON CONFLICT path -- games_played was already counted at
    join time."""
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    faz.log_game_played(chat_id=-100, user_id=42, username="Ana")
    faz.log_win(chat_id=-100, user_id=42, username="Ana")
    stats = faz.get_player_stats(user_id=42, chat_id=-100)

    assert stats["total_wins"] == 1
    assert stats["games_played"] == 1
    assert stats["win_rate"] == 100.0


# ------------------------------------------------------------------------- QoL: chat config

def test_chat_config_defaults_and_per_chat_override():
    context = MagicMock()
    context.bot_data = {}
    assert faz.get_turn_timer_seconds(context, -100) == faz.TURN_TIMER_SECONDS
    assert faz.get_lobby_timeout_minutes(context, -100) == faz.LOBBY_TIMEOUT_MINUTES

    context.bot_data["chat_config"] = {-100: {"turn_timer": 45, "lobby_timeout": 3}}
    assert faz.get_turn_timer_seconds(context, -100) == 45
    assert faz.get_lobby_timeout_minutes(context, -100) == 3
    # a different, unconfigured chat is unaffected
    assert faz.get_turn_timer_seconds(context, -200) == faz.TURN_TIMER_SECONDS
    assert faz.get_lobby_timeout_minutes(context, -200) == faz.LOBBY_TIMEOUT_MINUTES


# --------------------------------------------------------------- QoL: safe_send/edit/reply

def test_safe_send_message_falls_back_to_plain_text_on_parse_error():
    context = MagicMock()
    calls = []

    async def flaky_send(chat_id, text, **kwargs):
        calls.append((text, kwargs.get("parse_mode")))
        if kwargs.get("parse_mode") is not None:
            raise faz.BadRequest("Can't parse entities: some issue")
        return MagicMock(message_id=999)

    context.bot = AsyncMock()
    context.bot.send_message = AsyncMock(side_effect=flaky_send)

    result = run(faz.safe_send_message(context, -100, "hello \\!", parse_mode=faz.ParseMode.MARKDOWN_V2))

    assert result is not None
    assert len(calls) == 2
    assert calls[0][1] == faz.ParseMode.MARKDOWN_V2   # 1st attempt: markdown, fails
    assert calls[1][1] is None                          # 2nd attempt: no parse_mode
    assert calls[1][0] == "hello !"                     # escape backslashes stripped


def test_safe_send_message_reraises_non_parse_errors():
    context = MagicMock()
    context.bot = AsyncMock()
    context.bot.send_message = AsyncMock(side_effect=faz.BadRequest("Chat not found"))
    with pytest.raises(faz.BadRequest):
        run(faz.safe_send_message(context, -100, "hi"))


def test_safe_reply_text_falls_back_on_parse_error():
    message = MagicMock()
    calls = []

    async def flaky_reply(text, **kwargs):
        calls.append((text, kwargs.get("parse_mode")))
        if kwargs.get("parse_mode") is not None:
            raise faz.BadRequest("can't parse entities")
        return MagicMock()

    message.reply_text = AsyncMock(side_effect=flaky_reply)
    run(faz.safe_reply_text(message, "a\\!", parse_mode=faz.ParseMode.MARKDOWN_V2))

    assert len(calls) == 2
    assert calls[1][0] == "a!"


def test_safe_edit_message_text_tolerates_not_modified():
    context = MagicMock()
    context.bot = AsyncMock()
    context.bot.edit_message_text = AsyncMock(side_effect=faz.BadRequest("Message is not modified"))
    run(faz.safe_edit_message_text(context, -1, 1, "same text"))  # must not raise


def test_safe_edit_message_text_falls_back_on_parse_error():
    context = MagicMock()
    calls = []

    async def flaky_edit(**kwargs):
        calls.append(kwargs.get("parse_mode"))
        if kwargs.get("parse_mode") is not None:
            raise faz.BadRequest("can't parse entities")

    context.bot = AsyncMock()
    context.bot.edit_message_text = AsyncMock(side_effect=flaky_edit)
    run(faz.safe_edit_message_text(context, -1, 1, "x\\!", parse_mode=faz.ParseMode.MARKDOWN_V2))

    assert calls == [faz.ParseMode.MARKDOWN_V2, None]


# ---------------------------------------------------------- QoL: turn card content & button

def test_announce_turn_shows_remaining_players_and_pass_button():
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)

    sent = []

    async def fake_send(chat_id_, text, **kwargs):
        sent.append((text, kwargs))
        return MagicMock(message_id=4242)

    context.bot.send_message = AsyncMock(side_effect=fake_send)

    run(faz.announce_turn(context, chat_id))

    assert len(sent) == 1
    text, kwargs = sent[0]
    assert "3 jucători rămași" in text
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "pas"


def test_announce_turn_merges_prefix_note_into_one_message():
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)

    sent = []
    context.bot.send_message = AsyncMock(side_effect=lambda cid, text, **kw: (sent.append(text), MagicMock(message_id=1))[1])

    run(faz.announce_turn(context, chat_id, prefix_note="✅ 'masa' \\- Cuvânt acceptat\\!"))

    assert len(sent) == 1  # exactly one message for the whole turn resolution
    assert "Cuvânt acceptat" in sent[0]
    assert "jucători rămași" in sent[0]


def test_time_warning_edits_the_turn_card_in_place():
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)

    edits = []

    async def fake_edit(**kwargs):
        edits.append(kwargs)

    context.bot.edit_message_text = AsyncMock(side_effect=fake_edit)
    context.job = MagicMock(chat_id=chat_id, data={
        'player_id': 1, 'remaining_time': 30, 'message_id': 555, 'body_text': "some body",
    })

    run(faz.announce_time_warning(context))

    assert len(edits) == 1
    assert edits[0]["message_id"] == 555
    assert "30 secunde" in edits[0]["text"]
    assert "some body" in edits[0]["text"]


# --------------------------------------------------------------- QoL: join/leave/pas + buttons

def test_join_lobby_adds_player_and_starts_countdown_at_two(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -555
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.job_queue = MagicMock()

    error = run(faz._join_lobby(context, chat_id, 2, "Guest"))

    assert error is None
    assert {p['id'] for p in game.players} == {1, 2}
    assert game.timer_scheduled is True
    context.job_queue.run_once.assert_called_once()


def test_join_lobby_rejects_duplicate_join():
    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -555
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()

    error = run(faz._join_lobby(context, chat_id, 1, "Host"))
    assert error == "Ești deja în joc."


def test_leave_lobby_removes_player():
    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}, {'id': 2, 'name': 'Guest'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -555
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    error = run(faz._leave_lobby(context, chat_id, 2, "Guest"))
    assert error is None
    assert {p['id'] for p in game.players} == {1}


def test_leave_lobby_last_player_cancels_the_game():
    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -555
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    error = run(faz._leave_lobby(context, chat_id, 1, "Host"))
    assert error is None
    assert run(game_manager.get_game(chat_id)) is None


def test_leave_lobby_transfers_host_when_host_leaves_but_others_remain():
    """Regression test: if the host leaves while other players are still in the lobby,
    host_id must be handed off to one of them -- otherwise host_id points at nobody in
    game.players, and both /cancel (checks user_id != host_id) and /info (looks up the
    host's name with no default) break for the rest of the lobby's life."""
    game = faz.FazanGame(host_id=1, players=[
        {'id': 1, 'name': 'Host'}, {'id': 2, 'name': 'Guest'}, {'id': 3, 'name': 'Guest2'},
    ], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -555
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    error = run(faz._leave_lobby(context, chat_id, 1, "Host"))
    assert error is None
    assert {p['id'] for p in game.players} == {2, 3}
    assert game.host_id in {2, 3}                     # handed off, not left dangling on 1
    assert any(p['id'] == game.host_id for p in game.players)  # host_id resolves to a real player

    # and /cancel now works for the new host instead of being permanently stuck
    cancel_error = run(faz._cancel_lobby(context, chat_id, game.host_id))
    assert cancel_error is None


def make_callback_update(chat_id, user_id, user_name):
    update = MagicMock()
    query = MagicMock()
    query.message.chat_id = chat_id
    query.from_user.id = user_id
    query.from_user.full_name = user_name
    query.answer = AsyncMock()
    update.callback_query = query
    return update, query


def test_join_button_callback_delegates_to_join_lobby(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -777
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.job_queue = MagicMock()

    update, query = make_callback_update(chat_id, 2, "Guest")
    run(faz.join_button_callback(update, context))

    assert {p['id'] for p in game.players} == {1, 2}
    query.answer.assert_awaited_once()
    assert query.answer.call_args.kwargs.get("show_alert") is False


def test_pas_button_callback_rejects_when_not_your_turn():
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn
    update, query = make_callback_update(chat_id, 2, "P2")  # P2 tries to pass out of turn

    run(faz.pas_button_callback(update, context))

    query.answer.assert_awaited_once()
    kwargs = query.answer.call_args.kwargs
    assert kwargs.get("show_alert") is True
    assert "rândul" in kwargs.get("text", "")


def test_pas_button_callback_advances_turn_for_current_player():
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn
    update, query = make_callback_update(chat_id, 1, "P1")

    run(faz.pas_button_callback(update, context))

    assert game.penalties[1] == "F"
    assert game.get_current_player_id() == 2   # the fixed handle_penalty logic advances the turn
    query.answer.assert_awaited_once()
    assert query.answer.call_args.kwargs.get("show_alert") is False


def make_message_update(chat_id, user_id, user_name, text):
    message = MagicMock()
    message.text = text
    return MagicMock(
        message=message,
        effective_chat=MagicMock(id=chat_id),
        effective_user=MagicMock(id=user_id, full_name=user_name),
    )


def test_handle_word_message_catches_duplicate_via_autocorrected_form():
    """Regression test: dexonline autocorrection means the word actually recorded in
    used_words (final_word) can differ from a player's raw input (word) -- e.g. "masa"
    gets corrected to "masă". A second player retyping the same raw text must still be
    caught as a duplicate, even though "masa" != "masă" as strings."""
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=1)  # P2's turn
    game.used_words.add("masă")  # already played (in its API-corrected form) earlier

    validator = MagicMock()
    validator.is_valid = AsyncMock(return_value=(True, "masă"))
    context.bot_data["word_validator"] = validator

    update = make_message_update(chat_id, 2, "P2", "masa")

    run(faz.handle_word_message(update, context))

    validator.is_valid.assert_awaited_once_with("masa")
    assert game.penalties.get(2) == "F"             # penalized as a duplicate, not accepted
    assert game.get_current_player_id() == 1        # turn passed on, P2 did not get to play "masa"


def test_handle_word_message_blocks_on_a_three_character_blocking_suffix(tmp_path, monkeypatch):
    """Regression test: BLOCKING_SUFFIXES mixes 2- and 3-character endings (e.g. 'ngh'),
    but the old code only ever checked final_word[-2:], so the four 3-character entries
    ('nct', 'ncs', 'ndv', 'ngh') could never match. "xyngh" ends in the blocking 'ngh',
    but its last two letters ('gh') are NOT separately in BLOCKING_SUFFIXES -- so this
    only passes once the 3-character check is in place."""
    assert "gh" not in faz.BLOCKING_SUFFIXES and "ngh" in faz.BLOCKING_SUFFIXES

    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=1)  # P2's turn

    validator = MagicMock()
    validator.is_valid = AsyncMock(return_value=(True, "xyngh"))  # accepted as-is, no correction
    context.bot_data["word_validator"] = validator

    update = make_message_update(chat_id, 2, "P2", "xyngh")

    run(faz.handle_word_message(update, context))

    assert "xyngh" in game.used_words           # P2's word was still accepted
    # a blocking ending has no valid continuation, so it auto-penalizes whoever's turn
    # comes next (P1, wrapping around in this 2-player game) and resets the prefix chain
    assert game.penalties.get(1) == "F"
    assert game.last_word is None
    assert game.get_current_player_id() == 1


def test_handle_word_message_releases_the_lock_during_the_api_call(tmp_path, monkeypatch):
    """Regression test: the dexonline API call must not hold the per-chat lock -- otherwise
    a slow lookup freezes every other action in this chat (timer callbacks, /info, /pas,
    another player's message) for however long the API takes."""
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()  # the accept path calls update_longest_word(), which touches the DB

    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn

    api_in_flight = asyncio.Event()
    release_api = asyncio.Event()

    async def slow_is_valid(word):
        api_in_flight.set()
        await release_api.wait()
        return True, word

    validator = MagicMock()
    validator.is_valid = slow_is_valid
    context.bot_data["word_validator"] = validator

    update = make_message_update(chat_id, 1, "P1", "salut")

    async def scenario():
        lock = await gm.get_lock(chat_id)
        task = asyncio.create_task(faz.handle_word_message(update, context))
        await api_in_flight.wait()  # handler is now suspended awaiting the (fake) API call

        # If the fix is in place, the lock is free right now -- this must succeed quickly.
        # If the API call were still holding the lock, this would time out instead.
        try:
            await asyncio.wait_for(lock.acquire(), timeout=1.0)
            lock.release()
            acquired = True
        except asyncio.TimeoutError:
            acquired = False

        release_api.set()
        await task
        return acquired

    assert run(scenario()) is True


def test_handle_word_message_discards_stale_submission_if_turn_changed_during_api_call():
    """Regression test: if the turn moves on while the dexonline lookup for a submitted
    word is still in flight (e.g. the per-turn timer fired), the late-arriving word must
    be discarded once the lookup returns, not applied on top of whatever's happened since."""
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn

    async def is_valid_but_turn_moves_on_meanwhile(word):
        game.next_turn()  # simulate e.g. the turn timer firing while this call was in flight
        return True, word

    validator = MagicMock()
    validator.is_valid = is_valid_but_turn_moves_on_meanwhile
    context.bot_data["word_validator"] = validator

    update = make_message_update(chat_id, 1, "P1", "salut")

    run(faz.handle_word_message(update, context))

    assert "salut" not in game.used_words     # P1's now-stale word was not applied
    assert game.get_current_player_id() == 2  # unaffected by the discarded submission


def test_handle_word_message_accepts_a_genuinely_new_autocorrected_word(tmp_path, monkeypatch):
    """Sanity check alongside the regression test above: a word that is NOT already used
    (even after API correction) must still be accepted normally."""
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()  # the accept path calls update_longest_word(), which touches the DB

    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=1)  # P2's turn

    validator = MagicMock()
    validator.is_valid = AsyncMock(return_value=(True, "masă"))
    context.bot_data["word_validator"] = validator

    update = make_message_update(chat_id, 2, "P2", "masa")

    run(faz.handle_word_message(update, context))

    assert "masă" in game.used_words
    assert game.last_word == "masă"
    assert game.penalties.get(2, "") == ""           # no penalty -- accepted normally
    assert game.get_current_player_id() == 1         # turn still passes to the next player


def test_fold_diacritics_maps_to_plain_latin_letters():
    assert faz.fold_diacritics("tăcut") == "tacut"
    assert faz.fold_diacritics("ȘTIȚI") == "STITI"
    assert faz.fold_diacritics("obișnuit") == "obisnuit"
    assert faz.fold_diacritics("salut") == "salut"  # no diacritics: unchanged


def test_handle_word_message_accepts_prefix_typed_without_diacritics(tmp_path, monkeypatch):
    """Regression test: not everyone can type ă/â/î/ș/ț on their phone/keyboard. A player
    typing "tacut" against a required prefix of "tă" (from a last_word like "elită") must
    reach the dexonline lookup -- not get penalized at the plain-string prefix gate before
    the lookup (which does its own, much stronger, autocorrection) ever runs."""
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn
    game.last_word = "elită"  # required prefix is "tă"

    validator = MagicMock()
    validator.is_valid = AsyncMock(return_value=(True, "tăcut"))
    context.bot_data["word_validator"] = validator

    update = make_message_update(chat_id, 1, "P1", "tacut")

    run(faz.handle_word_message(update, context))

    validator.is_valid.assert_awaited_once_with("tacut")   # reached the lookup at all
    assert game.penalties.get(1, "") == ""                 # no prefix-mismatch penalty
    assert "tăcut" in game.used_words
    assert game.get_current_player_id() == 2               # turn passed on normally


# ------------------------------------------------------------------ Round 2: speed & discoverability

def test_word_validator_reuses_a_single_httpx_client():
    v1 = faz.WordValidator()
    v2 = faz.WordValidator()
    # each instance gets its own client (no cross-instance sharing), but a SINGLE instance
    # must reuse the same client object across multiple lookups instead of opening a new
    # one per word (the whole point of this change).
    assert v1.client is not v2.client
    same_client = v1.client
    for _ in range(3):
        assert v1.client is same_client
    run(v1.aclose())
    run(v2.aclose())


def test_post_init_registers_the_command_menu():
    application = MagicMock()
    application.bot.set_my_commands = AsyncMock()

    run(faz._post_init(application))

    application.bot.set_my_commands.assert_awaited_once_with(faz.COMMANDS)
    # admin-only commands must NOT be in the public menu
    public_names = {c.command for c in faz.COMMANDS}
    assert "setconfig" not in public_names
    assert "stopgame" not in public_names
    assert "resetscor" not in public_names
    assert "kick" not in public_names
    # but the player-facing basics are all there
    assert {"start", "fazan", "join", "leave", "pas", "info", "profil", "top", "istoric"} <= public_names


def test_post_shutdown_closes_the_shared_client():
    validator = faz.WordValidator()
    validator.aclose = AsyncMock()
    application = MagicMock()
    application.bot_data = {"word_validator": validator}

    run(faz._post_shutdown(application))

    validator.aclose.assert_awaited_once()


# --------------------------------------------------------------------- Round 2: fun stats & history

def test_update_longest_word_only_grows(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    faz.update_longest_word(-100, 1, "Ana", "casa")
    stats = faz.get_player_stats(1, -100)
    assert stats["longest_word"] == "casa"
    assert stats["longest_word_length"] == 4

    faz.update_longest_word(-100, 1, "Ana", "ab")  # shorter -- must NOT overwrite
    stats = faz.get_player_stats(1, -100)
    assert stats["longest_word"] == "casa"

    faz.update_longest_word(-100, 1, "Ana", "extraordinar")  # longer -- must overwrite
    stats = faz.get_player_stats(1, -100)
    assert stats["longest_word"] == "extraordinar"
    assert stats["longest_word_length"] == len("extraordinar")


def test_game_record_word_tracks_the_longest_word_this_game():
    game = faz.FazanGame(host_id=1, players=[], player_sequence=[1])
    assert game.longest_word == ""
    game.record_word("casa")
    game.record_word("ab")       # shorter, ignored
    game.record_word("bibliotecar")
    assert game.longest_word == "bibliotecar"


def test_game_history_roundtrip_and_win_streak(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    faz.log_game_history(-100, 1, "Ana", "extraordinar", 12)
    faz.log_game_history(-100, 1, "Ana", "masa", 4)
    faz.log_game_history(-100, 2, "Bob", "casa", 4)

    recent = faz.get_recent_games(-100, limit=5)
    assert len(recent) == 3
    assert recent[0][0] == "Bob"   # most recent first

    # Ana won the 1st and 2nd games (streak of 2 as of then), but Bob's win (most recent)
    # breaks Ana's streak -- and starts Bob's own streak of 1.
    assert faz.get_current_win_streak(-100, 1) == 0
    assert faz.get_current_win_streak(-100, 2) == 1


def test_history_command_shows_recent_games(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()
    faz.log_game_history(-100, 1, "Ana", "extraordinar", 12)

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(effective_chat=MagicMock(id=-100), message=message)

    run(faz.history_command(update, MagicMock()))

    message.reply_text.assert_awaited_once()
    text = message.reply_text.call_args.args[0]
    assert "Ana" in text
    assert "extraordinar" in text


def test_history_command_handles_no_games_yet(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(effective_chat=MagicMock(id=-999), message=message)

    run(faz.history_command(update, MagicMock()))
    assert "niciun joc" in message.reply_text.call_args.args[0]


def test_handle_game_win_logs_history_with_the_games_longest_word(tmp_path, monkeypatch):
    """End-to-end: winning a game should record the game's longest_word in game_history,
    not just the win itself."""
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)
    game.longest_word = "bibliotecar"
    game.player_sequence = [1]  # only one player left -> P1 is the winner

    logged = []
    orig = faz.log_game_history
    def spy(*args, **kwargs):
        logged.append(args)
        return orig(*args, **kwargs)
    faz.log_game_history = spy
    try:
        run(faz.handle_game_win(context, chat_id))
    finally:
        faz.log_game_history = orig

    assert len(logged) == 1
    assert logged[0][3] == "bibliotecar"  # longest_word argument


def test_handle_game_win_does_not_block_the_event_loop_during_db_write():
    """Regression test: log_win()/log_game_history() are synchronous sqlite3 calls, so
    handle_game_win() must run them via asyncio.to_thread -- otherwise a slow disk write
    freezes the whole bot (every other chat too), not just this one.

    Proven by racing a concurrent task with a shorter sleep against a (fake, slowed-down)
    log_win(): the concurrent task can only finish DURING handle_game_win's await if the
    event loop was actually free to run it -- impossible if log_win() were blocking the
    thread synchronously instead of running off in a worker thread."""
    import time as _time

    def slow_log_win(chat_id, user_id, username):
        _time.sleep(0.2)

    orig_log_win = faz.log_win
    orig_log_game_history = faz.log_game_history
    faz.log_win = slow_log_win
    faz.log_game_history = lambda *a, **k: None

    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': "P1"}], player_sequence=[1])
    game_manager = faz.GameManager()
    chat_id = -55
    game_manager._games[chat_id] = game

    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.bot.get_chat_member = AsyncMock(side_effect=_fake_get_chat_member([(1, "P1")]))
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    async def scenario():
        flag = {"other_task_ran": False}

        async def other_task():
            await asyncio.sleep(0.05)  # much shorter than log_win's simulated 0.2s
            flag["other_task_ran"] = True

        task = asyncio.create_task(other_task())
        await faz.handle_game_win(context, chat_id)
        result = flag["other_task_ran"]
        await task  # drain cleanly
        return result

    try:
        assert run(scenario()) is True
    finally:
        faz.log_win = orig_log_win
        faz.log_game_history = orig_log_game_history


# ------------------------------------------------------------------------- Round 2: admin /kick

def make_reply_update(chat_id, admin_id, target_id, target_name):
    message = MagicMock()
    message.reply_text = AsyncMock()
    reply_to = MagicMock()
    reply_to.from_user = MagicMock(id=target_id, full_name=target_name)
    message.reply_to_message = reply_to
    update = MagicMock()
    update.message = message
    update.effective_chat = MagicMock(id=chat_id)
    update.effective_user = MagicMock(id=admin_id)
    return update, message


def test_kick_command_requires_admin():
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="member"))

    update, message = make_reply_update(chat_id, admin_id=999, target_id=2, target_name="P2")
    run(faz.kick_command(update, context))

    message.reply_text.assert_awaited_once()
    assert "administratorii" in message.reply_text.call_args.args[0]
    assert {p['id'] for p in game.players} == {1, 2}  # nobody removed


def test_kick_command_requires_a_reply():
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))

    update = MagicMock()
    update.message.reply_to_message = None
    update.message.reply_text = AsyncMock()
    update.effective_chat = MagicMock(id=chat_id)
    update.effective_user = MagicMock(id=1)

    run(faz.kick_command(update, context))
    assert "Răspunde" in update.message.reply_text.call_args.args[0]


def test_kick_command_removes_current_player_and_advances_turn():
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # P1's turn
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))

    update, message = make_reply_update(chat_id, admin_id=99, target_id=1, target_name="P1")
    run(faz.kick_command(update, context))

    assert 1 in game.eliminated_players
    assert game.player_sequence == [2, 3]
    assert game.get_current_player_id() == 2  # remove_player() already advanced past P1


def test_kick_command_removes_non_current_player_without_disturbing_current_turn():
    players = make_players("P1", "P2", "P3")
    game, gm, context, chat_id = make_game_and_context(players, current_index=1)  # P2's turn
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="creator"))

    update, message = make_reply_update(chat_id, admin_id=99, target_id=3, target_name="P3")  # kick P3, not the current player
    run(faz.kick_command(update, context))

    assert 3 in game.eliminated_players
    assert game.player_sequence == [1, 2]
    assert game.get_current_player_id() == 2  # still P2's turn


# --------------------------------------------------------------------- Round 2: persisted /setconfig

def test_init_db_migrates_a_pre_existing_old_schema_database(tmp_path, monkeypatch):
    """A real deployment might already have a rankings.db predating the longest_word columns
    and the game_history/chat_config tables. init_db() must migrate it in place without
    losing the existing rows."""
    db_path = str(tmp_path / "old_schema.db")
    conn = sqlite3.connect(db_path)
    conn.execute('''CREATE TABLE player_stats (
        chat_id TEXT, user_id INTEGER, username TEXT,
        total_wins INTEGER DEFAULT 0, games_played INTEGER DEFAULT 0,
        PRIMARY KEY (chat_id, user_id)
    )''')
    conn.execute("INSERT INTO player_stats VALUES ('-100', 1, 'OldPlayer', 5, 10)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(faz, "DATABASE_FILE", db_path)
    faz.init_db()  # must not raise, and must not wipe the existing row

    stats = faz.get_player_stats(1, -100)
    assert stats["total_wins"] == 5
    assert stats["games_played"] == 10
    assert stats["longest_word"] == ""
    assert stats["longest_word_length"] == 0

    faz.update_longest_word(-100, 1, "OldPlayer", "testcuvant")
    assert faz.get_player_stats(1, -100)["longest_word"] == "testcuvant"


def test_save_and_load_chat_config_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    faz.save_chat_config(-100, turn_timer=45)
    faz.save_chat_config(-100, lobby_timeout=3)   # a second call for the SAME chat, different field
    faz.save_chat_config(-200, turn_timer=90)

    loaded = faz.load_all_chat_configs()
    assert loaded[-100] == {"turn_timer": 45, "lobby_timeout": 3}
    assert loaded[-200] == {"turn_timer": 90}


def test_set_config_command_persists_to_db(tmp_path, monkeypatch):
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    context = MagicMock()
    context.bot_data = {}
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    context.args = ["turntimer", "45"]

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message, effective_chat=MagicMock(id=-100), effective_user=MagicMock(id=1))

    run(faz.set_config_command(update, context))

    assert context.bot_data["chat_config"][-100]["turn_timer"] == 45
    assert faz.load_all_chat_configs()[-100] == {"turn_timer": 45}
    assert "salvat permanent" in message.reply_text.call_args.args[0]


def test_set_config_command_rejects_an_absurdly_large_value(tmp_path, monkeypatch):
    """Regression test: only a lower bound (value > 0) used to be enforced, so
    "/setconfig turntimer 999999" was accepted outright and would leave a chat's games
    effectively frozen (a ~278-hour turn timer) until someone noticed and fixed it."""
    monkeypatch.setattr(faz, "DATABASE_FILE", str(tmp_path / "rankings_test.db"))
    faz.init_db()

    context = MagicMock()
    context.bot_data = {}
    context.bot.get_chat_member = AsyncMock(return_value=MagicMock(status="administrator"))
    context.args = ["turntimer", "999999"]

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message, effective_chat=MagicMock(id=-100), effective_user=MagicMock(id=1))

    run(faz.set_config_command(update, context))

    assert "chat_config" not in context.bot_data or -100 not in context.bot_data.get("chat_config", {})
    assert faz.load_all_chat_configs().get(-100) is None
    reply = message.reply_text.call_args.args[0]
    assert str(faz.MIN_TURN_TIMER_SECONDS) in reply and str(faz.MAX_TURN_TIMER_SECONDS) in reply


# ------------------------------------------------------------------------- Round 3: polish

def test_logging_configured_with_console_and_rotating_file_handlers():
    import logging
    from logging.handlers import RotatingFileHandler
    root_handlers = logging.getLogger().handlers
    assert any(isinstance(h, RotatingFileHandler) for h in root_handlers)
    assert any(type(h) is logging.StreamHandler for h in root_handlers)


def test_cancel_lobby_by_host_succeeds():
    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}, {'id': 2, 'name': 'Guest'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -321
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    error = run(faz._cancel_lobby(context, chat_id, 1))
    assert error is None
    assert run(game_manager.get_game(chat_id)) is None


def test_cancel_lobby_rejects_non_host():
    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}, {'id': 2, 'name': 'Guest'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -321
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}

    error = run(faz._cancel_lobby(context, chat_id, 2))  # Guest, not the host
    assert error == "Doar organizatorul lobby-ului poate anula jocul (sau așteaptă timeout-ul)."
    assert run(game_manager.get_game(chat_id)) is not None  # lobby untouched


def test_cancel_lobby_rejects_when_game_already_started():
    players = make_players("P1", "P2")
    game, gm, context, chat_id = make_game_and_context(players, current_index=0)  # is_lobby=False

    error = run(faz._cancel_lobby(context, chat_id, 1))
    assert error == "Nu există niciun lobby activ de anulat."
    assert run(gm.get_game(chat_id)) is not None  # active game untouched


def test_cancel_lobby_rejects_when_no_game_at_all():
    game_manager = faz.GameManager()
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}

    error = run(faz._cancel_lobby(context, -999, 1))
    assert error == "Nu există niciun lobby activ de anulat."


def test_cancel_command_sends_confirmation_on_success():
    game = faz.FazanGame(host_id=1, players=[{'id': 1, 'name': 'Host'}], player_sequence=[])
    game_manager = faz.GameManager()
    chat_id = -321
    game_manager._games[chat_id] = game
    context = MagicMock()
    context.bot_data = {"game_manager": game_manager}
    context.bot = AsyncMock()
    context.job_queue = MagicMock()
    context.job_queue.jobs.return_value = []

    message = MagicMock()
    message.reply_text = AsyncMock()
    update = MagicMock(message=message, effective_chat=MagicMock(id=chat_id), effective_user=MagicMock(id=1, full_name="Host"))

    run(faz.cancel_command(update, context))

    message.reply_text.assert_not_called()   # success path uses safe_send_message, not reply_text
    context.bot.send_message.assert_awaited_once()
    assert "anulat" in context.bot.send_message.call_args.args[1]


# ---------------------------------------------------------- Round 4: dexonline retry-on-timeout

def test_word_validator_client_follows_redirects():
    """Regression test: dexonline resolves some non-diacritic/inflected forms via a bare HTTP
    301 (e.g. /definitie/parinti/json -> .../p%C4%83rinte/json) rather than the JSON
    "fullTextSearch" field. httpx does NOT follow redirects by default -- without
    follow_redirects=True, raise_for_status() actually raises on that bare 301 (confirmed
    against the live API), and since HTTPStatusError isn't a TransportError it skipped the
    retry path and fell straight to "invalid", wrongly rejecting a real word."""
    validator = faz.WordValidator()
    assert validator.client.follow_redirects is True


def test_check_api_prefers_the_apis_canonical_spelling_over_raw_input():
    """Regression test: once redirects are followed, the confirmed-valid entry may be a
    different inflected form than what was typed (e.g. "parinti" is only actually confirmed
    valid, after the redirect, as "părinte") -- dexonline's own "word" field in the response
    reflects that, and _check_api must prefer it over blindly echoing back the raw input."""
    validator = faz.WordValidator()

    class FakeResponse:
        def raise_for_status(self):
            pass
        def json(self):
            return {"word": "părinte", "definitions": ["some definition"]}

    async def fake_get(url):
        return FakeResponse()

    validator.client.get = fake_get
    result = run(validator._check_api("parinti"))

    assert result == (True, "părinte")


def test_check_api_falls_back_to_raw_input_when_response_has_no_word_field():
    """Sanity check alongside the regression test above: a response with no "word" field
    (as dexonline's real responses looked like before this was checked) must still fall back
    to the raw input instead of returning None."""
    validator = faz.WordValidator()

    class FakeResponse:
        def raise_for_status(self):
            pass
        def json(self):
            return {"definitions": ["some definition"]}  # no "word" key

    async def fake_get(url):
        return FakeResponse()

    validator.client.get = fake_get
    result = run(validator._check_api("masa"))

    assert result == (True, "masa")


def test_check_api_retries_once_on_transient_timeout_then_succeeds():
    """A one-off network blip shouldn't wrongly reject a genuinely valid word."""
    import httpx as _httpx
    validator = faz.WordValidator()
    calls = []

    class FakeResponse:
        def __init__(self, data):
            self._data = data
        def raise_for_status(self):
            pass
        def json(self):
            return self._data

    async def flaky_get(url):
        calls.append(url)
        if len(calls) == 1:
            raise _httpx.TimeoutException("simulated timeout")
        return FakeResponse({"definitions": ["some definition"]})

    validator.client.get = flaky_get
    result = run(validator._check_api("masa", retry_delay=0.01))

    assert result == (True, "masa")
    assert len(calls) == 2, "should have retried exactly once after the timeout"


def test_check_api_gives_up_after_exhausting_retries():
    import httpx as _httpx
    validator = faz.WordValidator()
    calls = []

    async def always_times_out(url):
        calls.append(url)
        raise _httpx.TimeoutException("simulated timeout")

    validator.client.get = always_times_out
    result = run(validator._check_api("necunoscut", max_attempts=3, retry_delay=0.01))

    assert result == (False, None)
    assert len(calls) == 3, "should have tried exactly max_attempts times, no more"


def test_check_api_does_not_retry_a_genuine_not_found_answer():
    """A real 'this word doesn't exist' response is dexonline's actual answer -- retrying
    it would be pointless and just slow down every rejected word."""
    validator = faz.WordValidator()
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass
        def json(self):
            return {"definitions": [], "fullTextSearch": {"results": []}}

    async def fake_get(url):
        calls.append(url)
        return FakeResponse()

    validator.client.get = fake_get
    result = run(validator._check_api("nuexistacuvantulasta", retry_delay=0.01))

    assert result == (False, None)
    assert len(calls) == 1, "a definitive not-found answer must not be retried"


def test_check_api_does_not_retry_a_non_transport_error():
    """A non-network error (e.g. a bug, a malformed response) shouldn't be retried --
    only genuine transport-level issues (timeouts, dropped connections) are."""
    validator = faz.WordValidator()
    calls = []

    async def broken_get(url):
        calls.append(url)
        raise ValueError("something unrelated to the network broke")

    validator.client.get = broken_get
    result = run(validator._check_api("cuvant", retry_delay=0.01))

    assert result == (False, None)
    assert len(calls) == 1, "non-transport errors must not trigger a retry"


def test_check_api_retries_on_connect_error_too_not_just_timeout():
    """httpx.ConnectError is also a TransportError -- confirms the retry isn't narrowly
    scoped to only TimeoutException."""
    import httpx as _httpx
    validator = faz.WordValidator()
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass
        def json(self):
            return {"definitions": ["x"]}

    async def flaky_connect(url):
        calls.append(url)
        if len(calls) == 1:
            raise _httpx.ConnectError("simulated connection drop")
        return FakeResponse()

    validator.client.get = flaky_connect
    result = run(validator._check_api("cuvant", retry_delay=0.01))

    assert result == (True, "cuvant")
    assert len(calls) == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
