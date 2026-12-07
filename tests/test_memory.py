from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timedelta, timezone
import unittest

from yuri.memory.store import MemoryStore


class MemoryStoreTests(unittest.TestCase):
    def test_explicit_memories_can_be_listed_searched_and_deleted(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            memory_id = store.remember("Prefers concise meeting summaries")
            store.remember("Works on the Yuri desktop assistant")

            self.assertEqual(len(store.list_memories()), 2)
            self.assertEqual(
                [item.id for item in store.search_memories("meeting")],
                [memory_id],
            )
            self.assertTrue(store.update_memory(memory_id, "Prefers concise meeting notes"))
            self.assertEqual(
                store.search_memories("meeting")[0].content,
                "Prefers concise meeting notes",
            )
            self.assertTrue(store.delete_memory(memory_id))
            self.assertFalse(store.delete_memory(memory_id))
            self.assertEqual(len(store.list_memories()), 1)

    def test_memory_search_treats_wildcards_as_literal_text(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            store.remember("100% of meetings are online")

            self.assertEqual(len(store.search_memories("%")), 1)
            self.assertEqual(store.search_memories("_"), [])

    def test_latest_conversation_and_context_order(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            first = store.create_conversation("First")
            self.assertEqual(store.latest_conversation_id(), first)
            store.add_message(first, "user", "one")
            store.add_message(first, "assistant", "two")
            store.add_message(first, "user", "three")
            second = store.create_conversation("Second")

            self.assertEqual(store.latest_conversation_id(), second)
            self.assertEqual(
                [item.content for item in store.recent_messages(first, 2)],
                ["two", "three"],
            )

    def test_conversation_search_uses_message_matches_and_keeps_old_threads(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            old = store.create_conversation()
            store.add_message(old, "user", "Plan for the weekend")
            store.add_message(old, "assistant", "A chance of 20% rain")
            latest = store.create_conversation("Current thread")
            rows = store.search_conversations("20%")
            self.assertEqual([item.id for item in rows], [old])
            self.assertEqual(rows[0].title, "Plan for the weekend")
            self.assertIn("20% rain", rows[0].preview)
            self.assertEqual(store.search_conversations("_"), [])
            self.assertEqual([item.id for item in store.search_conversations()], [latest, old])
            self.assertEqual(len(store.conversation_messages(old)), 2)

    def test_tasks_can_be_listed_and_completed_without_losing_history(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            task_id = store.create_task("Prepare slides", "2026-04-15")
            store.create_task("Unscheduled task")

            self.assertEqual(
                [(task.title, task.due_on) for task in store.list_tasks()],
                [("Prepare slides", "2026-04-15"), ("Unscheduled task", None)],
            )
            self.assertTrue(store.complete_task(task_id))
            self.assertFalse(store.complete_task(task_id))
            self.assertEqual(
                [task.title for task in store.list_tasks()],
                ["Unscheduled task"],
            )
            self.assertEqual(
                [task.title for task in store.list_tasks(include_completed=True)],
                ["Prepare slides", "Unscheduled task"],
            )

    def test_reminders_are_timezone_normalized_and_notified_only_once(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            now = datetime(2026, 4, 15, 12, tzinfo=timezone.utc)
            due_id = store.create_reminder("Call Alex", now - timedelta(minutes=1))
            store.create_reminder("Tomorrow", now + timedelta(days=1))

            self.assertEqual(
                [reminder.id for reminder in store.due_reminders(now)],
                [due_id],
            )
            self.assertEqual(store.mark_reminders_notified([due_id]), 1)
            self.assertEqual(store.mark_reminders_notified([due_id]), 0)
            self.assertEqual(store.due_reminders(now), [])

    def test_reminder_requires_timezone_aware_time(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")

            with self.assertRaisesRegex(ValueError, "timezone"):
                store.create_reminder("Call Alex", datetime(2026, 4, 15, 12))

    def test_task_due_date_requires_calendar_valid_iso_date(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")

            with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                store.create_task("Prepare slides", "2026-02-31")
            with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                store.create_task("Prepare slides", "20260228")


if __name__ == "__main__":
    unittest.main()
