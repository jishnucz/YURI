import unittest
from unittest import mock

import numpy as np

from yuri.skills import run_skill
from yuri.voice.whisper_listener import WhisperSpeech, match_wake


class WakeWordTests(unittest.TestCase):
    def test_custom_wake_phrase_is_anchored_and_rejects_default_wake_word(self) -> None:
        self.assertEqual(match_wake("Hey, Atlas! Show my tasks.", "Hey Atlas"), (True, "Show my tasks"))
        self.assertEqual(match_wake("Please tell Hey Atlas about this", "Hey Atlas"), (False, ""))
        self.assertEqual(match_wake("Hey Yuri, check my mail", "Hey Atlas"), (False, ""))

    def test_wake_variants_and_same_breath_commands(self) -> None:
        self.assertEqual(match_wake("Hey Yuri."), (True, ""))
        self.assertEqual(match_wake("Hey, Yuri, what's the weather like today?"),
                         (True, "what's the weather like today"))
        self.assertEqual(match_wake("Yuri check my email"), (True, "check my email"))
        self.assertEqual(match_wake("Hi Yury."), (True, ""))
        self.assertEqual(match_wake("I was talking to Laura"), (False, ""))
        self.assertEqual(match_wake("The euro is strong"), (False, ""))
        # Accent spellings after a greeting wake her; ordinary sentences don't.
        self.assertEqual(match_wake("Hi Yoorie, check my email"), (True, "check my email"))
        self.assertEqual(match_wake("Heyuri what time is it"), (True, "what time is it"))
        self.assertEqual(match_wake("Hey Juri"), (True, ""))
        self.assertEqual(match_wake("Hey, your phone is ringing"), (False, ""))
        self.assertEqual(match_wake("Hi there"), (False, ""))
        self.assertEqual(match_wake("Hello, Laura"), (False, ""))

    def test_reply_is_split_into_speakable_sentences(self) -> None:
        from yuri.voice.session import split_sentences

        self.assertEqual(split_sentences("Hi Jishnu. It is 3.5 degrees! **Bold** nex"),
                         (["Hi Jishnu.", "It is 3.5 degrees!"], "**Bold** nex"))
        self.assertEqual(split_sentences("- one\n- two\n"), (["one", "two"], ""))


