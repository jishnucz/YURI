import io
from datetime import datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from yuri.ai.images import ImageGenerationError
from yuri.config import Settings
from yuri.gui import YuriDesktopApp, _parse_due_date, _parse_reminder_time
from yuri.memory.store import MemoryStore
from yuri.voice.recognition import WakePreview


class ReminderInputTests(unittest.TestCase):
    def test_reminder_input_is_converted_to_local_timezone(self) -> None:
        reminder_time = _parse_reminder_time("2026-11-29 17:30")

        self.assertEqual(reminder_time.strftime("%Y-%m-%d %H:%M"), "2026-11-29 17:30")
        self.assertIsNotNone(reminder_time.utcoffset())

    def test_reminder_input_accepts_timezone_aware_iso_values(self) -> None:
        reminder_time = _parse_reminder_time("2026-11-29T17:30:00+05:30")

        self.assertEqual(reminder_time.utcoffset().total_seconds(), 19800)

    def test_reminder_input_rejects_unparseable_values(self) -> None:
        with self.assertRaises(ValueError):
            _parse_reminder_time("tomorrow evening")


class TaskInputTests(unittest.TestCase):
    def test_optional_task_date_is_normalized_or_empty(self) -> None:
        self.assertEqual(_parse_due_date("2026-11-30"), "2026-11-30")
        self.assertIsNone(_parse_due_date(""))

    def test_invalid_calendar_date_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            _parse_due_date("2026-02-31")


