from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import unittest

from yuri.ai.ollama import OllamaError
from yuri.cli import main
from yuri.config import Settings
from yuri.memory.store import MemoryStore


class CliTaskAndReminderTests(unittest.TestCase):
    def test_desktop_option_opens_the_gui(self) -> None:
        with mock.patch("yuri.gui.main") as desktop_main:
            main(["--desktop"])

        desktop_main.assert_called_once_with()

    def test_local_task_and_reminder_commands(self) -> None:
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "yuri.sqlite3")
            assistant = mock.Mock()
            assistant.client.list_models.return_value = [settings.model]
            commands = [
                "/task add 2026-04-15 Prepare slides",
                "/tasks",
                "/task done 1",
                "/tasks all",
                "/reminder add 2026-04-15 17:30 Call Alex",
                "/reminders",
                "/reminder done 1",
                "/reminders all",
                "/quit",
            ]
            output = StringIO()

            with (
                mock.patch("yuri.cli.Settings.from_env", return_value=settings),
                mock.patch("yuri.cli.Assistant", return_value=assistant),
                mock.patch("builtins.input", side_effect=commands),
                redirect_stdout(output),
            ):
                main([])

            rendered = output.getvalue()
            self.assertIn("Added task [1]: Prepare slides", rendered)
            self.assertIn("Completed task [1].", rendered)
            self.assertIn("Added reminder [1]: Call Alex", rendered)
            self.assertIn("Completed reminder [1].", rendered)
            store = MemoryStore(settings.database_path)
            self.assertIsNotNone(store.list_tasks(include_completed=True)[0].completed_at)
            self.assertIsNotNone(
                store.list_reminders(include_completed=True)[0].completed_at
            )

    def test_voice_briefing_starts_even_when_ollama_is_offline(self) -> None:
        with TemporaryDirectory() as directory:
            settings = Settings(database_path=Path(directory) / "yuri.sqlite3")
            assistant = mock.Mock()
            assistant.client.list_models.side_effect = OllamaError(
                "Could not reach the local Ollama service."
            )
            voice_session = mock.Mock()
            output = StringIO()

            with (
                mock.patch("yuri.cli.Settings.from_env", return_value=settings),
                mock.patch("yuri.cli.Assistant", return_value=assistant),
                mock.patch("yuri.cli.load_services", return_value=None),
                mock.patch("yuri.cli.make_listener"),
                mock.patch(
                    "yuri.cli.VoiceSession", return_value=voice_session
                ) as voice_session_class,
                redirect_stdout(output),
            ):
                main(["--voice"])

            voice_session.run_wake_word.assert_called_once()
            self.assertIn("Local chat is unavailable", output.getvalue())
            briefing = voice_session_class.call_args.kwargs["startup_briefing"]
            self.assertIn("Email and Calendar are not connected", briefing.text)

    def test_google_status_reports_disconnected_account(self) -> None:
        output = StringIO()

        with (
            mock.patch("yuri.cli.load_services", return_value=None),
            redirect_stdout(output),
        ):
            main(["--google-status"])

        self.assertIn("Google Gmail and Calendar are not connected.", output.getvalue())

    def test_google_connect_requires_an_oauth_client_file_path(self) -> None:
        errors = StringIO()

        with (
            mock.patch(
                "yuri.cli.Settings.from_env",
                return_value=Settings(google_client_file=None),
            ),
            redirect_stderr(errors),
        ):
            main(["--connect-google"])

        self.assertIn("Set YURI_GOOGLE_CLIENT_FILE", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
