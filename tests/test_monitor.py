import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from yuri.integrations.google import CalendarEvent
from yuri.monitor import Watcher
from yuri.skills import run_skill

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


class FakeServices:
    def __init__(self) -> None:
        self.events = [
            CalendarEvent("standup", "Standup", NOW + timedelta(minutes=10), False, "https://meet.google.com/abc"),
            CalendarEvent("lunch", "Lunch", NOW + timedelta(hours=3), False, None),
            CalendarEvent("holiday", "Holiday", NOW, True, None),
        ]
        self.messages = {"package": [("m1", "Your order has shipped - from shop")], "important": []}

    def upcoming_events(self, now, days=7, limit=10):
        return [e for e in self.events if e.all_day or e.start >= now - timedelta(minutes=1)]

    def recent_messages(self, query, limit=5):
        return self.messages["important" if "is:important" in query else "package"]


class WatcherTests(unittest.TestCase):
    def test_meeting_warned_once_and_old_mail_not_repeated(self) -> None:
        services = FakeServices()
        watcher = Watcher(lambda: services)

        first = watcher.check(NOW)
        self.assertEqual(len(first), 1)
        self.assertIn("Standup starts in 10 minutes", first[0])
        self.assertIn("join meeting", first[0])

        services.messages["package"].append(("m2", "Out for delivery - from courier"))
        services.messages["important"].append(("m3", "Contract signed - from Pepper"))
        second = watcher.check(NOW + timedelta(minutes=3))
        self.assertEqual(
            second,
            [
                "Package update: Out for delivery - from courier.",
                "New important email: Contract signed - from Pepper.",
            ],
        )
        self.assertEqual(watcher.check(NOW + timedelta(minutes=6)), [])

    def test_not_connected_is_silent(self) -> None:
        self.assertEqual(Watcher(lambda: None).check(NOW), [])
        self.assertIsNone(Watcher(lambda: None).dashboard(NOW))

    def test_dashboard_gives_events_parcels_and_unread(self) -> None:
        data = Watcher(FakeServices).dashboard(NOW)
        self.assertEqual(data["events"][0].title, "Standup")
        self.assertEqual(data["parcels"], [{"shop": "Shop", "status": "Shipped", "item": ""}])

    def test_parcels_grouped_per_shop_with_latest_status(self) -> None:
        from yuri.monitor import track_parcels

        parcels = track_parcels([  # newest first, as Gmail returns them
            "Your order from Woven Whale is on its way! - from wovenwhale <orders@wovenwhale.com>",
            "JISHNU, your Wovenwhale order has been picked. - from Shiprocket <info@net.shiprocket.in>",
            'SHUAN Slip On For Men from your order has been shipped - from "Flipkart.com" <no-reply@rmt.flipkart.com>',
            "Your package is out for delivery - from Amazon.in <shipment-tracking@amazon.in>",
            "Your parcel will be delivered by Friday - from Myntra <updates@myntra.com>",
        ])
        self.assertEqual(parcels, [
            {"shop": "Woven Whale", "status": "Shipped", "item": ""},
            {"shop": "Flipkart", "status": "Shipped", "item": "SHUAN Slip On For Men"},
            {"shop": "Amazon", "status": "Out for delivery", "item": ""},
            {"shop": "Myntra", "status": "Shipped", "item": ""},
        ])


class CalendarParsingTests(unittest.TestCase):
    def test_upcoming_events_parse_times_and_only_https_links(self) -> None:
        from yuri.integrations.google import GoogleServices

        items = [
            {"id": "a", "summary": "Design review", "start": {"dateTime": "2026-12-01T09:30:00Z"},
             "conferenceData": {"entryPoints": [{"entryPointType": "video", "uri": "https://zoom.us/j/1"}]}},
            {"id": "b", "summary": "Offsite", "start": {"date": "2026-12-02"},
             "location": "javascript:alert(1)"},
        ]
        calendar = mock.Mock()
        calendar.events.return_value.list.return_value.execute.return_value = {"items": items}
        services = GoogleServices(mock.Mock(), service_builder=lambda *a, **k: calendar)

        events = services.upcoming_events(NOW)

        self.assertEqual([(e.title, e.all_day, e.link) for e in events],
                         [("Design review", False, "https://zoom.us/j/1"), ("Offsite", True, None)])
        self.assertEqual(events[0].start, datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc))


class MeetingCommandTests(unittest.TestCase):
    @mock.patch("yuri.skills.webbrowser.open")
    @mock.patch("yuri.skills.load_services")
    def test_join_meeting_opens_the_call_link(self, load: mock.Mock, open_url: mock.Mock) -> None:
        services = FakeServices()
        services.events[0] = CalendarEvent(
            "standup", "Standup", datetime.now().astimezone() + timedelta(minutes=5), False,
            "https://meet.google.com/abc",
        )
        load.return_value = services
        self.assertEqual(run_skill("join the meeting", None), "Opening the call for Standup.")
        open_url.assert_called_once_with("https://meet.google.com/abc")

    @mock.patch("yuri.skills.load_services", return_value=None)
    def test_google_commands_explain_when_not_connected(self, _load: mock.Mock) -> None:
        for command in ("any packages", "next meeting", "calendar tomorrow"):
            self.assertIn("Open Connections", run_skill(command, None))


if __name__ == "__main__":
    unittest.main()
