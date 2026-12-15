import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

from PIL import Image

import agent_deck as deck
import cursor_ui


class CursorStatusTests(unittest.TestCase):
    def test_live_state_overrides_stale_completion_and_times_out(self):
        now = 1_800_000_000_000
        thread = {"db_status": "completed", "checkpoint_ms": now - 3_600_000}
        for state, expected in [
            ("active", "active"), ("wait", "wait"), ("unread", "done"),
            ("done", "idle"), (None, "idle"),
        ]:
            with self.subTest(state=state):
                status = deck.cursor_thread_activity(dict(thread, live_status=state), now)
                self.assertEqual(status[0], expected)
        with patch.object(deck, "cursor_sidebar", (time.monotonic() - 20, {"A": "wait"})):
            self.assertEqual({}, deck.cursor_sidebar_snapshot())

    def test_unfinished_run_without_recent_checkpoint(self):
        now = 1_800_000_000_000
        thread = {"db_status": "aborted", "unfinished_ms": now - 600_000}
        self.assertEqual(deck.cursor_thread_activity(thread, now)[0], "active")
        self.assertEqual(deck.cursor_thread_activity(thread, now + 10_000_000)[0], "idle")
        thread["blocking"] = True
        self.assertEqual(deck.cursor_thread_activity(thread, now)[0], "wait")

    def test_sidebar_matches_live_chats_without_unarchiving_or_guessing(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.vscdb"
            now = int(time.time() * 1000)
            old = now - 3_600_000
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE composerHeaders (
                    composerId TEXT, value TEXT, recency INTEGER, checkpointAt INTEGER,
                    createdAt INTEGER, isSubagent INTEGER, isArchived INTEGER);
                CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT);
            """)
            for key, name, extras, data in [
                ("1", "Old", {"isArchived": True}, {"name": "Renamed"}),
                ("2", "Blocked", {}, {}),
                ("3", "Archived", {"isArchived": True, "archivedAt": old}, {}),
                ("4", "Same", {}, {}),
                ("5", "Same", {}, {}),
                ("6", "Plan", {"hasPendingPlan": True}, {}),
                ("7", "Finished", {}, {"conversationCheckpointLastUpdatedAt": now}),
                ("8", "Hidden", {"isArchived": True}, {}),
                ("9", "Unseen", {}, {}),
            ]:
                header = {"name": name, **extras}
                db.execute(
                    "INSERT INTO composerHeaders VALUES (?,?,?,?,?,?,?)",
                    (key, json.dumps(header), old, old, old, 0, extras.get("isArchived", 0)),
                )
                db.execute(
                    "INSERT INTO cursorDiskKV VALUES (?,?)",
                    ("composerData:" + key, json.dumps({"status": "completed", **data})),
                )
            db.commit()
            db.close()
            live = {
                "Renamed": "active", "Blocked": "wait", "Archived": "active",
                "Same": "wait", "Unseen": "unread",
            }
            with (
                patch.object(deck, "CURSOR_GLOBAL_DB", path),
                patch.object(deck, "dismissed_cursor_ids", {"1", "2", "3", "8"}),
                patch.object(deck, "cursor_sidebar_snapshot", return_value=live),
            ):
                rows = deck.load_cursor_threads()
                # A deliberate archive must win even if the sidebar is a poll behind.
                self.assertTrue(deck.archive_cursor_in_db("1"))
                self.assertNotIn("1", {r["id"] for r in deck.load_cursor_threads()})
            self.assertEqual(rows[0]["id"], "7")
            self.assertEqual(
                {r["id"]: deck.cursor_thread_activity(r, now)[0] for r in rows},
                {"1": "active", "2": "wait", "4": "idle", "5": "idle",
                 "6": "wait", "7": "done", "9": "done"},
            )
            self.assertTrue(next(r["unread"] for r in rows if r["id"] == "9"))
            self.assertTrue(next(r["archived"] for r in rows if r["id"] == "1"))

    def test_wait_blinks_red_and_takes_precedence_over_work(self):
        self.assertEqual(deck.aggregate_led_mode(["active", "wait"], True), "approval")
        with TemporaryDirectory() as directory, patch.object(deck, "CACHE_DIR", Path(directory)):
            for size in (64, 80):
                colors = []
                for now in (0.1, 0.5):
                    path = deck.render_key(
                        1, {"title": "Feedback"}, "wait", 0, key_size=size,
                        source="cursor", blink_on=deck.approval_blink_on(now),
                    )
                    with Image.open(path) as image:
                        colors.append(image.getpixel((0, 0)))
                self.assertGreater(colors[0][0], colors[1][0])
                self.assertTrue(all(r > max(g, b) for r, g, b in colors))


def button(name, x, y=40, enabled=True):
    return SimpleNamespace(
        CurrentName=name, CurrentIsEnabled=enabled, CurrentIsOffscreen=False,
        CurrentBoundingRectangle=SimpleNamespace(left=x, right=x+24, top=y, bottom=y+24),
    )


class VoiceTests(unittest.TestCase):
    def test_first_press_starts_second_uses_recording_submit(self):
        idle = [button("Start voice input", 32), button("Send message", 64)]
        recording = [
            button("Cancel recording", 0), button("Stop recording", 32),
            button("Send message", 64),
        ]
        # Simulate both UIA discovery and the recheck immediately before each click.
        user32 = MagicMock()
        user32.GetForegroundWindow.return_value = 42
        user32.GetAncestor.return_value = 42
        user32.SetThreadDpiAwarenessContext.return_value = 1
        with (
            patch.object(deck, "remember_selected_ide"),
            patch.object(deck, "application_windows", return_value=[42]),
            patch.object(cursor_ui, "automation"),
            patch.object(cursor_ui, "_find", side_effect=[idle, idle, recording, recording]),
            patch.object(deck.ctypes.windll, "user32", user32),
        ):
            deck.toggle_cursor_voice_input()
            deck.toggle_cursor_voice_input()
        self.assertEqual(user32.SetCursorPos.call_args_list, [call(44, 52), call(76, 52)])
        self.assertEqual(user32.mouse_event.call_count, 4)

    def test_no_click_on_unrelated_send_or_disabled_recording(self):
        send = button("Send message", 64)
        self.assertIsNone(cursor_ui.voice_target([send]))
        for submit in [button("Send message", 64, 200), button("Send message", 64, enabled=False)]:
            target = cursor_ui.voice_target([button("Stop recording", 32), submit])
            self.assertEqual(target, ("busy", None))

    def test_recording_disappears_before_click(self):
        idle = [button("Start voice input", 32), button("Send message", 64)]
        user32 = MagicMock()
        user32.SetThreadDpiAwarenessContext.return_value = 1
        with (
            patch.object(cursor_ui, "_find", return_value=idle),
            patch.object(deck.ctypes.windll, "user32", user32),
        ):
            self.assertFalse(cursor_ui.click_voice_button(None, 42, "send"))
        user32.mouse_event.assert_not_called()

    def test_existing_recording_wins_over_idle_window(self):
        for name in ("Send message", "Queue message", "Steer message", "Send voice input"):
            with self.subTest(name=name):
                submit = button(name, 64)
                windows = [[button("Start voice input", 32)], [button("Stop recording", 32), submit]]
                with patch.object(cursor_ui, "_find", side_effect=windows):
                    self.assertEqual(
                        cursor_ui.find_voice_target(None, [1, 2]), (2, "send", submit)
                    )
