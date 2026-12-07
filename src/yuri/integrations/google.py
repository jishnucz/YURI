"""Read-only Google Gmail and Calendar integration for YURI."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import keyring
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from keyring.backends.Windows import WinVaultKeyring
from oauthlib.oauth2.rfc6749.errors import OAuth2Error

SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
)
_KEYRING_SERVICE = "YURI Google integration"
_KEYRING_USERNAME = "primary"


class GoogleIntegrationError(RuntimeError):
    """Raised when Google authorization or read-only API access fails."""


@dataclass(frozen=True)
class GoogleDailyUpdates:
    calendar_events: tuple[str, ...]
    unread_emails: tuple[str, ...]
    order_emails: tuple[str, ...]
    order_message_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    title: str
    start: datetime
    all_day: bool
    link: str | None  # https video-call link, if the invite has one


# Shipping/delivery mail, matched on the subject only so newsletters don't trip it.
PACKAGE_QUERY = (
    '-category:promotions subject:(shipped OR dispatched OR "out for delivery" OR '
    'arriving OR delivered OR "on its way" OR "been picked")'
)


class GoogleServices:
    def __init__(
        self,
        credentials: Credentials,
        service_builder: Callable[..., Any] = build,
    ) -> None:
        self.credentials = credentials
        self._service_builder = service_builder
        self._gmail: Any | None = None
        self._calendar: Any | None = None

    @classmethod
    def connect(cls, client_file: Path) -> GoogleServices:
        if not client_file.is_file():
            raise GoogleIntegrationError(
                "Google OAuth client JSON was not found. Set "
                "YURI_GOOGLE_CLIENT_FILE to its local path."
            )
        backend = _secure_keyring()
        try:
            flow = InstalledAppFlow.from_client_secrets_file(
                str(client_file), SCOPES
            )
            credentials = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="consent",
                open_browser=True,
            )
            if not credentials.refresh_token:
                raise GoogleIntegrationError(
                    "Google did not return a refresh token. Revoke YURI's access "
                    "from your Google account and run the connection command again."
                )
            backend.set_password(
                _KEYRING_SERVICE,
                _KEYRING_USERNAME,
                credentials.to_json(),
            )
        except GoogleIntegrationError:
            raise
        except OAuth2Error as exc:
            if exc.error == "access_denied":
                raise GoogleIntegrationError(
                    "Google denied access. If the OAuth app is in Testing, add "
                    "this Google account as a test user in the consent screen, "
                    "then try connecting again."
                ) from exc
            raise GoogleIntegrationError(
                f"Google authorization failed: {exc}"
            ) from exc
        except (GoogleAuthError, OSError, ValueError) as exc:
            raise GoogleIntegrationError(
                f"Google authorization failed: {exc}"
            ) from exc
        return cls(credentials)

    @classmethod
    def load(cls) -> GoogleServices | None:
        backend = _secure_keyring()
        try:
            stored = backend.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
            if stored is None:
                return None
            credential_info = json.loads(stored)
            credentials = Credentials.from_authorized_user_info(
                credential_info, SCOPES
            )
            if credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())
                backend.set_password(
                    _KEYRING_SERVICE,
                    _KEYRING_USERNAME,
                    credentials.to_json(),
                )
            if not credentials.valid:
                raise GoogleIntegrationError(
                    "Stored Google authorization is no longer valid. "
                    "Run yuri --connect-google to reconnect."
                )
            return cls(credentials)
        except GoogleIntegrationError:
            raise
        except (GoogleAuthError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise GoogleIntegrationError(
                f"Could not load Google authorization: {exc}"
            ) from exc

    @classmethod
    def disconnect(cls) -> bool:
        backend = _secure_keyring()
        try:
            backend.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        except keyring.errors.PasswordDeleteError:
            return False
        return True

    def todays_updates(self, now: datetime | None = None) -> GoogleDailyUpdates:
        local_now = now or datetime.now().astimezone()
        if local_now.tzinfo is None:
            raise ValueError("Google briefing time must include a timezone.")
        start = datetime.combine(local_now.date(), time.min, tzinfo=local_now.tzinfo)
        end = datetime.combine(
            local_now.date() + timedelta(days=1),
            time.min,
            tzinfo=local_now.tzinfo,
        )
        after = int(start.astimezone(timezone.utc).timestamp())
        try:
            calendar_events = self._today_calendar_events(start, end)
            unread_emails = self._email_subjects(
                f"is:unread after:{after}", limit=5
            )
            order_messages = self._email_headers(
                f"after:{after} {{order shipped delivery delivered purchase receipt}}",
                limit=5,
            )
        except (GoogleAuthError, HttpError, OSError, TypeError, ValueError) as exc:
            raise GoogleIntegrationError(
                f"Could not retrieve today's Google updates: {exc}"
            ) from exc
        return GoogleDailyUpdates(
            calendar_events=tuple(calendar_events),
            unread_emails=tuple(unread_emails),
            order_emails=tuple(summary for _, summary in order_messages),
            order_message_ids=tuple(message_id for message_id, _ in order_messages),
        )

    def upcoming_events(
        self, now: datetime | None = None, days: int = 7, limit: int = 10
    ) -> list[CalendarEvent]:
        """Primary-calendar events that have not ended yet, soonest first."""
        local_now = now or datetime.now().astimezone()
        try:
            response = (
                self._calendar_service()
                .events()
                .list(
                    calendarId="primary",
                    timeMin=local_now.isoformat(),
                    timeMax=(local_now + timedelta(days=days)).isoformat(),
                    singleEvents=True,
                    orderBy="startTime",
                    maxResults=limit,
                )
                .execute()
            )
        except (GoogleAuthError, HttpError, OSError, TypeError, ValueError) as exc:
            raise GoogleIntegrationError(f"Could not read your calendar: {exc}") from exc
        events = []
        for item in response.get("items", []):
            start_info = item.get("start", {})
            if "dateTime" in start_info:
                start = datetime.fromisoformat(start_info["dateTime"].replace("Z", "+00:00"))
                all_day = False
            elif "date" in start_info:
                start = datetime.combine(
                    datetime.fromisoformat(start_info["date"]).date(), time.min, local_now.tzinfo
                )
                all_day = True
            else:
                continue
            events.append(
                CalendarEvent(
                    id=str(item.get("id", "")),
                    title=_clean_header(item.get("summary", "Untitled event")),
                    start=start.astimezone(local_now.tzinfo),
                    all_day=all_day,
                    link=_meeting_link(item),
                )
            )
        return events

    def account_email(self) -> str:
        try:
            profile = self._gmail_service().users().getProfile(userId="me").execute()
        except (GoogleAuthError, HttpError, OSError, TypeError, ValueError) as exc:
            raise GoogleIntegrationError(f"Could not read the Gmail profile: {exc}") from exc
        return str(profile.get("emailAddress", "your Google account"))

    def recent_messages(self, query: str, limit: int = 5) -> list[tuple[str, str]]:
        """(message id, "subject - from sender") pairs; headers only, never bodies."""
        try:
            return self._email_headers(query, limit)
        except (GoogleAuthError, HttpError, OSError, TypeError, ValueError) as exc:
            raise GoogleIntegrationError(f"Could not read Gmail: {exc}") from exc

    def _email_subjects(self, query: str, limit: int) -> list[str]:
        return [summary for _id, summary in self._email_headers(query, limit)]

    def _email_headers(self, query: str, limit: int) -> list[tuple[str, str]]:
        response = (
            self._gmail_service()
            .users()
            .messages()
            .list(userId="me", q=query, maxResults=limit)
            .execute()
        )
        subjects: list[tuple[str, str]] = []
        for item in response.get("messages", []):
            message = (
                self._gmail_service()
                .users()
                .messages()
                .get(
                    userId="me",
                    id=item["id"],
                    format="metadata",
                    metadataHeaders=["Subject", "From"],
                )
                .execute()
            )
            headers = {
                header.get("name", "").casefold(): header.get("value", "")
                for header in message.get("payload", {}).get("headers", [])
            }
            subject = _clean_header(headers.get("subject", "(no subject)"))
            sender = _clean_header(headers.get("from", "unknown sender"))
            subjects.append((str(item["id"]), f"{subject} - from {sender}"))
        return subjects

    def _today_calendar_events(
        self, start: datetime, end: datetime
    ) -> list[str]:
        response = (
            self._calendar_service()
            .events()
            .list(
                calendarId="primary",
                timeMin=start.isoformat(),
                timeMax=end.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=10,
            )
            .execute()
        )
        events: list[str] = []
        for item in response.get("items", []):
            title = _clean_header(item.get("summary", "Untitled event"))
            start_info = item.get("start", {})
            if "dateTime" in start_info:
                event_time = datetime.fromisoformat(
                    start_info["dateTime"].replace("Z", "+00:00")
                ).astimezone(start.tzinfo)
                events.append(f"{event_time:%I:%M %p}: {title}")
            else:
                events.append(f"All day: {title}")
        return events

    def _gmail_service(self) -> Any:
        if self._gmail is None:
            self._gmail = self._service_builder(
                "gmail",
                "v1",
                credentials=self.credentials,
                cache_discovery=False,
            )
        return self._gmail

    def _calendar_service(self) -> Any:
        if self._calendar is None:
            self._calendar = self._service_builder(
                "calendar",
                "v3",
                credentials=self.credentials,
                cache_discovery=False,
            )
        return self._calendar


def _secure_keyring() -> Any:
    if os.name != "nt":
        raise GoogleIntegrationError(
            "Google credentials are currently supported only in Windows "
            "Credential Manager."
        )
    backend = keyring.get_keyring()
    if not isinstance(backend, WinVaultKeyring):
        raise GoogleIntegrationError(
            "YURI requires Windows Credential Manager for Google tokens. "
            "No credentials were read or stored."
        )
    return keyring


def _meeting_link(item: dict[str, Any]) -> str | None:
    """Only https links are returned: invites come from other people."""
    candidates = [item.get("hangoutLink")]
    candidates += [
        entry.get("uri")
        for entry in item.get("conferenceData", {}).get("entryPoints", [])
        if entry.get("entryPointType") == "video"
    ]
    candidates += re.findall(r"https://\S+", str(item.get("location", "")))
    return next((c for c in candidates if isinstance(c, str) and c.startswith("https://")), None)


def _clean_header(value: str) -> str:
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned[:160] or "(no subject)"
