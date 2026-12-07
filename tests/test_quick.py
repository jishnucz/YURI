import unittest
from datetime import datetime, timedelta, timezone

from yuri.integrations.google import GoogleIntegrationError
from yuri.integrations.quick import QuickServices

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))

ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:standup
SUMMARY:Daily standup
DTSTART:20261125T043000Z
DTEND:20261125T044500Z
RRULE:FREQ=DAILY
DESCRIPTION:Join with Google Meet: https://meet.google.com/abc-defg-hij
END:VEVENT
BEGIN:VEVENT
UID:trip
SUMMARY:Goa trip
DTSTART;VALUE=DATE:20261203
DTEND;VALUE=DATE:20261204
END:VEVENT
END:VCALENDAR
"""


class FakeImap:
    instances: list["FakeImap"] = []

    def __init__(self, host, timeout=None):
        self.commands = []
        FakeImap.instances.append(self)

    def login(self, user, password):
        if password != "abcdabcdabcdabcd":
            import imaplib

            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")

    def select(self, mailbox, readonly=False):
        self.readonly = readonly

    def uid(self, command, *args):
        self.commands.append((command, args))
        if command == "SEARCH":
            return "OK", [b"101 102"]
        header = (b"Subject: =?UTF-8?B?WW91ciBvcmRlciBzaGlwcGVk?=\r\nFrom: Shop <s@shop.in>\r\n\r\n"
                  if args[0] == b"102" else b"Subject: Old\r\nFrom: a@b.c\r\n\r\n")
        return "OK", [(b"1 (UID 1)", header), b")"]

    def logout(self):
        pass


class QuickServicesTests(unittest.TestCase):
    def test_calendar_link_expands_recurring_meetings_with_call_links(self) -> None:
        services = QuickServices(calendar_url="https://example.test/basic.ics", fetch=lambda url: ICS)

        events = services.upcoming_events(NOW, days=3)

        standups = [e for e in events if e.title == "Daily standup"]
        self.assertEqual(standups[0].start, datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc))
        self.assertEqual(standups[0].link, "https://meet.google.com/abc-defg-hij")
        self.assertIn(("Goa trip", True), [(e.title, e.all_day) for e in events])
        self.assertEqual(events, sorted(events, key=lambda e: e.start))

    def test_gmail_over_imap_is_read_only_and_decodes_headers(self) -> None:
        services = QuickServices("me@gmail.com", "abcd abcd abcd abcd", imap_factory=FakeImap)

        messages = services.recent_messages('subject:(shipped OR "on its way")', limit=5)

        self.assertEqual(messages[0], ("102", "Your order shipped - from Shop <s@shop.in>"))
        imap = FakeImap.instances[-1]
        self.assertTrue(imap.readonly)
        search = imap.commands[0][1]
        self.assertEqual(search, ("X-GM-RAW", '"subject:(shipped OR \\"on its way\\")"'))
        self.assertIn("BODY.PEEK", imap.commands[1][1][1])  # PEEK: never marks mail as read

    def test_wrong_password_explains_app_passwords(self) -> None:
        services = QuickServices("me@gmail.com", "my-normal-password", imap_factory=FakeImap)
        with self.assertRaisesRegex(GoogleIntegrationError, "app password"):
            services.recent_messages("is:unread")

    def test_meetings_come_from_gmail_invites_and_cancellations_remove_them(self) -> None:
        from email.message import EmailMessage

        def invite(uid: str, title: str, method: str = "REQUEST") -> bytes:
            message = EmailMessage()
            message["Subject"] = f"Invitation: {title}"
            message.set_content("You are invited")
            message.add_attachment(
                ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:" + method + "\r\nBEGIN:VEVENT\r\n"
                 "UID:" + uid + "\r\nSUMMARY:" + title + "\r\nDTSTART:20261202T093000Z\r\n"
                 "DTEND:20261202T100000Z\r\nLOCATION:https://teams.microsoft.com/l/meetup-join/abc\r\n"
                 "END:VEVENT\r\nEND:VCALENDAR\r\n").encode(),
                maintype="text", subtype="calendar", filename="invite.ics",
            )
            return message.as_bytes()

        mails = {b"1": invite("interview", "Interview"), b"2": invite("sync", "Team sync"),
                 b"3": invite("sync", "Team sync", "CANCEL")}

        class InviteImap(FakeImap):
            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"1 2 3"]
                return "OK", [(b"1 (UID 1)", mails[args[0]]), b")"]

        services = QuickServices("me@gmail.com", "abcdabcdabcdabcd", imap_factory=InviteImap)

        events = services.upcoming_events(NOW, days=2)

        self.assertEqual([e.title for e in events], ["Interview"])
        self.assertEqual(events[0].link, "https://teams.microsoft.com/l/meetup-join/abc")

    def test_nothing_configured_returns_nothing(self) -> None:
        self.assertEqual(QuickServices().recent_messages("is:unread"), [])
        self.assertEqual(QuickServices().upcoming_events(NOW), [])


if __name__ == "__main__":
    unittest.main()
