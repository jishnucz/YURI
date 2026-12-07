"""Connect without a Google Cloud project: Gmail over IMAP with an app password,
and any calendar (Google, Outlook, iCloud) through its private iCal (.ics) link."""

from __future__ import annotations

import email.policy
import imaplib
import json
import re
from datetime import datetime, time, timedelta
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser, BytesParser
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

import icalendar
import keyring
import recurring_ical_events

from yuri.integrations.google import (
    PACKAGE_QUERY,
    CalendarEvent,
    GoogleDailyUpdates,
    GoogleIntegrationError,
    _clean_header,
    _secure_keyring,
)

IMAP_HOST = "imap.gmail.com"
APP_PASSWORD_PAGE = "https://myaccount.google.com/apppasswords"
_KEYRING_SERVICE = "YURI quick connect"
_KEYRING_USERNAME = "config"
_MEETING_LINK = re.compile(
    r"https://(?:meet\.google\.com|[\w.-]*zoom\.us|teams\.microsoft\.com|teams\.live\.com)/[^\s<>\"')]+"
)


_ICS_TYPES = {"text/calendar", "application/ics"}


class QuickServices:
    """Same read-only methods as GoogleServices, so the rest of YURI can use either."""

    def __init__(
        self,
        address: str | None = None,
        app_password: str | None = None,
        calendar_url: str | None = None,
        imap_factory: Any = imaplib.IMAP4_SSL,
        fetch: Any = None,
    ) -> None:
        self.address = address or None
        self.app_password = (app_password or "").replace(" ", "") or None  # Google shows it in groups of 4
        self.calendar_url = calendar_url or None
        self._imap_factory = imap_factory
        self._fetch = fetch or _fetch

    # --- stored configuration (Windows Credential Manager) --------------------

    @classmethod
    def load(cls) -> QuickServices | None:
        stored = _secure_keyring().get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        if not stored:
            return None
        try:
            data = json.loads(stored)
        except json.JSONDecodeError as exc:
            raise GoogleIntegrationError("Saved quick-connect settings are damaged.") from exc
        return cls(data.get("address"), data.get("app_password"), data.get("calendar_url"))

    @classmethod
    def save(
        cls,
        address: str | None = None,
        app_password: str | None = None,
        calendar_url: str | None = None,
    ) -> QuickServices:
        """Verify the new pieces, then store them alongside anything saved before."""
        current = cls.load() or cls()
        updated = cls(
            address if address is not None else current.address,
            app_password if app_password is not None else current.app_password,
            calendar_url if calendar_url is not None else current.calendar_url,
        )
        if address is not None or app_password is not None:
            if not (updated.address and updated.app_password):
                raise GoogleIntegrationError("Enter both your Gmail address and the app password.")
            updated._imap().logout()  # proves the password works before it is stored
        if calendar_url is not None and updated.calendar_url:
            if not updated.calendar_url.startswith("https://"):
                raise GoogleIntegrationError("The calendar link must start with https://")
            updated.upcoming_events(days=1)
        _secure_keyring().set_password(
            _KEYRING_SERVICE,
            _KEYRING_USERNAME,
            json.dumps(
                {
                    "address": updated.address,
                    "app_password": updated.app_password,
                    "calendar_url": updated.calendar_url,
                }
            ),
        )
        return updated

    @classmethod
    def forget(cls) -> bool:
        backend = _secure_keyring()
        try:
            backend.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        except keyring.errors.PasswordDeleteError:
            return False
        return True

    # --- mail -----------------------------------------------------------------

    def account_email(self) -> str:
        return self.address or "calendar link only"

    def _imap(self) -> Any:
        try:
            client = self._imap_factory(IMAP_HOST, timeout=15)
            client.login(self.address, self.app_password)
            client.select("INBOX", readonly=True)  # read-only: nothing is marked as read
        except imaplib.IMAP4.error as exc:
            raise GoogleIntegrationError(
                "Gmail refused the sign-in. Use a 16-letter app password, not your normal "
                f"password (2-Step Verification must be on). Details: {exc}"
            ) from exc
        except OSError as exc:
            raise GoogleIntegrationError(f"Could not reach Gmail: {exc}") from exc
        return client

    def recent_messages(self, query: str, limit: int = 5) -> list[tuple[str, str]]:
        """(uid, "subject - from sender"), newest first. Headers only, never bodies."""
        if not (self.address and self.app_password):
            return []
        client = self._imap()
        try:
            # X-GM-RAW accepts normal Gmail search syntax over IMAP.
            status, data = client.uid("SEARCH", "X-GM-RAW", _imap_quote(query))
            if status != "OK":
                raise GoogleIntegrationError(f"Gmail search failed: {data}")
            uids = (data[0] or b"").split()[-limit:][::-1]
            results = []
            for uid in uids:
                status, parts = client.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])")
                raw = next((part[1] for part in parts if isinstance(part, tuple)), b"")
                headers = BytesHeaderParser().parsebytes(raw)
                subject = _decode(headers.get("Subject", "(no subject)"))
                sender = _decode(headers.get("From", "unknown sender"))
                results.append((uid.decode(), f"{_clean_header(subject)} - from {_clean_header(sender)}"))
            return results
        except (imaplib.IMAP4.error, OSError) as exc:
            raise GoogleIntegrationError(f"Could not read Gmail: {exc}") from exc
        finally:
            try:
                client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass

    # --- calendar ---------------------------------------------------------------

    def upcoming_events(
        self, now: datetime | None = None, days: int = 7, limit: int = 10
    ) -> list[CalendarEvent]:
        """Events from the calendar link, plus meeting invites found in Gmail."""
        local_now = now or datetime.now().astimezone()
        calendars = []
        if self.calendar_url:
            try:
                calendars.append(icalendar.Calendar.from_ical(self._fetch(self.calendar_url)))
            except (URLError, TimeoutError, OSError) as exc:
                raise GoogleIntegrationError(f"Could not download the calendar: {exc}") from exc
            except ValueError as exc:
                raise GoogleIntegrationError(f"The calendar link didn't return a calendar: {exc}") from exc
        calendars.extend(self._invite_calendars())
        events: dict[str, CalendarEvent] = {}
        for calendar in calendars:
            for event in _events_between(calendar, local_now, local_now + timedelta(days=days)):
                events.setdefault(event.id, event)  # same meeting in link and invite: keep one
        return sorted(events.values(), key=lambda event: event.start)[:limit]

    def _invite_calendars(self) -> list[Any]:
        """Calendar attachments (.ics) from invites in the last 60 days, newest version
        of each meeting, minus cancelled ones. Lets meetings show without a calendar link."""
        if not (self.address and self.app_password):
            return []
        client = self._imap()
        latest: dict[str, Any] = {}
        try:
            status, data = client.uid("SEARCH", "X-GM-RAW", _imap_quote("filename:ics newer_than:60d"))
            if status != "OK":
                return []
            for uid in (data[0] or b"").split()[-25:]:  # oldest first, so updates win
                status, parts = client.uid("FETCH", uid, "(BODY.PEEK[])")
                raw = next((part[1] for part in parts if isinstance(part, tuple)), b"")
                for attachment in BytesParser(policy=email.policy.default).parsebytes(raw).walk():
                    name = (attachment.get_filename() or "").casefold()
                    if attachment.get_content_type() not in _ICS_TYPES and not name.endswith(".ics"):
                        continue
                    try:
                        calendar = icalendar.Calendar.from_ical(attachment.get_payload(decode=True) or b"")
                    except ValueError:
                        continue  # a broken attachment must not hide the others
                    cancelled = str(calendar.get("METHOD", "")).upper() == "CANCEL"
                    for uid_value in {str(e.get("UID", "")) for e in calendar.walk("VEVENT")}:
                        if cancelled:
                            latest.pop(uid_value, None)
                        else:
                            latest[uid_value] = calendar
        except (imaplib.IMAP4.error, OSError) as exc:
            raise GoogleIntegrationError(f"Could not read meeting invites: {exc}") from exc
        finally:
            try:
                client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
        return list({id(calendar): calendar for calendar in latest.values()}.values())

    # --- daily briefing -----------------------------------------------------------

    def todays_updates(self, now: datetime | None = None) -> GoogleDailyUpdates:
        local_now = now or datetime.now().astimezone()
        midnight = datetime.combine(local_now.date(), time.min, local_now.tzinfo)
        events = [
            e for e in self.upcoming_events(midnight, days=1)
            if e.start.date() == local_now.date() or e.all_day
        ]
        after = int(midnight.timestamp())
        unread = self.recent_messages(f"is:unread after:{after}", 5)
        orders = self.recent_messages(f"after:{after} {PACKAGE_QUERY}", 5)
        return GoogleDailyUpdates(
            calendar_events=tuple(
                f"All day: {e.title}" if e.all_day else f"{e.start:%I:%M %p}: {e.title}"
                for e in events
            ),
            unread_emails=tuple(summary for _, summary in unread),
            order_emails=tuple(summary for _, summary in orders),
            order_message_ids=tuple(message_id for message_id, _ in orders),
        )


