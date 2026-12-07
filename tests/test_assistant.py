import io
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timezone
import unittest
from unittest import mock
from urllib.error import HTTPError

from yuri.ai.api import ApiClient
from yuri.ai.ollama import OllamaClient, OllamaError
from yuri.ai.reply import ReplyControl
from yuri.assistant import Assistant
from yuri.config import Settings
from yuri.memory.store import MemoryStore


class FakeOllamaClient:
    def __init__(self, chunks: list[str]) -> None:
        self.chunks = chunks
        self.last_messages: list[dict[str, str]] | None = None

    def stream_chat(self, messages: list[dict[str, str]]):
        self.last_messages = messages
        yield from self.chunks


class AssistantTests(unittest.TestCase):
    def test_local_only_skips_cloud_discovery_and_excludes_optional_memories(self):
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "yuri.sqlite3")
            store = MemoryStore(settings.database_path)
            store.remember("A private memory")
            conversation = store.create_conversation()
            store.add_message(conversation, "user", "Previous message")
            local = FakeOllamaClient(["Local reply"])
            assistant = Assistant(settings, store, local)
            control = ReplyControl()
            with mock.patch.object(assistant, "cloud_client") as cloud:
                result = list(assistant.stream_reply(conversation, "A question", control=control,
                                                     include_memories=False, local_only=True))
            cloud.assert_not_called()
            self.assertEqual(result, ["Local reply"])
            self.assertIn("Local Ollama", control.source)
            self.assertNotIn("A private memory", local.last_messages[0]["content"])
            self.assertEqual(local.last_messages[1]["content"], "Previous message")

    @mock.patch("yuri.ai.ollama.build_opener")
    def test_loopback_cloud_alias_is_refused_before_transmitting_the_prompt(self, builder):
        client = OllamaClient("http://127.0.0.1:11434", "alias")
        opener = builder.return_value
        response = opener.open.return_value.__enter__
        response.return_value = io.BytesIO(b'{"remote_model":"online-model"}')
        with self.assertRaisesRegex(OllamaError, "model running on this computer"):
            list(client.stream_local_chat([{"role": "user", "content": "Private prompt"}]))
        request = opener.open.call_args.args[0]
        self.assertEqual(opener.open.call_count, 1)
        self.assertTrue(request.full_url.endswith("/api/show"))
        self.assertNotIn(b"Private prompt", request.data)

    def test_reply_identifies_the_cloud_backup_that_answered(self):
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "test.sqlite3")
            store = MemoryStore(settings.database_path)
            cloud = ApiClient("https://api.openai.com/v1", "test", "primary", backup_model="backup")
            assistant = Assistant(settings, store, FakeOllamaClient([]), cloud_client=cloud)
            status = mock.Mock()
            control = ReplyControl(status=status)
            with mock.patch("yuri.assistant.network.is_online", return_value=True), mock.patch.object(
                cloud, "_open", side_effect=[HTTPError("u", 503, "", {}, io.BytesIO()),
                                            io.BytesIO(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n')],
            ):
                self.assertEqual(list(assistant.stream_reply(store.create_conversation(), "Hi", control=control)), ["Hi"])
            self.assertIn("Trying provider backup", status.call_args.args[0])
            self.assertEqual(control.source, "OpenAI · online · backup")

    @mock.patch("yuri.assistant.HermesClient")
    def test_hermes_handles_chat_and_yuri_keeps_builtin_commands(self, hermes: mock.Mock) -> None:
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "yuri.sqlite3")
            settings.set_hermes_enabled(True)
            store = MemoryStore(settings.database_path)
            conversation = store.create_conversation()
            local_client = mock.Mock()
            hermes.return_value.model = "hermes-agent"
            hermes.return_value.stream_chat.return_value = iter(["Project name", " is YURI."])
            assistant = Assistant(settings, store, local_client)

            self.assertEqual("".join(assistant.stream_reply(conversation, "Read pyproject.toml")),
                             "Project name is YURI.")
            self.assertEqual(assistant.last_model, "hermes-agent")
            messages = hermes.return_value.stream_chat.call_args.args[0]
            self.assertIn("Use your file tools", messages[0]["content"])
            self.assertEqual(messages[-1], {"role": "user", "content": "Read pyproject.toml"})
            self.assertEqual(store.recent_messages(conversation, 2)[-1].content, "Project name is YURI.")

            self.assertIn("Added to your tasks", "".join(assistant.stream_reply(conversation, "add task Review code")))
            hermes.return_value.stream_chat.assert_called_once()
            local_client.stream_chat.assert_not_called()
            settings.set_hermes_enabled(False)
            self.assertFalse(Assistant(settings, store, local_client).use_hermes)

    @mock.patch("yuri.assistant.HermesClient")
    def test_unavailable_hermes_falls_back_to_local_without_saved_memories(self, hermes):
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "yuri.sqlite3")
            store = MemoryStore(settings.database_path)
            store.remember("A private memory")
            conversation = store.create_conversation()
            settings.set_hermes_enabled(True)
            client = FakeOllamaClient(["Local answer"])
            hermes.return_value.stream_chat.side_effect = OllamaError("Install Hermes Agent for Windows")
            activity = mock.Mock()
            assistant = Assistant(settings, store, client)
            result = list(assistant.stream_reply(
                conversation, "A question", include_memories=False, control=ReplyControl(activity=activity)))
            self.assertEqual(result, ["Local answer"])
            self.assertIn("Trying local Ollama", activity.call_args.args[0])
            self.assertNotIn("project files", client.last_messages[0]["content"])
            self.assertNotIn("A private memory", client.last_messages[0]["content"])

    @mock.patch("yuri.assistant.HermesClient")
    def test_hermes_failure_after_project_activity_never_replays_the_turn(self, hermes):
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "test.sqlite3")
            settings.set_hermes_enabled(True)
            store = MemoryStore(settings.database_path)
            local = mock.Mock()
            assistant = Assistant(settings, store, local)

            def fail(_messages, control):
                control.project_used.set()
                raise OllamaError("Project tool did not finish")

            hermes.return_value.stream_chat.side_effect = fail
            with self.assertRaisesRegex(OllamaError, "Project tool"):
                list(assistant.stream_reply(store.create_conversation(), "Read a project file"))
            local.stream_chat.assert_not_called()

    def test_streams_and_persists_conversation_with_context(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            conversation_id = store.create_conversation()
            store.add_message(conversation_id, "user", "Earlier question")
            store.add_message(conversation_id, "assistant", "Earlier answer")
            store.remember("Prefers concise answers")
            client = FakeOllamaClient(["Hello", " there."])
            settings = Settings(
                database_path=Path(directory) / "yuri.sqlite3",
                context_messages=2,
            )
            assistant = Assistant(settings, store, client)

            self.assertEqual(
                list(assistant.stream_reply(conversation_id, "Say hello")),
                ["Hello", " there."],
            )
            self.assertEqual(
                [(item.role, item.content) for item in store.recent_messages(conversation_id, 4)],
                [
                    ("user", "Earlier question"),
                    ("assistant", "Earlier answer"),
                    ("user", "Say hello"),
                    ("assistant", "Hello there."),
                ],
            )
            self.assertIsNotNone(client.last_messages)
            assert client.last_messages is not None
            self.assertEqual(
                [item["content"] for item in client.last_messages[1:]],
                ["Earlier question", "Earlier answer", "Say hello"],
            )
            assert client.last_messages is not None
            self.assertIn("Prefers concise answers", client.last_messages[0]["content"])

    def test_rejects_empty_prompt_without_saving_message(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            conversation_id = store.create_conversation()
            assistant = Assistant(
                Settings(database_path=Path(directory) / "yuri.sqlite3"),
                store,
                FakeOllamaClient([]),
            )

            with self.assertRaises(ValueError):
                list(assistant.stream_reply(conversation_id, "   "))
            self.assertEqual(store.recent_messages(conversation_id, 10), [])

    def test_task_questions_receive_only_saved_local_work_context(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            store.create_task("Prepare slides", "2026-04-15")
            store.create_reminder(
                "Call Alex", datetime(2026, 4, 15, 12, tzinfo=timezone.utc)
            )
            client = FakeOllamaClient(["You have two items."])
            assistant = Assistant(
                Settings(database_path=Path(directory) / "yuri.sqlite3"),
                store,
                client,
            )
            conversation_id = store.create_conversation()

            list(assistant.stream_reply(conversation_id, "What tasks do I have?"))

            assert client.last_messages is not None
            system_prompt = client.last_messages[0]["content"]
            self.assertIn("Prepare slides", system_prompt)
            self.assertIn("Call Alex", system_prompt)
            self.assertIn("do not invent items", system_prompt)


if __name__ == "__main__":
    unittest.main()
