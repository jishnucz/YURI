from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from yuri.memory.store import MemoryStore
from yuri.skills import run_skill


class WorkCommandTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.store = MemoryStore(Path(folder) / "work.sqlite3")
        self.now = datetime(2026, 12, 7, 15, 30).astimezone()
        self.enterContext(patch("yuri.work_commands._today", return_value=self.now))

    def test_task_due_date_list_complete_and_bad_date(self):
        self.assertIn("due 2026-12-08", run_skill("Add task pay the invoice due tomorrow", self.store))
        self.assertIn("Task 1. pay the invoice", run_skill("Show my tasks tomorrow", self.store))
        self.assertNotIn("invoice", run_skill("List tasks today", self.store))
        self.assertIn("valid due date", run_skill("Add task mail the check due 2026-02-30", self.store))
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertEqual(run_skill("Complete task one", self.store), "Completed task 1.")
        self.assertEqual(run_skill("Complete task 1", self.store), "No open task 1.")
        self.assertEqual(len(self.store.list_tasks(include_completed=True)), 1)

    def test_absolute_reminder_uses_the_local_future_and_shows_its_id(self):
        self.assertIn("already passed", run_skill("Remind me to check today at 9 AM", self.store))
        self.assertIn("valid date and time", run_skill("Remind me to check tomorrow at 25:70", self.store))
        self.assertEqual(self.store.list_reminders(), [])
        self.assertIn("09:00", run_skill("Remind me to stretch tomorrow at nine a.m.", self.store))
        self.assertIn("Reminder 1", run_skill("Show my reminders tomorrow", self.store))
        reminder, = self.store.list_reminders()
        when = datetime.fromisoformat(reminder.remind_at).astimezone()
        self.assertEqual(when.strftime("%Y-%m-%d %H:%M"), "2026-12-08 09:00")
        self.assertIn("Completed reminder 1", run_skill("Finish reminder 1", self.store))

    def test_timer_in_seconds_and_relative_reminder_in_words(self):
        self.assertIn("Timer finished", run_skill("Set a timer for five seconds", self.store))
        self.assertIn("call Alex", run_skill("Remind me in an hour to call Alex", self.store))
        self.assertIn("already passed", run_skill("Start a timer for 0 seconds", self.store))
        timings = {item.title: datetime.fromisoformat(item.remind_at) - self.now
                   for item in self.store.list_reminders()}
        self.assertEqual(timings, {"Timer finished": timedelta(seconds=5), "call Alex": timedelta(hours=1)})

    def test_recurring_and_snooze_commands_run_locally(self):
        self.assertIn("Every weekday at 09:00",
                      run_skill("Remind me to check the log every weekday at nine a.m.", self.store))
        self.assertIn("Reminder 1", run_skill("Show my reminders tomorrow", self.store))
        self.assertIn("Snoozed reminder 1", run_skill("Snooze reminder one for 10 minutes", self.store))
        reminder, = self.store.list_reminders()
        self.assertEqual(datetime.fromisoformat(reminder.remind_at), self.now + timedelta(minutes=10))
        self.assertEqual(reminder.repeat.pattern, "weekday")
        self.assertIn("No open reminder 2", run_skill("Snooze reminder 2 for 10 minutes", self.store))
        self.assertIn("valid local time", run_skill("Remind me to check it every Monday at 25:00", self.store))
        self.assertEqual(len(self.store.list_reminders()), 1)

    def test_tomorrows_list_projects_the_next_calendar_occurrence(self):
        run_skill("Remind me to study every day at 6 PM", self.store)
        self.assertIn("Mon 07 Dec 18:00", run_skill("Show my reminders today", self.store))
        self.assertIn("Tue 08 Dec 18:00", run_skill("Show my reminders tomorrow", self.store))
