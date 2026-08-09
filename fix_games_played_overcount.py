"""
One-time data fix for the games_played double-count bug (see log_win() in faz2.1.py
and the accompanying test_log_win_does_not_double_count_games_played regression test).

Bug: log_win() used to increment games_played on top of the games_played increment
already done by log_game_played() at join/create-lobby time. A win requires having
joined that same game first, so every recorded win added exactly one extra,
spurious +1 to that player's games_played. The correction is therefore exact, not
a heuristic: for every player, games_played_correct = games_played_stored - total_wins.

Usage (run from the fazan project dir, against the REAL rankings.db, after
deploying the log_win() fix and stopping the bot):

    python3 fix_games_played_overcount.py rankings.db

Prints a preview and asks for confirmation before writing anything. Safe to run
more than once -- rows with total_wins == 0 are never touched, and re-running
after a successful fix will show nothing left to do (games_played no longer
exceeds a player's actual join count).
"""
import sqlite3
import sys


def main():
    if len(sys.argv) != 2:
        print("Usage: python3 fix_games_played_overcount.py <path-to-rankings.db>")
        sys.exit(1)

    db_path = sys.argv[1]
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.execute('''
        SELECT chat_id, user_id, username, total_wins, games_played
        FROM player_stats
        WHERE total_wins > 0
    ''')
    affected = cursor.fetchall()

    if not affected:
        print("No players with wins on record. Nothing to do.")
        conn.close()
        return

    print(f"{len(affected)} row(s) will be adjusted (games_played -= total_wins):\n")
    for chat_id, user_id, username, total_wins, games_played in affected:
        new_games_played = games_played - total_wins
        print(f"  chat={chat_id} user={user_id} ({username}): "
              f"games_played {games_played} -> {new_games_played}, total_wins={total_wins}")

    confirm = input("\nApply these changes? [y/N] ").strip().lower()
    if confirm != "y":
        print("Aborted, no changes made.")
        conn.close()
        return

    cursor.execute('''
        UPDATE player_stats
        SET games_played = games_played - total_wins
        WHERE total_wins > 0
    ''')
    conn.commit()
    print(f"\nDone. {cursor.rowcount} row(s) updated.")
    conn.close()


if __name__ == "__main__":
    main()
