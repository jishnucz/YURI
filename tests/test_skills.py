import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from yuri import skills
from yuri.assistant import Assistant
from yuri.config import Settings
from yuri.memory.store import MemoryStore
from yuri.skills import run_skill


class SkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = TemporaryDirectory()
        self.store = MemoryStore(Path(self._dir.name) / "yuri.sqlite3")

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_wake_prefix_and_politeness_are_stripped(self) -> None:
        self.assertTrue(run_skill("Hey Yuri, can you tell me what time is it?", self.store).startswith("It's "))

    @mock.patch("yuri.skills.webbrowser.open")
    def test_web_commands_open_expected_urls(self, open_url: mock.Mock) -> None:
        run_skill("open YouTube", self.store)
        run_skill("search for arc reactor design", self.store)
        run_skill("play back in black on youtube", self.store)
        self.assertEqual(
            [call.args[0] for call in open_url.call_args_list],
            [
                "https://www.youtube.com",
                "https://www.google.com/search?q=arc+reactor+design",
                "https://www.youtube.com/results?search_query=back+in+black",
            ],
        )

    def test_unknown_open_target_defers_to_llm(self) -> None:
        self.assertIsNone(run_skill("open the pod bay doors", self.store))
        self.assertIsNone(run_skill("What tasks do I have?", self.store))

    @unittest.skipUnless(sys.platform == "win32", "Hermes launch requires Windows")
    @mock.patch("yuri.skills.subprocess.Popen")
    def test_open_hermes_uses_the_installed_launcher_without_path(self, launch: mock.Mock) -> None:
        app_data = Path(self._dir.name)
        with mock.patch.dict("yuri.skills.os.environ", {"LOCALAPPDATA": str(app_data), "PATH": ""}):
            reply = run_skill("Hey Yuri, open Hermes", self.store)
        self.assertEqual(reply, "Opening Hermes Agent in a terminal window.")
        launch.assert_called_once_with(
            [str(app_data / "hermes" / "bin" / "hermes.exe")],
            cwd=Path(skills.__file__).resolve().parents[2],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )

    @unittest.skipUnless(sys.platform == "win32", "Hermes launch requires Windows")
    @mock.patch("yuri.skills.subprocess.Popen", side_effect=FileNotFoundError)
    def test_open_hermes_reports_a_missing_installation(self, launch: mock.Mock) -> None:
        with mock.patch.dict("yuri.skills.os.environ", {"LOCALAPPDATA": self._dir.name}):
            reply = run_skill("open Hermes Agent", self.store)
        self.assertIn("couldn't find Hermes Agent", reply)
        launch.assert_called_once()

    def test_tasks_and_reminders_are_saved(self) -> None:
        run_skill("add task calibrate the suit", self.store)
        reply = run_skill("remind me to call Pepper in 15 minutes", self.store)
        self.assertEqual([t.title for t in self.store.list_tasks()], ["calibrate the suit"])
        self.assertEqual([r.title for r in self.store.list_reminders()], ["call Pepper"])
        self.assertIn("call Pepper", reply)

    def test_assistant_answers_commands_without_the_llm(self) -> None:
        client = mock.Mock()
        assistant = Assistant(Settings(database_path=Path(self._dir.name) / "x"), self.store, client)
        conversation_id = self.store.create_conversation()
        reply = "".join(assistant.stream_reply(conversation_id, "status report"))
        client.stream_chat.assert_not_called()
        self.assertTrue(reply)
        self.assertEqual(len(self.store.recent_messages(conversation_id, 10)), 2)

    def test_memory_and_timer_commands(self) -> None:
        run_skill("remember that my suit is red and gold", self.store)
        self.assertIn("my suit is red and gold", run_skill("what do you remember", self.store))
        self.assertIn("Timer finished", run_skill("set a timer for 5 minutes", self.store))

    @mock.patch("yuri.skills._get")
    def test_news_reads_rss_titles(self, get: mock.Mock) -> None:
        get.return_value = (
            b"<rss><channel><item><title>Stark Expo opens</title></item>"
            b"<item><title>Arc reactor patented</title></item></channel></rss>"
        )
        self.assertEqual(
            run_skill("news", self.store),
            "Top headlines. Stark Expo opens ... Arc reactor patented.",
        )

    @mock.patch("yuri.skills._get", side_effect=OSError("no network"))
    def test_online_commands_report_offline_instead_of_crashing(self, _get: mock.Mock) -> None:
        self.assertIn("offline", run_skill("wikipedia Iron Man", self.store))
        self.assertIn("offline", run_skill("headlines", self.store))


class FakeClient:
    def __init__(self, model: str, chunks: list[str] | None = None, fail: bool = False) -> None:
        self.model, self.chunks, self.fail, self.calls = model, chunks or [], fail, 0

    def stream_chat(self, messages):
        self.calls += 1
        if self.fail:
            from yuri.ai.ollama import OllamaError

            raise OllamaError("cloud unreachable")
        yield from self.chunks


class ModelRoutingTests(unittest.TestCase):
    def _assistant(self, directory: str, cloud: FakeClient, local: FakeClient) -> Assistant:
        store = MemoryStore(Path(directory) / "y.sqlite3")
        return Assistant(Settings(database_path=Path(directory) / "y"), store, local, cloud)

    @mock.patch("yuri.assistant.network.is_online", return_value=True)
    def test_online_uses_cloud_model(self, _online: mock.Mock) -> None:
        with TemporaryDirectory() as directory:
            cloud, local = FakeClient("big:cloud", ["Cloud."]), FakeClient("small", ["Local."])
            assistant = self._assistant(directory, cloud, local)
            conversation = assistant.store.create_conversation()
            self.assertEqual("".join(assistant.stream_reply(conversation, "Explain gravity")), "Cloud.")
            self.assertEqual((assistant.last_model, local.calls), ("big:cloud", 0))

    @mock.patch("yuri.assistant.network.is_online", return_value=True)
    def test_cloud_failure_falls_back_to_local_and_backs_off(self, _online: mock.Mock) -> None:
        with TemporaryDirectory() as directory:
            cloud, local = FakeClient("big:cloud", fail=True), FakeClient("small", ["Local."])
            assistant = self._assistant(directory, cloud, local)
            conversation = assistant.store.create_conversation()
            self.assertEqual("".join(assistant.stream_reply(conversation, "Explain gravity")), "Local.")
            "".join(assistant.stream_reply(conversation, "And magnetism?"))
            self.assertEqual(assistant.last_model, "small")
            self.assertEqual(cloud.calls, 1)  # not retried during the back-off
            self.assertIn("cloud unreachable", assistant.cloud_error)

    @mock.patch("yuri.assistant.network.is_online", return_value=False)
    def test_offline_uses_local_model(self, _online: mock.Mock) -> None:
        with TemporaryDirectory() as directory:
            cloud, local = FakeClient("big:cloud", ["Cloud."]), FakeClient("small", ["Local."])
            assistant = self._assistant(directory, cloud, local)
            conversation = assistant.store.create_conversation()
            self.assertEqual("".join(assistant.stream_reply(conversation, "hello there")), "Local.")
            self.assertEqual(cloud.calls, 0)


if __name__ == "__main__":
    unittest.main()
