from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import mock
import unittest

from yuri.briefing import DailyBriefing, build_daily_briefing
from yuri.memory.store import MemoryStore
from yuri.voice.session import VoiceSession
from yuri.voice.windows_speech import WindowsSpeech, WindowsSpeechError


class FakeSpeech:
    def __init__(self, recognized_text: str | None) -> None:
        self.recognized_text = recognized_text
        self.spoken: list[str] = []
        self.wake_results = [True]

    def wait_for_wake_phrase(self, phrase: str) -> bool:
        self.wake_phrase = phrase
        return self.wake_results.pop(0)

    def listen(self) -> str | None:
        return self.recognized_text

    def speak(self, text: str) -> None:
        self.spoken.append(text)


class FakeAssistant:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.store = FakeStore()

    def stream_reply(self, conversation_id: int, prompt: str):
        self.prompts.append(prompt)
        yield "Hello "
        yield "there."


class FakeStore:
    def __init__(self) -> None:
        self.due = []
        self.notified: list[int] = []

    def claim_due_reminders(self, limit: int = 1):
        claimed = self.due[:limit]
        self.mark_reminders_notified(claimed)
        return claimed

    def mark_reminders_notified(self, reminders):
        ids = tuple(reminder.id for reminder in reminders)
        self.notified.extend(ids)
        self.due = [reminder for reminder in self.due if reminder.id not in ids]
        return len(ids)


def _completed(args, returncode, stdout, stderr):
    """A finished fake PowerShell process."""
    process = mock.Mock(returncode=returncode)
    process.communicate.return_value = (stdout, stderr)
    process.poll.return_value = returncode
    return process


class WindowsSpeechTests(unittest.TestCase):
    @mock.patch("yuri.voice.windows_speech._shared_speaker")
    def test_speech_cancellation_reaches_the_shared_playback_job(self, shared_speaker):
        stop = Event()
        speech = WindowsSpeech(powershell="powershell.exe", cancel_event=stop)
        speech.speak("Preview")
        stop.set()
        speech.speak("Cancelled preview")
        shared_speaker.return_value.speak.assert_called_once_with("Preview", "", 0, stop)

    @mock.patch("yuri.voice.windows_speech.subprocess.Popen")
    def test_stop_kills_running_speech_without_raising(self, popen: mock.Mock) -> None:
        speech = WindowsSpeech(powershell="powershell.exe", in_process=False)
        process = mock.Mock(returncode=1)
        process.poll.return_value = None  # still talking

        def communicate(timeout=None):
            speech.stop()  # user presses Stop mid-sentence
            return ("", "killed")

        process.communicate.side_effect = communicate
        popen.return_value = process

        speech.speak("A very long briefing")

        process.kill.assert_called_once()

    @mock.patch("yuri.voice.windows_speech.subprocess.Popen")
    def test_recognition_request_uses_configured_language_without_saving_audio(
        self, run: mock.Mock
    ) -> None:
        run.return_value = _completed(
            args=[],
            returncode=0,
            stdout='{"text":"Turn on the light"}',
            stderr="",
        )
        speech = WindowsSpeech(language="en-US", powershell="powershell.exe", in_process=False)

        self.assertEqual(speech.listen(), "Turn on the light")
        request = json.loads(run.call_args.kwargs["env"]["YURI_SAPI_REQUEST"])
        self.assertEqual(request["action"], "listen")
        self.assertEqual(request["language"], "en-US")
        self.assertNotIn("audio", request)

    @mock.patch("yuri.voice.windows_speech.subprocess.Popen")
    def test_synthesis_request_uses_voice_and_rate(self, run: mock.Mock) -> None:
        run.return_value = _completed(
            args=[], returncode=0, stdout="", stderr=""
        )
        speech = WindowsSpeech(
            voice="Microsoft Zira Desktop",
            rate=2,
            powershell="powershell.exe", in_process=False,
        )

        speech.speak("Hello")
        request = json.loads(run.call_args.kwargs["env"]["YURI_SAPI_REQUEST"])
        self.assertEqual(request["action"], "speak")
        self.assertEqual(request["voice"], "Microsoft Zira Desktop")
        self.assertEqual(request["rate"], 2)
        self.assertTrue(request["interruptible"])
        self.assertEqual(request["language"], "en-US")

    @mock.patch("yuri.voice.windows_speech.subprocess.Popen")
    def test_recognition_errors_are_reported(self, run: mock.Mock) -> None:
        run.return_value = _completed(
            args=[], returncode=1, stdout="", stderr="No microphone is configured."
        )
        speech = WindowsSpeech(powershell="powershell.exe", in_process=False)

        with self.assertRaisesRegex(WindowsSpeechError, "No microphone"):
            speech.listen()


