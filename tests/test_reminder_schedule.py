from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from yuri.memory.store import MemoryStore
from yuri.reminder_schedule import ReminderSchedule, local_wall_time


def local(year, month, day, hour=9, minute=0):
    return datetime(year, month, day, hour, minute).astimezone()


class ReminderScheduleTests(unittest.TestCase):
    def test_weekday_and_weekly_schedules_keep_local_clock_time(self):
        weekday = ReminderSchedule("weekday", time(9))
        self.assertEqual(weekday.next_after(local(2026, 12, 4, 9)), local(2026, 12, 7, 9))
        self.assertEqual(weekday.next_after(local(2026, 12, 4, 8)), local(2026, 12, 4, 9))
        weekly = ReminderSchedule("thursday", time(18, 30))
        self.assertEqual(weekly.next_after(local(2026, 12, 10, 20)), local(2026, 12, 17, 18, 30))

    def test_a_skipped_wall_clock_time_advances_to_the_following_date(self):
        skipped = date(2026, 3, 8)

        def wall_time(day, clock):
            return None if day == skipped else local_wall_time(day, clock)

        schedule = ReminderSchedule("day", time(2, 30))
        with patch("yuri.reminder_schedule.local_wall_time", side_effect=wall_time):
            self.assertEqual(schedule.next_after(local(2026, 3, 7, 4)), local(2026, 3, 9, 2, 30))


class ReminderDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "yuri.db"
        self.store = MemoryStore(self.path)

    def test_repeat_rearms_once_after_downtime_and_snooze_preserves_schedule(self):
        pattern = ReminderSchedule("weekday", time(9))
        reminder_id = self.store.create_reminder("Stand up", local(2026, 12, 4), repeat=pattern)
        now = local(2026, 12, 7, 9, 5)
        self.assertEqual([item.id for item in self.store.claim_due_reminders(now)], [reminder_id])
        self.assertEqual(self.store.claim_due_reminders(now), [])
        self.assertEqual(
            datetime.fromisoformat(self.store.list_reminders()[0].remind_at), local(2026, 12, 8),
        )
        snoozed = now + timedelta(minutes=10)
        self.assertTrue(self.store.snooze_reminder(reminder_id, snoozed))
        restarted = MemoryStore(self.path)
        self.assertEqual(restarted.claim_due_reminders(now), [])
        self.assertEqual([item.id for item in restarted.claim_due_reminders(snoozed)], [reminder_id])
        current, = restarted.list_reminders()
        self.assertEqual(datetime.fromisoformat(current.remind_at), local(2026, 12, 8))
        self.assertEqual(current.repeat, pattern)
        self.assertTrue(restarted.complete_reminder(reminder_id))
        self.assertFalse(restarted.snooze_reminder(reminder_id, snoozed))
        self.assertEqual(restarted.claim_due_reminders(local(2026, 12, 8)), [])

    def test_two_pollers_cannot_both_claim_the_same_due_reminders(self):
        now = local(2026, 12, 7, 9)
        one_shot = self.store.create_reminder("One shot", now)
        repeated = self.store.create_reminder("Repeat", now, repeat=ReminderSchedule("day", time(9)))
        shared = MemoryStore(self.path)
        barrier = Barrier(2)
        read_rows = MemoryStore._due_rows

        def read_together(connection, check_time, limit):
            result = read_rows(connection, check_time, limit)
            barrier.wait(timeout=4)
            return result

        with patch.object(MemoryStore, "_due_rows", staticmethod(read_together)), ThreadPoolExecutor(2) as pool:
            claimed = list(pool.map(lambda store: store.claim_due_reminders(now, 5), [self.store, shared]))
        self.assertEqual(sorted(len(items) for items in claimed), [0, 2])
        self.assertEqual({item.id for items in claimed for item in items}, {one_shot, repeated})
        self.assertEqual(self.store.claim_due_reminders(now), [])

    def test_an_existing_database_keeps_one_shot_data_and_ids(self):
        legacy = self.path.with_name("legacy.db")
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.execute("""
                CREATE TABLE reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, remind_at TEXT NOT NULL,
                    created_at TEXT NOT NULL, notified_at TEXT, completed_at TEXT
                )
            """)
            connection.execute(
                "INSERT INTO reminders (id, title, remind_at, created_at) VALUES (42, 'Legacy', ?, ?)",
                ("2026-12-01T09:00:00+00:00", "2026-11-30T09:00:00+00:00"),
            )
        store = MemoryStore(legacy)
        reminder, = store.list_reminders()
        self.assertEqual((reminder.id, reminder.title, reminder.repeat), (42, "Legacy", None))
        now = local(2026, 12, 7)
        self.assertEqual([item.id for item in store.claim_due_reminders(now)], [42])
        self.assertTrue(store.snooze_reminder(42, now + timedelta(minutes=10)))
        self.assertEqual(store.claim_due_reminders(now), [])
        self.assertEqual([item.id for item in store.claim_due_reminders(now + timedelta(minutes=10))], [42])
