"""Offline follow-ups for delivery notices already seen in a conversation."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

from yuri.integrations.google import PACKAGE_QUERY, GoogleIntegrationError
from yuri.memory.store import MemoryStore
from yuri.monitor import Delivery, delivery_source, track_delivery_messages


_PARCEL = re.compile(r"\b(?:packages?|parcels?|orders?|shipments?|deliver(?:y|ies))\b", re.I)
_QUERY = re.compile(r"^(?:when|where|what(?:'s| is| time)|is|are|will|should|do i have|any|check|show|track|expected)\b",
                    re.I)
_BARE_QUERY = re.compile(r"^(?:my )?(?:packages?|parcels?|orders?|shipments?|deliver(?:y|ies))"
                         r"(?: (?:status|update|coming|arriving))?(?: (?:today|tomorrow))?$", re.I)
_RECEIVED = re.compile(r"\b(?:i(?:'ve| have)? (?:already |just )?(?:got|received)|"
                       r"(?:is|was|has been) (?:already )?(?:delivered|received)|"
                       r"mark\b.*\b(?:received|delivered)|(?:don['’]t|stop) (?:keep )?remind(?:ing)? me|"
                       r"dismiss|already (?:arrived|delivered))\b", re.I)
_CANCEL = {"no", "cancel", "never mind", "nevermind"}
_POSITIONS = {"first": 0, "second": 1, "third": 2}
_GENERIC = {"a", "again", "an", "already", "and", "arrived", "as", "delivered", "dismiss", "don", "dont", "for", "got",
            "has", "have", "i", "is", "it", "its", "just", "mark", "me", "my", "no", "of", "one", "order", "package",
            "parcel", "received", "remind", "reminding", "shipment", "stop", "t", "that", "the", "this", "ve", "was"}


@dataclass
class DeliveryContext:
    parcels: tuple[Delivery, ...] = ()
    pending: tuple[Delivery, ...] = ()
    last_dismissed: Delivery | None = None


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold()))


def _match(text: str, parcels: tuple[Delivery, ...]) -> tuple[Delivery, ...]:
    words = _words(text) - _GENERIC
    for word, index in _POSITIONS.items():
        if word in words and index < len(parcels):
            return (parcels[index],)
    scored = [(len(words & (_words(f"{parcel.label} {parcel.reference}") - _GENERIC)), parcel) for parcel in parcels]
    best = max((score for score, _ in scored), default=0)
    return tuple(parcel for score, parcel in scored if score and score == best)


def _fetch(load_services: Callable[[], Any]) -> tuple[Any, list[Delivery]]:
    services = load_services()
    messages = services.recent_messages(f"newer_than:10d {PACKAGE_QUERY}", limit=15)
    return services, track_delivery_messages(messages, delivery_source(services))


def _active(parcels: Iterable[Delivery], dismissed: set[str]) -> tuple[Delivery, ...]:
    return tuple(parcel for parcel in parcels if parcel.status != "Delivered" and not parcel.keys & dismissed)


def _ask(context: DeliveryContext, parcels: tuple[Delivery, ...]) -> str:
    context.pending = parcels
    if len(parcels) == 1:
        return f"Do you mean {parcels[0].label}? Say yes or give the shop or item name."
    if parcels:
        return "Which package did you receive? " + "; ".join(dict.fromkeys(parcel.label for parcel in parcels)) + "."
    return "I don't have an active shipment to match. Which shop or item did you receive?"


def _acknowledge(parcel: Delivery, store: MemoryStore | None, context: DeliveryContext) -> str:
    if store is None:
        return "I couldn't save this delivery update."
    store.dismiss_delivery(parcel.keys | parcel.related_keys)
    context.pending = ()
    context.parcels = tuple(candidate for candidate in context.parcels if candidate != parcel)
    context.last_dismissed = parcel
    return f"Got it. I'll stop delivery reminders for {parcel.label}."


def _timing(parcel: Delivery, current_ids: set[str]) -> str:
    if parcel.message_id not in current_ids:
        return ""
    if parcel.status == "Out for delivery" or re.search(r"\b(?:arriv\w*|deliver\w*|expected).*\btoday\b", parcel.subject, re.I):
        return "today"
    if re.search(r"\b(?:arriv\w*|deliver\w*|expected).*\btomorrow\b", parcel.subject, re.I):
        return "tomorrow"
    if day := re.search(r"\b(by|on)\s+(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
                        parcel.subject, re.I):
        return f"{day[1].lower()} {day[2].title()}"
    return ""


def run_delivery_command(
    text: str, store: MemoryStore | None, load_services: Callable[[], Any], context: DeliveryContext | None,
) -> str | None:
    context = context or DeliveryContext()
    lower = text.casefold()
    domain = bool(_PARCEL.search(text))
    received = bool(_RECEIVED.search(text)) and (domain or bool(context.parcels or context.pending or context.last_dismissed))
    if received and re.search(r"\b(?:got|received)\s+(?:an? |the )?(?:e-?mail|message|notification|link)\b", lower):
        return None
    pending, context.pending = context.pending, ()
    if pending and lower in _CANCEL:
        return "Okay, I'll leave your delivery reminders as they are."
    query = domain and bool(_QUERY.match(text) or _BARE_QUERY.fullmatch(text))
    if pending and not query and not received:
        matches = pending if lower in {"yes", "yes that's it", "correct"} else _match(text, pending)
        if len(matches) == 1:
            return _acknowledge(matches[0], store, context)
        if matches:
            return _ask(context, matches)
    partial = domain and bool(re.fullmatch(r"(?:that|this|the|my) .+ (?:is|has) already", lower))
    if not received and not query and not partial:
        return None

    try:
        dismissed = store.dismissed_delivery_keys() if store is not None else set()
        if received or partial:
            candidates = _active(pending or context.parcels, dismissed)
            matches = _match(text, candidates)
            generic = not (_words(lower) - _GENERIC)
            if received and context.last_dismissed and not pending and (
                generic or (not matches and _match(text, (context.last_dismissed,)))
            ):
                return f"Delivery reminders for {context.last_dismissed.label} are already off."
            if not candidates:
                _, parcels = _fetch(load_services)
                candidates = _active(parcels, dismissed)
                matches = _match(text, candidates)
            if received and len(matches) == 1:
                return _acknowledge(matches[0], store, context)
            if received and len(candidates) == 1 and generic:
                return _acknowledge(candidates[0], store, context)
            return _ask(context, matches or candidates)

        services, parcels = _fetch(load_services)
        active = _active(parcels, dismissed)
        context.parcels = active
        context.last_dismissed = None
        if not active:
            return "I found no active shipments in your recent shipping emails."
        if not (_words(text) & {"today", "tomorrow", "when", "eta", "arrive", "arriving", "coming", "expected"}):
            return f"{len(active)} on the way. " + "; ".join(f"{item.label}, {item.status.lower()}" for item in active) + "."
        midnight = datetime.combine(datetime.now().astimezone().date(), datetime.min.time()).astimezone()
        tomorrow = (midnight.replace(tzinfo=None) + timedelta(days=1)).astimezone()
        current = {message_id for message_id, _ in services.recent_messages(
            f"after:{int(midnight.timestamp())} before:{int(tomorrow.timestamp())} {PACKAGE_QUERY}", limit=15,
        )}
        timings = [(_timing(parcel, current), parcel) for parcel in active]
        day = "today" if "today" in lower.split() else "tomorrow" if "tomorrow" in lower.split() else ""
        if day:
            coming = tuple(parcel for timing, parcel in timings if timing == day)
            if coming:
                context.parcels = coming
                return f"Expected {day} according to your shipping emails: " + "; ".join(p.label for p in coming) + "."
            return f"No recent shipping email confirms a delivery {day}. " + "; ".join(
                f"{parcel.label}, {parcel.status.lower()}" for parcel in active) + "."
        return "; ".join(f"{parcel.label}, expected {timing}" if timing else
                         f"{parcel.label}, {parcel.status.lower()}, no confirmed arrival date"
                         for timing, parcel in timings) + "."
    except GoogleIntegrationError as exc:
        return f"I couldn't check your recent shipping emails. {exc}"
