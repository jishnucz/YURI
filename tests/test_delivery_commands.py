from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from yuri.assistant import Assistant
from yuri.briefing import build_daily_briefing
from yuri.config import Settings
from yuri.integrations.google import GoogleDailyUpdates
from yuri.memory.store import MemoryStore
from yuri.monitor import Watcher


class DeliveryCommandTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.settings = Settings(database_path=Path(directory) / "test.sqlite3")
        self.store = MemoryStore(self.settings.database_path)
        self.conversation = self.store.create_conversation()
        self.model = Mock()
        self.assistant = Assistant(self.settings, self.store, client=self.model)
        self.services = Mock()
        self.services.upcoming_events.return_value = []
        self.services.recent_messages.side_effect = self.recent_messages
        self.shipping = [
            ("woven-1", "Your order #WW12345 from Woven Whale has shipped - from Woven Whale"),
            ("flip-1", "SHUAN Slip On For Men from your order has been shipped - from Flipkart.com"),
        ]
        self.today = []

    def recent_messages(self, query, limit=15):
        if query.startswith("after:"):
            return self.today[:limit]
        if "subject:" in query:
            return self.shipping[:limit]
        return []

    def say(self, text, assistant=None):
        with patch("yuri.skills.load_services", return_value=self.services):
            return "".join((assistant or self.assistant).stream_reply(self.conversation, text))

    def test_today_and_when_report_only_dates_supported_by_shipping_mail(self):
        self.assertIn("no confirmed arrival date", self.say("When my packages would come."))
        self.assertIn("No recent shipping email confirms", self.say("Is there any packages coming today?"))
        yesterday = ("old", "Your order is out for delivery - from Old Shop")
        self.shipping.insert(0, yesterday)
        self.assertIn("No recent shipping email confirms", self.say("Are there any packages coming today?"))
        latest = ("flip-2", "SHUAN Slip On For Men from your order is arriving today - from Flipkart")
        self.shipping.insert(0, latest)
        self.today = [latest]
        self.assertEqual(self.say("Will my packages come today?"),
                         "Expected today according to your shipping emails: Flipkart (SHUAN Slip On For Men).")
        self.model.stream_chat.assert_not_called()

    def test_receipt_clarifies_the_package_and_remembers_it_after_restart(self):
        self.say("Any packages?")
        self.assertIn("Which package", self.say("That package is already..."))
        self.assertEqual(self.store.dismissed_delivery_keys(), set())
        self.assertIn("Which package", self.say("I received that package."))
        self.assertIn("stop delivery reminders for Woven Whale", self.say("Woven Whale"))
        self.assertIn("Woven Whale are already off", self.say("I received that package again."))

        reopened = MemoryStore(self.settings.database_path)
        assistant = Assistant(self.settings, reopened, client=self.model)
        self.shipping.insert(0, ("woven-2", "Order #WW12345 is out for delivery - from Woven Whale"))
        self.shipping.insert(0, ("woven-new", "Order #WW99999 has shipped - from Woven Whale"))
        reply = self.say("Any packages?", assistant)
        self.assertIn("2 on the way", reply)
        self.assertIn("Woven Whale, shipped", reply)
        self.assertNotIn("out for delivery", reply)
        self.model.stream_chat.assert_not_called()

    def test_daily_briefing_and_watch_skip_acknowledged_deliveries(self):
        watcher = Watcher(lambda: self.services, store=self.store)
        watcher.check()
        self.say("Any packages")
        self.say("I received my Woven Whale package")
        noticed = ("woven-2", "Order #WW12345 is out for delivery - from Woven Whale")
        later = ("fresh", "Order #WW56789 has shipped - from Woven Whale")
        self.shipping[0:0] = [later, noticed]

        self.assertEqual(watcher.check(), [f"Package update: {later[1]}."])
        dashboard = watcher.dashboard()
        self.assertTrue(all(parcel["status"] == "Shipped" for parcel in dashboard["parcels"]))
        self.services.todays_updates.return_value = GoogleDailyUpdates((), (), (noticed[1], later[1]),
                                                                      (noticed[0], later[0]))
        briefing = build_daily_briefing(self.store, google_services=self.services)
        self.assertNotIn("WW12345", briefing.text)
        self.assertIn("WW56789", briefing.text)

    def test_unambiguous_follow_up_works_without_contacting_gmail(self):
        self.shipping = self.shipping[:1]
        self.say("Any packages")
        with patch("yuri.skills.load_services", side_effect=AssertionError("Should remain local")):
            response = "".join(self.assistant.stream_reply(self.conversation, "I received that package."))
        self.assertIn("stop delivery reminders for Woven Whale", response)
