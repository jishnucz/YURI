from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import unittest

from oauthlib.oauth2.rfc6749.errors import AccessDeniedError

from yuri.integrations.google import (
    SCOPES,
    GoogleDailyUpdates,
    GoogleIntegrationError,
    GoogleServices,
)


class FakeRequest:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeMessages:
    def __init__(self):
        self.queries = []

    def list(self, **kwargs):
        self.queries.append(kwargs)
        if kwargs["q"].startswith("is:unread"):
            return FakeRequest({"messages": [{"id": "unread"}]})
        return FakeRequest({"messages": [{"id": "order"}]})

    def get(self, **kwargs):
        headers = (
            [
                {"name": "Subject", "value": "Meeting\nupdated"},
                {"name": "From", "value": "manager@example.test"},
            ]
            if kwargs["id"] == "unread"
            else [
                {"name": "Subject", "value": "Your order shipped"},
                {"name": "From", "value": "store@example.test"},
            ]
        )
        self.get_calls.append(kwargs)
        return FakeRequest({"payload": {"headers": headers}})

    get_calls = []


class FakeGmail:
    def __init__(self, messages):
        self._messages = messages

    def users(self):
        return self

    def messages(self):
        return self._messages


class FakeCalendarEvents:
    def __init__(self):
        self.list_kwargs = None

    def list(self, **kwargs):
        self.list_kwargs = kwargs
        return FakeRequest(
            {
                "items": [
                    {
                        "summary": "Team sync",
                        "start": {"dateTime": "2026-03-05T09:30:00+05:30"},
                    },
                    {
                        "summary": "Public holiday",
                        "start": {"date": "2026-03-05"},
                    },
                ]
            }
        )


class FakeCalendar:
    def __init__(self, events):
        self._events = events

    def events(self):
        return self._events


class GoogleServicesTests(unittest.TestCase):
    def test_reads_only_today_event_times_and_email_headers(self):
        messages = FakeMessages()
        messages.get_calls = []
        events = FakeCalendarEvents()
        services = {
            ("gmail", "v1"): FakeGmail(messages),
            ("calendar", "v3"): FakeCalendar(events),
        }
        service = GoogleServices(
            credentials=mock.Mock(),
            service_builder=lambda name, version, **kwargs: services[(name, version)],
        )
        now = datetime(
            2026, 3, 5, 8, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
        )

        updates = service.todays_updates(now)

        self.assertEqual(
            updates,
            GoogleDailyUpdates(
                calendar_events=("09:30 AM: Team sync", "All day: Public holiday"),
                unread_emails=("Meeting updated - from manager@example.test",),
                order_emails=("Your order shipped - from store@example.test",),
                order_message_ids=("order",),
            ),
        )
        self.assertEqual(
            [call["q"] for call in messages.queries],
            [
                f"is:unread after:{int(now.replace(hour=0).astimezone(timezone.utc).timestamp())}",
                f"after:{int(now.replace(hour=0).astimezone(timezone.utc).timestamp())} "
                "{order shipped delivery delivered purchase receipt}",
            ],
        )
        self.assertEqual(messages.queries[0]["maxResults"], 5)
        self.assertEqual(messages.get_calls[0]["format"], "metadata")
        self.assertEqual(
            messages.get_calls[0]["metadataHeaders"], ["Subject", "From"]
        )
        self.assertIn("timeMin", events.list_kwargs)
        self.assertTrue(events.list_kwargs["singleEvents"])
        self.assertEqual(events.list_kwargs["maxResults"], 10)

    def test_google_updates_reject_naive_datetimes(self):
        service = GoogleServices(credentials=mock.Mock())

        with self.assertRaisesRegex(ValueError, "must include a timezone"):
            service.todays_updates(datetime(2026, 3, 5, 8, 0))

    def test_connect_requires_a_local_oauth_client_file(self):
        with TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"

            with self.assertRaisesRegex(GoogleIntegrationError, "was not found"):
                GoogleServices.connect(missing)

    def test_connect_uses_read_only_scopes_and_persists_token_in_keyring(self):
        with TemporaryDirectory() as directory:
            client_file = Path(directory) / "credentials.json"
            client_file.write_text("{}", encoding="utf-8")
            credentials = mock.Mock(refresh_token="refresh-token")
            credentials.to_json.return_value = '{"refresh_token":"refresh-token"}'
            flow = mock.Mock()
            flow.run_local_server.return_value = credentials
            backend = mock.Mock()

            with (
                mock.patch(
                    "yuri.integrations.google._secure_keyring", return_value=backend
                ),
                mock.patch(
                    "yuri.integrations.google.InstalledAppFlow."
                    "from_client_secrets_file",
                    return_value=flow,
                ) as create_flow,
            ):
                service = GoogleServices.connect(client_file)

        self.assertIs(service.credentials, credentials)
        create_flow.assert_called_once_with(str(client_file), SCOPES)
        flow.run_local_server.assert_called_once_with(
            port=0,
            access_type="offline",
            prompt="consent",
            open_browser=True,
        )
        backend.set_password.assert_called_once_with(
            "YURI Google integration", "primary", credentials.to_json.return_value
        )

    def test_oauth_access_denied_explains_google_test_user_gate(self):
        with TemporaryDirectory() as directory:
            client_file = Path(directory) / "credentials.json"
            client_file.write_text("{}", encoding="utf-8")
            flow = mock.Mock()
            flow.run_local_server.side_effect = AccessDeniedError(
                description="The user is not an allowed test user."
            )

            with (
                mock.patch("yuri.integrations.google._secure_keyring"),
                mock.patch(
                    "yuri.integrations.google.InstalledAppFlow."
                    "from_client_secrets_file",
                    return_value=flow,
                ),
            ):
                with self.assertRaisesRegex(
                    GoogleIntegrationError,
                    "add this Google account as a test user",
                ):
                    GoogleServices.connect(client_file)


if __name__ == "__main__":
    unittest.main()
