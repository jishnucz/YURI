from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import unittest

from yuri.briefing import build_daily_briefing
from yuri.integrations.google import GoogleDailyUpdates
from yuri.memory.store import MemoryStore


class DailyBriefingTests(unittest.TestCase):
    def test_briefing_uses_only_saved_tasks_and_reminders(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            now = datetime.now().astimezone().replace(
                hour=9, minute=0, second=0, microsecond=0
            )
            today = now.date()
            store.create_task("Finish report", (today - timedelta(days=1)).isoformat())
            store.create_task("Team meeting", today.isoformat())
            store.create_task("Sort desk")
            overdue_reminder = store.create_reminder(
                "Call Alex", now - timedelta(days=1)
            )
            due_reminder = store.create_reminder(
                "Take a break", now - timedelta(minutes=1)
            )
            store.create_reminder("Pick up groceries", now + timedelta(hours=2))
            store.create_reminder("Pay rent", now + timedelta(days=1))

            briefing = build_daily_briefing(store, now)

            self.assertIn("Good morning. Today is", briefing.text)
            self.assertIn("Overdue: Finish report.", briefing.text)
            self.assertIn("Due today: Team meeting.", briefing.text)
            self.assertIn("Today at", briefing.text)
            self.assertIn("Pick up groceries.", briefing.text)
            self.assertNotIn("Pay rent.", briefing.text)
            self.assertIn("Email and Calendar are not connected yet.", briefing.text)
            self.assertEqual(
                tuple(reminder.id for reminder in briefing.due_reminders),
                (overdue_reminder, due_reminder),
            )

    def test_empty_briefing_does_not_claim_email_or_calendar_status(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")

            briefing = build_daily_briefing(store)

            self.assertIn("no open local tasks", briefing.text)
            self.assertIn("no local reminders today", briefing.text)
            self.assertIn("Email and Calendar are not connected yet.", briefing.text)
            self.assertNotIn("no emails", briefing.text.casefold())

    def test_briefing_includes_connected_calendar_unread_mail_and_orders(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "yuri.sqlite3")
            google_services = mock.Mock()
            google_services.todays_updates.return_value = GoogleDailyUpdates(
                calendar_events=("09:00 AM: Standup",),
                unread_emails=("Interview schedule - from recruiter@example.test",),
                order_emails=("Your package is out for delivery - from shop",),
            )

            briefing = build_daily_briefing(store, google_services=google_services)

            self.assertIn("Google Mail and Calendar are connected.", briefing.text)
            self.assertIn("09:00 AM: Standup", briefing.text)
            self.assertIn("Interview schedule", briefing.text)
            self.assertIn("out for delivery", briefing.text)


if __name__ == "__main__":
    unittest.main()
