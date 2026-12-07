import os
from pathlib import Path
from unittest import mock
import unittest

from yuri.config import Settings


class SettingsTests(unittest.TestCase):
    def test_defaults_select_local_ollama_and_requested_model(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.ollama_base_url, "http://127.0.0.1:11434")
        self.assertEqual(settings.model, "qwen3.5:4b")
        self.assertEqual(settings.speech_voice, "Microsoft Zira Desktop")
        self.assertEqual(settings.context_messages, 20)

    def test_speech_voice_can_be_overridden_by_environment(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"YURI_SPEECH_VOICE": "Microsoft David Desktop"},
            clear=True,
        ):
            settings = Settings.from_env()

        self.assertEqual(settings.speech_voice, "Microsoft David Desktop")

    def test_remote_ollama_endpoint_is_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"OLLAMA_BASE_URL": "https://example.com"}):
            with self.assertRaisesRegex(ValueError, "must be a local HTTP URL"):
                Settings.from_env()

    def test_context_limit_must_not_be_negative(self) -> None:
        with mock.patch.dict(os.environ, {"YURI_CONTEXT_MESSAGES": "-1"}):
            with self.assertRaisesRegex(ValueError, "cannot be negative"):
                Settings.from_env()

    def test_speech_rate_is_limited_to_windows_supported_range(self) -> None:
        with mock.patch.dict(os.environ, {"YURI_SPEECH_RATE": "11"}):
            with self.assertRaisesRegex(ValueError, "between -10 and 10"):
                Settings.from_env()

    def test_google_client_path_is_optional_and_read_from_environment(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"YURI_GOOGLE_CLIENT_FILE": r"C:\Users\me\AppData\google-client.json"},
            clear=True,
        ):
            settings = Settings.from_env()

        self.assertEqual(
            settings.google_client_file,
            Path(r"C:\Users\me\AppData\google-client.json"),
        )


if __name__ == "__main__":
    unittest.main()
