"""Proactive Gmail/Calendar watch: meeting heads-ups, package updates, important mail."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256

from typing import Any

from yuri.integrations.google import PACKAGE_QUERY, CalendarEvent
from yuri.integrations.quick import QuickServices, load_services
from yuri.memory.store import MemoryStore

MEETING_WARNING = timedelta(minutes=15)
_IMPORTANT_QUERY = "is:unread is:important category:primary newer_than:1d"


class Watcher:
    def __init__(self, load_services: Callable[[], Any] = load_services, *, store: MemoryStore | None = None) -> None:
        self._load_services = load_services
        self._store = store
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
        dismissed = self._store.dismissed_delivery_keys() if self._store else set()
        source = delivery_source(services)
        for label, (message_id, summary) in messages:
            if message_id not in seen and not first_pass and not delivery_notice(message_id, summary, source).keys & dismissed:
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
        dismissed = self._store.dismissed_delivery_keys() if self._store else set()
        parcels = track_delivery_messages(services.recent_messages(f"newer_than:10d {PACKAGE_QUERY}", 15),
                                          delivery_source(services))
        return {
            "events": services.upcoming_events(local_now, days=7, limit=4),
            "parcels": [{"shop": parcel.shop, "status": parcel.status, "item": parcel.item}
                        for parcel in parcels if not parcel.keys & dismissed],
            "unread": [summary for _id, summary in services.recent_messages(_UNREAD_QUERY, 6)],
        }


_UNREAD_QUERY = "is:unread category:primary newer_than:7d"
# Carriers send mail for other shops; the shop name is then in the subject.
_CARRIERS = ("shiprocket", "delhivery", "bluedart", "blue dart", "ekart", "xpressbees", "dtdc",
             "ecom express", "india post", "shadowfax", "aftership", "smartr")
# (pattern, label, stage) checked in order; a higher stage is further along.
_STAGES = (
    (r"out for delivery", "Out for delivery"),
    (r"\b(?:was|has been|successfully) delivered\b|^(?:order |package )?delivered\b|"
     r"\b(?:parcel|package|order) delivered\b(?! (?:by|today|tomorrow))", "Delivered"),
    (r"shipped|dispatched|on (?:its|the) way|in transit|arriv|deliver(?:ed|y)", "Shipped"),
    (r"picked|packed|ready to ship", "Packed"),
)
_REFERENCE = re.compile(r"\b(order|tracking|awb)(?:\s*(?:id|number|no\.?))?\s*[:#-]?\s*"
                        r"([a-z0-9][a-z0-9-]{3,})\b", re.I)


@dataclass(frozen=True)
class Delivery:
    message_id: str
    subject: str
    shop: str
    status: str
    item: str
    reference: str
    keys: frozenset[str]
    related_keys: frozenset[str] = frozenset()

    @property
    def label(self) -> str:
        return f"{self.shop} ({self.item})" if self.item else self.shop


def delivery_source(services: Any) -> str:
    if isinstance(services, QuickServices):
        return f"imap:{(services.address or '').casefold()}"
    return "gmail"


def split_sender(summary: str) -> tuple[str, str]:
    """("subject", "sender name") from a "subject - from Name <addr>" summary."""
    subject, _, sender = summary.rpartition(" - from ")
    if not subject:
        return summary, ""
    name = re.sub(r"<[^>]*>", "", sender).strip(' "') or sender
    return subject, name


def delivery_notice(message_id: str, summary: str, source: str) -> Delivery:
    subject, sender = split_sender(summary)
    status = next((label for pattern, label in _STAGES if re.search(pattern, subject, re.I)), "Ordered")
    shop = ""
    if not any(carrier in sender.casefold() for carrier in _CARRIERS):
        shop = re.sub(r"(?i)\.(com|in|co\.in)$|\b(no-?reply|orders?|support)\b", "", sender).strip(" -.")
    match = re.search(r"(?i)\border from ([\w&' ]{2,30}?)(?: is| has|!|,|$)|\byour ([\w&' ]{2,30}?) order\b",
                      subject)
    if match and not (shop and len(shop) > 3 and " " in shop):
        shop = match.group(1) or match.group(2)
    shop = (shop or sender or "Package").strip()
    shop = shop[:1].upper() + shop[1:]
    item = re.match(r"(?i)^(.{3,60}?) from your order", subject)
    references = [value.casefold() for _, value in _REFERENCE.findall(subject) if any(c.isdigit() for c in value)]
    identities = [f"message:{message_id}"]
    identities.extend(f"reference:{_shop_key(shop)}:{value}" for value in references)
    keys = frozenset(sha256(f"{source}:{identity}".encode()).hexdigest() for identity in identities)
    return Delivery(message_id, subject, shop, status, item.group(1).strip() if item else "",
                    references[0] if references else "", keys)


def _shop_key(shop: str) -> str:
    return re.sub(r"[^a-z0-9]", "", shop.casefold())


def track_delivery_messages(messages: Iterable[tuple[str, str]], source: str) -> list[Delivery]:
    """Use the latest notice for each known shipment and keep distinct references apart."""
    notices = [delivery_notice(message_id, summary, source) for message_id, summary in messages]
    known: dict[str, set[str]] = {}
    for notice in notices:
        if identity := notice.reference or notice.item.casefold():
            known.setdefault(_shop_key(notice.shop), set()).add(identity)
    parcels: dict[tuple[str, str], Delivery] = {}
    for notice in notices:
        shop = _shop_key(notice.shop)
        identity = notice.reference or notice.item.casefold()
        options = known.get(shop, set())
        if not identity and len(options) == 1:
            identity = next(iter(options))
        key = (shop, identity)
        if previous := parcels.get(key):
            parcels[key] = replace(previous, item=previous.item or notice.item,
                                   related_keys=previous.related_keys | notice.keys)
        else:
            parcels[key] = notice
    return list(parcels.values())


def track_parcels(summaries: Iterable[str]) -> list[dict[str, str]]:
    return [{"shop": parcel.shop, "status": parcel.status, "item": parcel.item}
            for parcel in track_delivery_messages(((str(index), summary) for index, summary in enumerate(summaries)), "")]