class VoiceSessionTests(unittest.TestCase):
    def test_wake_notification_precedes_greeting_and_dispatch(self) -> None:
        speech = FakeSpeech("stop listening")
        stages = []
        speech.speak = lambda _text: stages.append("greeting")
        session = VoiceSession(FakeAssistant(), speech, "Hey Yuri", on_status=lambda _: None,
                               on_wake=lambda: stages.append("wake"))
        self.assertFalse(session._wake_cycle(1))
        self.assertEqual(stages, ["wake", "greeting"])

    def test_wake_mode_exits_when_stop_event_is_set(self) -> None:
        assistant = FakeAssistant()
        speech = FakeSpeech(None)
        stop_event = Event()
        stop_event.set()
        session = VoiceSession(
            assistant,
            speech,
            "Hey Yuri",
            stop_event=stop_event,
        )

        session.run_wake_word(4)

        self.assertFalse(hasattr(speech, "wake_phrase"))
        self.assertEqual(assistant.prompts, [])

    def test_wake_mode_exits_when_user_says_stop_listening(self) -> None:
        assistant = FakeAssistant()
        speech = FakeSpeech("Stop listening.")
        statuses: list[str] = []
        session = VoiceSession(
            assistant, speech, "Hey Yuri", on_status=statuses.append
        )

        session.run_wake_word(4)

        self.assertEqual(speech.wake_phrase, "Hey Yuri")
        self.assertEqual(assistant.prompts, [])
        self.assertIn("Voice mode stopped.", statuses)

    def test_queued_announcements_are_spoken_before_listening(self) -> None:
        import queue

        announcements: queue.Queue[str] = queue.Queue()
        announcements.put("Internet connection established.")
        speech = FakeSpeech("Stop listening.")
        session = VoiceSession(FakeAssistant(), speech, "Hey Yuri", on_status=lambda _: None,
                               announcements=announcements)

        session.run_wake_word(4)

        self.assertEqual(speech.spoken[:1], ["Internet connection established."])

    def test_wake_mode_speaks_briefing_and_marks_due_reminders_after_speech(self) -> None:
        assistant = FakeAssistant()
        assistant.store.due = [SimpleNamespace(id=7, title="Call Alex")]
        speech = FakeSpeech("Stop listening.")
        briefing = DailyBriefing("Good morning. Today is Monday.", tuple(assistant.store.due))
        session = VoiceSession(
            assistant,
            speech,
            "Hey Yuri",
            startup_briefing=briefing,
        )

        session.run_wake_word(4)

        self.assertEqual(speech.spoken[:1], ["Good morning. Today is Monday."])
        self.assertEqual(assistant.store.notified, [7])
        self.assertEqual(assistant.store.due, [])

    def test_snoozing_during_the_briefing_keeps_the_new_alert_pending(self):
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "test.sqlite3")
            now = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
            reminder_id = store.create_reminder("Snoozed during speech", now - timedelta(minutes=1))
            store.create_reminder("Unchanged", now - timedelta(minutes=3))
            later = now + timedelta(minutes=10)
            briefing = build_daily_briefing(store, now)
            speech = mock.Mock()
            speech.speak.side_effect = lambda _text: store.snooze_reminder(reminder_id, later)
            session = VoiceSession(SimpleNamespace(store=store), speech, "Hey Yuri", on_status=lambda _: None,
                                   startup_briefing=briefing)

            session._speak_startup_briefing()

            self.assertEqual(store.due_reminders(now), [])
            occurrences = store.claim_due_reminders(later, limit=2)
            self.assertEqual([item.id for item in occurrences], [reminder_id])
            self.assertEqual(store.claim_due_reminders(later), [])

    def test_wake_word_turn_speaks_response_and_stop_phrase_exits(self) -> None:
        assistant = FakeAssistant()
        speech = FakeSpeech("What is two plus two?")
        statuses: list[str] = []
        session = VoiceSession(
            assistant, speech, "Hey Yuri", on_status=statuses.append
        )

        session._handle_turn(4)

        self.assertEqual(assistant.prompts, ["What is two plus two?"])
        self.assertEqual(speech.spoken, ["Hello there."])
        self.assertIn("YURI is thinking...", statuses)
        self.assertIn("YURI is speaking...", statuses)

    def test_wake_word_greets_user_by_name_then_listens(self) -> None:
        assistant = FakeAssistant()
        speech = FakeSpeech("Stop listening.")
        session = VoiceSession(assistant, speech, "Hey Yuri", on_status=lambda _: None,
                               user_name="Jishnu")

        session.run_wake_word(4)

        self.assertIn("Jishnu", speech.spoken[0])

    def test_command_in_the_same_breath_skips_the_greeting(self) -> None:
        assistant = FakeAssistant()
        speech = FakeSpeech("Stop listening.")
        speech.take_pending_command = lambda: "what's the weather"
        session = VoiceSession(assistant, speech, "Hey Yuri", on_status=lambda _: None)

        session.run_wake_word(4)

        self.assertEqual(assistant.prompts[0], "what's the weather")
        self.assertEqual(speech.spoken[0], "Hello there.")

    def test_stop_phrase_is_not_sent_to_the_model(self) -> None:
        assistant = FakeAssistant()
        speech = FakeSpeech("Stop listening.")
        session = VoiceSession(assistant, speech, "Hey Yuri")

        self.assertFalse(session._handle_turn(4))
        self.assertEqual(assistant.prompts, [])
        self.assertEqual(speech.spoken, [])


if __name__ == "__main__":
    unittest.main()