@unittest.skipUnless(sys.platform == "win32", "Windows desktop smoke test")
class DesktopSmokeTests(unittest.TestCase):
    def test_small_window_chat_local_commands_cancellation_and_gallery(self):
        directory = self.enterContext(TemporaryDirectory())
        settings = Settings(database_path=Path(directory) / "test.db",
                            ollama_base_url="http://127.0.0.1:1", timeout_seconds=1, start_listening=False)
        store = MemoryStore(settings.database_path)
        old = store.create_conversation()
        store.add_message(old, "user", "The archive keyword is apples.")
        root = tk.Tk()
        errors = []
        root.report_callback_exception = lambda *_error: errors.append(_error[1])
        with patch("yuri.gui.ApiClient.load", return_value=None), patch.multiple(
            YuriDesktopApp, _start_voice_session=lambda self, announce_briefing=True: None,
            _hotkey_worker=lambda self: None,
            _check_google_alerts=lambda self: None,
            _refresh_google_status=lambda self: self._events.put(("google_status", "Not connected")),
            _check_network=lambda self: self._network_changed(False),
        ):
            app = YuriDesktopApp(root, settings, store)
        app.assistant._cloud = False
        self.addCleanup(app.close)
        root.geometry("980x620")

        def until(predicate):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                root.update()
                if predicate():
                    return
                time.sleep(0.01)
            self.fail(f"The desktop did not reach the expected state. Tk errors: {errors}")

        root.update()
        self.assertEqual(app.notebook.index(app.notebook.select()), 0)
        app._wake_enabled = True
        wake_session = Event()
        app._voice_stop_event = wake_session
        app._close_window()
        until(lambda: root.state() == "iconic")
        app._events.put(("wake_detected", Event()))
        until(app._events.empty)
        self.assertEqual(root.state(), "iconic")
        app._events.put(("wake_detected", wake_session))
        until(lambda: root.state() == "normal")
        app._wake_enabled = False
        self.assertIn("archive keyword", app.transcript.get("1.0", "end"))
        app._new_conversation()
        self.assertIn("How can I help today?", app.transcript.get("1.0", "end"))
        app.message_entry.insert(0, "add task Review the plan")
        app._send_message()
        until(lambda: app._chat_control is None)
        self.assertIn("Added to your tasks", app.transcript.get("1.0", "end"))
        self.assertIn("1 open task ·", app._today_work.cget("text"))
        self.assertTrue(app._start_chat("remind me in 10 minutes to stretch"))
        until(lambda: app._chat_control is None)
        self.assertTrue(store.list_reminders())
        app._open_conversation(store.search_conversations("apples")[0].id)
        self.assertEqual(app.conversation_id, old)
        app.memory_entry.insert(0, "A saved local note")
        app._save_memory()
        self.assertTrue(store.search_memories("saved local note"))

        self.assertTrue(app._start_chat("Please write a haiku."))
        until(lambda: app._chat_control is None)
        self.assertIn("could not answer", app.transcript.get("1.0", "end"))
        self.assertEqual(app.chat_status.cget("text"), "Reply failed")

        slow_finished = Event()

        def slow_reply(*_args, **_kwargs):
            try:
                time.sleep(0.15)
                yield "Late reply"
            finally:
                slow_finished.set()

        with patch.object(app.assistant, "stream_reply", side_effect=slow_reply):
            app._start_chat("Slow question")
            app._cancel_chat()
            until(lambda: slow_finished.is_set() and app._events.empty())
        self.assertIn("Reply cancelled", app.transcript.get("1.0", "end"))
        self.assertNotIn("Late reply", app.transcript.get("1.0", "end"))

        app.local_only_button.invoke()
        self.assertIn("local Ollama", app.chat_route.cget("text"))
        with patch.object(app.assistant, "stream_reply", return_value=iter(["Local answer"])) as reply:
            self.assertTrue(app._start_chat("A local question"))
            until(lambda: app._chat_control is None)
            self.assertTrue(reply.call_args.kwargs["local_only"])

        started, finish_stop = Event(), Event()

        def cancel_hermes(*_args, control, **_kwargs):
            control.source = "Hermes · local Ollama"
            control.changed_files.append("approved.txt")
            started.set()
            finish_stop.wait(3)
            control.hermes_stop = "Hermes · run ended (cancelled)"
            control.check()
            yield "Unexpected reply"

        app.assistant.use_hermes = True
        with patch.object(app.assistant, "stream_reply", side_effect=cancel_hermes):
            app._start_chat("An agent request")
            until(started.is_set)
            app._cancel_chat()
            self.assertIn("cancellation requested", app.chat_status.cget("text"))
            self.assertIsNotNone(app._chat_control)
            finish_stop.set()
            until(lambda: app._chat_control is None)
        app.assistant.use_hermes = False
        self.assertIn("run ended (cancelled)", app.chat_status.cget("text"))
        self.assertIn("Edits applied before cancellation: approved.txt", app.transcript.get("1.0", "end"))

        def request_edit(*_args, control, **_kwargs):
            approved = control.approve("sample.txt", "-Before\n+After\n")
            yield "Edit approved" if approved else "Edit declined"

        with patch.object(app.assistant, "stream_reply", side_effect=request_edit):
            self.assertTrue(app._start_chat("Change sample.txt"))
            until(lambda: app._approval_dialog is not None)
            dialog, review = app._approval_dialog
            self.assertEqual(dialog.title(), "Review Hermes edit")
            self.assertEqual(review.path, "sample.txt")
            app._finish_review(False)
            until(lambda: app._chat_control is None)
        self.assertIn("Edit declined", app.transcript.get("1.0", "end"))

        wake_stop = Event()
        app._wake_enabled = True
        app._voice_thread = Mock()
        app._voice_listener = Mock()
        app._voice_stop_event = wake_stop
        mic = Mock()
        mic.listen.return_value = "Add task this sentence is a microphone test"
        with patch.object(app, "_listener", return_value=mic) as open_listener, patch.object(
            app, "_start_voice_session",
        ) as restart_wake:
            app._push_to_talk(diagnostic="microphone")
            self.assertTrue(wake_stop.is_set())
            open_listener.assert_not_called()
            app._events.put(("voice_stopped", wake_stop))
            until(lambda: not app._ptt_busy)
            mic.close.assert_called_once()
            restart_wake.assert_called_once_with(announce_briefing=False)
        self.assertIn("Heard: Add task", app.voice_test_label.cget("text"))
        self.assertEqual(len(store.list_tasks()), 1)
        app._wake_enabled = False

        wake_preview = Mock()
        wake_preview.check_wake_phrase.return_value = WakePreview(
            True, "Hey Yuri. Add task preview only.", "Add task preview only",
        )
        previous_messages = store.conversation_messages(app.conversation_id)
        with patch.object(app, "_listener", return_value=wake_preview):
            app._push_to_talk(diagnostic="wake")
            until(lambda: not app._ptt_busy)
        wake_preview.check_wake_phrase.assert_called_once_with("Hey Yuri", settings.speech_timeout_seconds)
        self.assertIn("Wake phrase matched", app.voice_test_label.cget("text"))
        self.assertIn("Add task preview only", app.voice_test_label.cget("text"))
        self.assertEqual(store.conversation_messages(app.conversation_id), previous_messages)
        self.assertEqual(len(store.list_tasks()), 1)

        playback_started, playback_release = Event(), Event()
        self.addCleanup(playback_release.set)
        speaker = Mock()

        def play_preview(_text):
            playback_started.set()
            playback_release.wait(4)

        speaker.speak.side_effect = play_preview
        speaker.stop.side_effect = playback_release.set
        with patch("yuri.gui.WindowsSpeech", return_value=speaker):
            app._test_voice()
            until(playback_started.is_set)
            app._escape()
            speaker.stop.assert_called_once()
            until(lambda: app._speaker_preview_stop is None)
        self.assertEqual(app.status_label.cget("text"), "Speech stopped.")

        tomorrow = datetime.now().astimezone() + timedelta(days=1)
        app.reminder_title_entry.insert(0, "Routine check")
        app.reminder_time_entry.delete(0, "end")
        app.reminder_time_entry.insert(0, tomorrow.strftime("%Y-%m-%d %H:%M"))
        app.reminder_repeat.set("Every day")
        app._add_reminder()
        routine = next(reminder for reminder in store.list_reminders() if reminder.title == "Routine check")
        self.assertEqual(routine.repeat.pattern, "day")
        app.reminder_list.selection_set(app._reminder_ids.index(routine.id))
        app._snooze_reminder()
        updated = next(reminder for reminder in store.list_reminders() if reminder.id == routine.id)
        self.assertEqual(updated.repeat, routine.repeat)
        self.assertGreater(datetime.fromisoformat(updated.remind_at), datetime.now().astimezone())

        for index in range(6):
            app._select_tab(index)
            root.update()
            page = app.notebook.nametowidget(app.notebook.select())
            self.assertTrue(page.winfo_ismapped())
            self.assertGreater(page.winfo_width(), 650)
        self.assertEqual(app.google_label.cget("text"), "Not connected")
        self.assertIn("Offline", app._summary_label.cget("text"))

        app._select_tab(4)
        backup, restored, transcript = (Path(directory) / name for name in ("copy.db", "restored.db", "chat.txt"))
        with patch("yuri.gui.filedialog.asksaveasfilename", side_effect=[str(backup), str(restored), str(transcript)]), patch(
            "yuri.gui.filedialog.askopenfilename", return_value=str(backup),
        ):
            app.data_buttons[0].invoke()
            until(lambda: not app._data_running)
            self.assertIn("Backup saved", app.data_status.cget("text"))
            app.data_buttons[1].invoke()
            until(lambda: not app._data_running)
            self.assertIn("Restored to", app.data_status.cget("text"))
            app.data_buttons[2].invoke()
            until(lambda: not app._data_running)
            self.assertIn("Chat exported", app.data_status.cget("text"))
        self.assertEqual(MemoryStore(restored).list_tasks(), store.list_tasks())
        self.assertIn("YURI conversation", transcript.read_text(encoding="utf-8"))
        self.assertEqual(app.store.database_path, settings.database_path)
        app._select_tab(5)

        app.images.prompt.insert("1.0", "A test image")
        with patch("yuri.image_panel.generate_image", side_effect=ImageGenerationError("Offline fixture")):
            app.images._generate()
            until(lambda: not app.images._busy)
        self.assertIsNone(app.images.generated)
        self.assertEqual(app.images.status.cget("text"), "Offline fixture")
        buffer = io.BytesIO()
        Image.new("RGB", (1024, 1024), "navy").save(buffer, "PNG")
        with patch("yuri.image_panel.generate_image", return_value=buffer.getvalue()):
            app.images._generate()
            until(lambda: not app.images._busy)
        self.assertGreater(app.images.photo.width(), 100)
        with patch("yuri.image_panel.save_generated_image", side_effect=PermissionError):
            app.images._save()
            until(lambda: not app.images._saving)
        self.assertEqual(app.images.generated, buffer.getvalue())
        self.assertIn("writable gallery folder", app.images.status.cget("text"))
        app.images._save()
        until(lambda: not app.images._saving)
        self.assertTrue(app.images.paths[0].is_file())
        self.assertEqual(app.images.paths[0].read_bytes(), buffer.getvalue())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
