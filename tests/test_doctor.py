from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import numpy as np

from yuri.config import Settings
from yuri.doctor import run_checks
from yuri.memory.store import MemoryStore


class DiagnosticsTests(unittest.TestCase):
    def test_configured_cloud_chat_is_reported_without_sending_a_completion(self):
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "test.sqlite3", speech_engine="windows")
            assistant = mock.Mock(store=MemoryStore(settings.database_path), use_hermes=False)
            assistant.client.list_models.return_value = [settings.model]
            cloud = assistant.cloud_client.return_value
            cloud.stream_chat.return_value = iter(["OK"])
            microphone = mock.Mock(name="Microphone", rate=16000)
            microphone.read_frame.return_value = np.zeros(64)
            with mock.patch("yuri.doctor.network.is_online", return_value=True), mock.patch(
                "yuri.doctor.image_key", return_value="",
            ), mock.patch("yuri.doctor.load_services", return_value=None), mock.patch(
                "yuri.voice.microphone.open_microphone", return_value=microphone,
            ), mock.patch("yuri.doctor.make_speech_fixture"), mock.patch("yuri.doctor.WindowsSpeech") as speech:
                speech.return_value.recognize_file.side_effect = [settings.wake_phrase, "What time is it?"]
                report = {name: (passed, detail) for name, passed, detail in run_checks(settings, assistant)}

            cloud.stream_chat.assert_not_called()
            self.assertTrue(report["Online AI"][0])
            self.assertIn("Configured", report["Online AI"][1])
            microphone.close.assert_called_once()