def _events_between(calendar: Any, start: datetime, end: datetime) -> list[CalendarEvent]:
    tz = start.tzinfo
    events = []
    for component in recurring_ical_events.of(calendar).between(start, end):
        when = component.get("DTSTART").dt
        all_day = not isinstance(when, datetime)
        if all_day:
            when = datetime.combine(when, time.min, tz)
        elif when.tzinfo is None:
            when = when.replace(tzinfo=tz)  # "floating" times are local
        text = " ".join(
            str(component.get(key, ""))
            for key in ("X-GOOGLE-CONFERENCE", "LOCATION", "DESCRIPTION", "URL")
        )
        link = _MEETING_LINK.search(text)
        events.append(
            CalendarEvent(
                id=f"{component.get('UID', '')}@{when.isoformat()}",
                title=_clean_header(str(component.get("SUMMARY", "Untitled event"))),
                start=when.astimezone(tz),
                all_day=all_day,
                link=link.group(0) if link else None,
            )
        )
    return events


def _fetch(url: str) -> bytes:
    with urlopen(Request(url, headers={"User-Agent": "YURI"}), timeout=15) as response:
        return response.read()


def _imap_quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError):
        return value


def load_services() -> Any:
    """Whichever connection is set up: Google OAuth first, then quick connect. None if neither."""
    from yuri.integrations.google import GoogleServices

    try:
        google = GoogleServices.load()
    except GoogleIntegrationError:
        quick = QuickServices.load()
        if quick is None:
            raise
        return quick
    return google or QuickServices.load()