class WhisperSpeechTests(unittest.TestCase):
    def test_wake_preview_returns_both_transcript_and_command_without_dispatch(self) -> None:
        speech = WhisperSpeech(mock.Mock(), recorder=lambda **_kwargs: np.ones(1600, np.float32),
                               transcriber=lambda _: "Hey Atlas. Complete task one.")
        preview = speech.check_wake_phrase("Hey Atlas")
        self.assertTrue(preview.matched)
        self.assertIn("Hey Atlas", preview.transcript)
        self.assertEqual(preview.command, "Complete task one")
        self.assertIsNone(speech.take_pending_command())
        self.assertFalse(speech.check_wake_phrase("Hey Yuri").matched)

    def test_activity_trigger_keeps_a_quiet_wake_phrase_before_the_command(self) -> None:
        def frame(level):
            return np.full(480, level, dtype=np.float32)

        microphone = mock.Mock(rate=16000)
        microphone.read_frame.side_effect = (
            [frame(0)] * 6 + [frame(0.0004)] * 8 + [frame(0)] * 16
            + [frame(0.004)] * 3 + [frame(0)] * 28
        )
        speech = WhisperSpeech(mock.Mock())
        with mock.patch.object(speech, "_open_stream", return_value=microphone):
            audio = speech._record_utterance(wait_seconds=3, max_seconds=5)
        self.assertIsNotNone(audio)
        self.assertEqual(int(np.count_nonzero(np.isclose(audio, 0.09))), 8 * 480)

    def test_custom_phrase_and_cancellation_survive_the_recorder_boundary(self) -> None:
        from threading import Event

        record = mock.Mock(return_value=np.ones(1600, np.float32))
        cancel = Event()
        speech = WhisperSpeech(mock.Mock(), recorder=record, transcriber=lambda _: "Hey Atlas. Show my tasks.",
                               cancel_event=cancel)
        self.assertTrue(speech.wait_for_wake_phrase("Hey Atlas"))
        self.assertEqual(speech.take_pending_command(), "Show my tasks")
        cancel.set()
        self.assertIsNone(speech.listen())
        self.assertFalse(speech.wait_for_wake_phrase("Hey Atlas"))
        record.assert_called_once()

    def _speech(self, transcript: str, audio: object = np.zeros(1600, np.float32)) -> WhisperSpeech:
        return WhisperSpeech(mock.Mock(), recorder=lambda **_: audio, transcriber=lambda _a: transcript)

    def test_wake_keeps_the_command_for_the_session(self) -> None:
        speech = self._speech("Hey Yuri, any packages?")
        self.assertTrue(speech.wait_for_wake_phrase("Hey Yuri"))
        self.assertEqual(speech.take_pending_command(), "any packages")
        self.assertIsNone(speech.take_pending_command())

    def test_silence_and_whisper_noise_words_are_not_speech(self) -> None:
        self.assertIsNone(self._speech("", audio=None).listen())
        self.assertIsNone(self._speech(" Thank you.").listen())
        self.assertEqual(self._speech(" Check my email.").listen(), "Check my email.")

    def test_speaking_and_stopping_use_the_windows_voice(self) -> None:
        speech = self._speech("")
        speech.speak("Hello")
        speech.stop()
        speech.voice.speak.assert_called_once_with("Hello")
        speech.voice.stop.assert_called_once()


class LooseCommandTests(unittest.TestCase):
    @mock.patch("yuri.skills.google_summary", return_value="inbox")
    @mock.patch("yuri.skills.load_services", return_value=None)
    def test_loose_phrasing_reaches_commands_but_writing_does_not(self, _load, _g) -> None:
        self.assertEqual(run_skill("do I have any new mails?", None), "inbox")
        self.assertIn("shipping emails", run_skill("is my parcel coming", None))
        self.assertIsNone(run_skill("write an email to my boss", None))
        self.assertIsNone(run_skill("explain how email works", None))

    @mock.patch("yuri.profile._path")
    @mock.patch("yuri.skills._get")
    def test_weather_uses_the_city_you_set(self, get: mock.Mock, path: mock.Mock) -> None:
        import json
        import tempfile
        from pathlib import Path

        path.return_value = Path(tempfile.mkdtemp()) / "profile.json"
        get.side_effect = [
            json.dumps({"results": [{"name": "Kannur", "latitude": 11.87, "longitude": 75.37}]}).encode(),
            json.dumps({"current": {"temperature_2m": 25.4, "apparent_temperature": 27.1,
                                    "relative_humidity_2m": 66, "weather_code": 61,
                                    "wind_speed_10m": 11}}).encode(),
        ]
        with mock.patch.dict("os.environ", {"YURI_WEATHER_LOCATION": ""}):
            run_skill("I live in Kannur", None)
            self.assertEqual(
                run_skill("weather", None),
                "In Kannur it's 25 degrees and light rain, feels like 27, humidity 66 percent, "
                "wind 11 kilometres an hour.",
            )
        self.assertIn("name=Kannur", get.call_args_list[0].args[0])

    @mock.patch("yuri.profile._path")
    def test_user_can_set_their_name(self, path: mock.Mock) -> None:
        import tempfile
        from pathlib import Path

        path.return_value = Path(tempfile.mkdtemp()) / "profile.json"
        with mock.patch.dict("os.environ", {"YURI_USER_NAME": ""}):
            self.assertIn("Jishnu", run_skill("call me jishnu", None))
            self.assertEqual(run_skill("what's my name", None), "You're Jishnu.")


if __name__ == "__main__":
    unittest.main()
