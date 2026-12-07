"""Local task and reminder commands shared by text and speech."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import re

from yuri.memory.store import MemoryStore


_NUMBERS = dict(zip(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty".split(), range(1, 21),
))
_DURATION = rf"(?P<amount>\d{{1,9}}|{'|'.join(_NUMBERS)}|a|an)\s*(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?)"
_DAY = r"(?P<day>today|tomorrow|\d{4}-\d{2}-\d{2})"
_CLOCK = rf"(?P<hour>\d{{1,2}}|{'|'.join(_NUMBERS)})" r"(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]\.?\s*m\.?)?"
_TASK_DUE = re.compile(rf"^(?P<title>.+?)\s+due\s+{_DAY}$", re.IGNORECASE)
_ABSOLUTE = (
    re.compile(rf"^remind me to (?P<title>.+?) (?:on )?{_DAY} at {_CLOCK}$", re.IGNORECASE),
    re.compile(rf"^remind me (?:on )?{_DAY} at {_CLOCK}\s+to\s+(?P<title>.+)$", re.IGNORECASE),
)
_RELATIVE = (
    re.compile(rf"^remind me (?:to )?(?P<title>.+?) in {_DURATION}$", re.IGNORECASE),
    re.compile(rf"^remind me in {_DURATION} (?:to )?(?P<title>.+)$", re.IGNORECASE),
    re.compile(rf"^(?:set |start )?(?:a )?timer (?:for )?{_DURATION}$", re.IGNORECASE),
)
_ADD_TASK = re.compile(r"^(?:add|create|new) (?:a )?task:? (?:to )?(?P<title>.+)$"
                       r"|^add (?P<item>.+) to my (?:tasks|task list|to-?do list)$", re.IGNORECASE)
_LIST = re.compile(r"^(?:(?:list|show)(?: me)? |what are )?(?:my )?"
                   r"(?P<kind>tasks|reminders)(?: (?:due )?(?P<day>today|tomorrow))?$", re.IGNORECASE)
_DONE = re.compile(r"^(?:complete|finish|mark) (?P<kind>task|reminder) (?:#|number )?"
                   rf"(?P<id>\d{{1,18}}|{'|'.join(_NUMBERS)})(?: (?:as )?done)?$", re.IGNORECASE)


def _today() -> datetime:
    return datetime.now().astimezone()


def _day(value: str, now: datetime) -> date:
    value = value.casefold()
    if value == "today":
        return now.date()
    if value == "tomorrow":
        return now.date() + timedelta(days=1)
    return date.fromisoformat(value)


def _integer(value: str) -> int:
    if value in {"a", "an"}:
        return 1
    return _NUMBERS[value] if value in _NUMBERS else int(value)


def _absolute_time(match: re.Match[str], now: datetime) -> datetime:
    hour = _integer(match["hour"].casefold())
    minute = int(match["minute"] or 0)
    if match["ampm"]:
        if not 1 <= hour <= 12:
            raise ValueError("Out of range")
        hour = hour % 12 + (12 if match["ampm"][0].casefold() == "p" else 0)
    naive = datetime.combine(_day(match["day"], now), time(hour, minute))
    local = naive.astimezone()
    if datetime.fromtimestamp(local.timestamp()) != naive:
        raise ValueError("Local clock change")
    return local


def _save_reminder(store: MemoryStore, title: str, when: datetime, now: datetime) -> str:
    if when <= now:
        return "That reminder time has already passed. Choose a future time."
    item = store.create_reminder(title.strip(), when)
    return f"Reminder set for {when:%a %d %b at %H:%M}. {title.strip()} (reminder {item})."


def _show_work(store: MemoryStore, kind: str, scope: str) -> str:
    target = _day(scope, _today()).isoformat() if scope else None
    rows = []
    if kind == "tasks":
        for task in store.list_tasks():
            if target and not (task.due_on and (task.due_on <= target if scope == "today" else task.due_on == target)):
                continue
            due = f" (due {task.due_on})" if task.due_on else ""
            rows.append(f"Task {task.id}. {task.title}{due}")
    else:
        for reminder in store.list_reminders():
            when = datetime.fromisoformat(reminder.remind_at).astimezone()
            if target and when.date().isoformat() != target:
                continue
            rows.append(f"Reminder {reminder.id}. {when:%a %d %b %H:%M}. {reminder.title}")
    if not rows:
        return f"No open {kind}{' for ' + scope if scope else ''}."
    more = len(rows) - 8
    suffix = f"\nOpen the Tasks tab for {more} more." if more > 0 else ""
    return "\n".join(rows[:8]) + suffix


def run_work_command(text: str, store: MemoryStore) -> str | None:
    if match := _LIST.fullmatch(text):
        return _show_work(store, match["kind"].casefold(), (match["day"] or "").casefold())
    if match := _DONE.fullmatch(text):
        kind, item = match["kind"].casefold(), _integer(match["id"].casefold())
        complete = store.complete_task if kind == "task" else store.complete_reminder
        return f"Completed {kind} {item}." if complete(item) else f"No open {kind} {item}."
    if match := _ADD_TASK.fullmatch(text):
        title = match["title"] or match["item"]
        if due := _TASK_DUE.fullmatch(title):
            try:
                day = _day(due["day"], _today()).isoformat()
            except ValueError:
                return "Choose a valid due date in YYYY-MM-DD format."
            store.create_task(due["title"], day)
            return f"Added to your tasks: {due['title']} (due {day})."
        store.create_task(title)
        return f"Added to your tasks: {title}."
    for pattern in _ABSOLUTE:
        if match := pattern.fullmatch(text):
            now = _today()
            try:
                when = _absolute_time(match, now)
            except ValueError:
                return "Choose a valid date and time, such as tomorrow at 9 AM."
            return _save_reminder(store, match["title"], when, now)
    for pattern in _RELATIVE:
        if match := pattern.fullmatch(text):
            amount = _integer(match["amount"].casefold())
            unit = match["unit"][0].casefold()
            now = _today()
            try:
                delta = timedelta(seconds=amount * {"s": 1, "m": 60, "h": 3600}[unit])
                when = (now.astimezone(timezone.utc) + delta).astimezone()
            except OverflowError:
                return "That duration is too long."
            return _save_reminder(store, match.groupdict().get("title") or "Timer finished", when, now)
    if re.match(r"^(?:set|start) (?:a )?timer\b", text, re.IGNORECASE):
        return "Give the timer a duration, such as five seconds or 10 minutes."
    if re.match(r"^remind me(?:$| (?:to|in|on|today|tomorrow)\b)", text, re.IGNORECASE):
        return "When should I remind you? Try “remind me to stretch tomorrow at 9 AM.”"
    return None
