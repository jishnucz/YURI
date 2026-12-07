from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, time, timezone
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yuri.cli import main
from yuri.memory.archive import copy_database, export_conversation
from yuri.memory.store import MemoryStore
from yuri.reminder_schedule import ReminderSchedule


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.store = MemoryStore(self.folder / "active.sqlite3")
        self.conversation = self.store.create_conversation()
        self.store.add_message(self.conversation, "user", "Save a note for São Paulo.\nInclude both lines.")
        self.store.add_message(self.conversation, "assistant", "Done.")

    def test_running_database_round_trips_work_data_and_committed_wal_records(self):
        self.store.create_task("Pack the charger", "2026-12-10")
        self.store.dismiss_delivery(["test-notice"])
        schedule = ReminderSchedule("weekday", time(9, 30))
        self.store.create_reminder("Check the agenda", datetime(2026, 12, 9, 9, 30, tzinfo=timezone.utc),
                                   repeat=schedule)
        backup = self.folder / "backup.sqlite3"
        restored = self.folder / "restored.sqlite3"
        with closing(sqlite3.connect(self.store.database_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            connection.execute("BEGIN")
            connection.execute("SELECT count(*) FROM memories").fetchone()
            self.store.remember("Take afternoon calls.")
            self.assertTrue(self.store.database_path.with_suffix(".sqlite3-wal").is_file())
            copy_database(self.store.database_path, backup)
            self.store.remember("Added after the snapshot.")
        copy_database(backup, restored)

        recovered = MemoryStore(restored)
        self.assertEqual([item.content for item in recovered.list_memories()], ["Take afternoon calls."])
        self.assertEqual(recovered.list_tasks()[0].title, "Pack the charger")
        self.assertEqual(recovered.list_reminders()[0].repeat, schedule)
        self.assertEqual(recovered.dismissed_delivery_keys(), {"test-notice"})
        self.assertEqual(recovered.conversation_messages(self.conversation),
                         self.store.conversation_messages(self.conversation))
        self.assertEqual(len(self.store.list_memories()), 2)

    def test_restore_rejects_invalid_sources_sidecars_and_existing_destinations(self):
        unrelated = self.folder / "unrelated.sqlite3"
        with closing(sqlite3.connect(unrelated)) as connection:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
        broken = self.folder / "invalid.sqlite3"
        broken.write_bytes(b"This is not SQLite data.")
        output = self.folder / "output.sqlite3"
        for invalid in (unrelated, broken):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                copy_database(invalid, output)
            self.assertFalse(output.exists())
        sidecar = self.folder / "output.sqlite3-wal"
        sidecar.write_bytes(b"existing journal")
        with self.assertRaises(FileExistsError):
            copy_database(self.store.database_path, output)
        self.assertEqual(sidecar.read_bytes(), b"existing journal")
        before = self.store.database_path.read_bytes()
        with self.assertRaises(FileExistsError):
            copy_database(self.store.database_path, self.store.database_path)
        self.assertEqual(self.store.database_path.read_bytes(), before)
        self.assertFalse(list(self.folder.glob(".yuri-data-*")))

    def test_old_data_can_be_restored_without_missing_work_tables(self):
        with closing(sqlite3.connect(self.store.database_path)) as connection:
            connection.execute("DROP TABLE reminder_schedules")
            connection.execute("DROP TABLE dismissed_deliveries")
        restored = self.folder / "old-restored.sqlite3"
        copy_database(self.store.database_path, restored)
        recovered = MemoryStore(restored)
        self.assertEqual(recovered.dismissed_delivery_keys(), set())
        self.assertEqual(recovered.conversation_messages(self.conversation)[-1].content, "Done.")

    def test_export_is_selected_chat_only_and_never_overwrites(self):
        other = self.store.create_conversation()
        self.store.add_message(other, "user", "Private other chat")
        self.store.remember("Private memory")
        destination = self.folder / "chat.txt"
        export_conversation(self.store, self.conversation, destination)
        rendered = destination.read_text(encoding="utf-8")
        self.assertIn("São Paulo.\nInclude both lines.\n", rendered)
        self.assertIn("\nYURI\nDone.", rendered)
        self.assertNotIn("Private", rendered)
        with self.assertRaises(FileExistsError):
            export_conversation(self.store, other, destination)
        self.assertEqual(destination.read_text(encoding="utf-8"), rendered)

    def test_concurrent_destination_stays_untouched_and_temporary_file_is_removed(self):
        destination = self.folder / "chat.txt"
        with patch("yuri.memory.archive.os.fsync", side_effect=lambda _: destination.write_bytes(b"other file")):
            with self.assertRaises(FileExistsError):
                export_conversation(self.store, self.conversation, destination)
        self.assertEqual(destination.read_bytes(), b"other file")
        self.assertFalse(list(self.folder.glob(".yuri-data-*")))

    def test_cli_backup_restore_and_export_use_the_same_data_paths(self):
        backup, restored, transcript = (self.folder / name for name in ("backup.db", "restored.db", "latest.txt"))
        with patch.dict("os.environ", {"YURI_DB_PATH": str(self.store.database_path)}), redirect_stdout(StringIO()):
            main(["--backup-db", str(backup)])
            main(["--restore-db", str(backup), str(restored)])
            main(["--export-chat", str(transcript)])
        self.assertIn("São Paulo", transcript.read_text(encoding="utf-8"))
        self.assertEqual(MemoryStore(restored).latest_conversation_id(), self.conversation)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as failure:
            main(["--restore-db", str(backup), str(restored)])
        self.assertEqual(failure.exception.code, 1)
