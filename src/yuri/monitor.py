"""Proactive Gmail/Calendar watch: meeting heads-ups, package updates, important mail."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta

from typing import Any

from yuri.integrations.google import PACKAGE_QUERY, CalendarEvent
from yuri.integrations.quick import load_services

MEETING_WARNING = timedelta(minutes=15)
_IMPORTANT_QUERY = "is:unread is:important category:primary newer_than:1d"


class Watcher:
    def __init__(self, load_services: Callable[[], Any] = load_services) -> None:
        self._load_services = load_services
        self._warned_events: set[str] = set()
        self._seen_messages: set[str] | None = None  # None until the first (silent) pass

    def check(self, now: datetime | None = None) -> list[str]:
        """Return new things worth saying aloud. Raises GoogleIntegrationError."""
        services = self._load_services()
        if services is None:
            return []
        local_now = now or datetime.now().astimezone()
        alerts = []
        for event in services.upcoming_events(local_now, days=1):
            until = event.start - local_now
            if event.all_day or event.id in self._warned_events or not timedelta(0) <= until <= MEETING_WARNING:
                continue
            minutes = until.total_seconds() / 60
            self._warned_events.add(event.id)
            text = f"Heads up: {event.title} starts in {max(1, round(minutes))} minutes."
            if event.link:
                text += " Say 'join meeting' and I'll open the call."
            alerts.append(text)

        messages = [
            ("Package update", item)
            for item in services.recent_messages(f"newer_than:1d {PACKAGE_QUERY}", limit=5)
        ] + [
            ("New important email", item)
            for item in services.recent_messages(_IMPORTANT_QUERY, limit=5)
        ]
        first_pass = self._seen_messages is None
        seen = self._seen_messages if self._seen_messages is not None else set()
        for label, (message_id, summary) in messages:
            if message_id not in seen and not first_pass:
                alerts.append(f"{label}: {summary}.")
            seen.add(message_id)
        self._seen_messages = seen
        return alerts

    def dashboard(self, now: datetime | None = None) -> dict[str, Any] | None:
        """Everything the TODAY page and HUD show. None when mail isn't connected."""
        services = self._load_services()
        if services is None:
            return None
        local_now = now or datetime.now().astimezone()
        return {
            "events": services.upcoming_events(local_now, days=7, limit=4),
            "parcels": track_parcels(
                summary for _id, summary in services.recent_messages(f"newer_than:10d {PACKAGE_QUERY}", 15)
            ),
            "unread": [summary for _id, summary in services.recent_messages(_UNREAD_QUERY, 6)],
        }


_UNREAD_QUERY = "is:unread category:primary newer_than:7d"
# Carriers send mail for other shops; the shop name is then in the subject.
_CARRIERS = ("shiprocket", "delhivery", "bluedart", "blue dart", "ekart", "xpressbees", "dtdc",
             "ecom express", "india post", "shadowfax", "aftership", "smartr")
# (pattern, label, stage) checked in order; a higher stage is further along.
_STAGES = (
    (r"out for delivery|arriving today", "Out for delivery", 3),
    (r"(?<!be )\bdelivered\b(?! by| on| tomorrow)", "Delivered", 4),
    (r"shipped|dispatched|on (?:its|the) way|in transit|arriving|will be delivered", "Shipped", 2),
    (r"picked|packed|ready to ship", "Packed", 1),
)


def split_sender(summary: str) -> tuple[str, str]:
    """("subject", "sender name") from a "subject - from Name <addr>" summary."""
    subject, _, sender = summary.rpartition(" - from ")
    if not subject:
        return summary, ""
    name = re.sub(r"<[^>]*>", "", sender).strip(' "') or sender
    return subject, name


def track_parcels(summaries: Any) -> list[dict[str, str]]:
    """One entry per shop from delivery emails (newest first), with its latest status."""
    parcels: dict[str, dict[str, str]] = {}
    for summary in summaries:
        subject, sender = split_sender(summary)
        status = next((label for pattern, label, _ in _STAGES if re.search(pattern, subject, re.I)), "Ordered")
        shop = None
        if not any(carrier in sender.casefold() for carrier in _CARRIERS):
            shop = re.sub(r"(?i)\.(com|in|co\.in)$|\b(no-?reply|orders?|support)\b", "", sender).strip(" -.")
        match = re.search(r"(?i)\border from ([\w&' ]{2,30}?)(?: is| has|!|,|$)|\byour ([\w&' ]{2,30}?) order\b",
                          subject)
        if match:
            shop = shop if shop and len(shop) > 3 and " " in shop else (match.group(1) or match.group(2))
        shop = (shop or sender or "Package").strip()
        key = re.sub(r"[^a-z0-9]", "", shop.casefold())
        item = re.match(r"(?i)^(.{3,60}?) from your order", subject)
        if key not in parcels:  # newest email wins
            parcels[key] = {"shop": shop[:1].upper() + shop[1:], "status": status,
                            "item": item.group(1).strip() if item else ""}
    return list(parcels.values())
