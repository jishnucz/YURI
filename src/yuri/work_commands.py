"""Local task and reminder commands shared by text and speech."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import re

from yuri.memory.store import MemoryStore
from yuri.reminder_schedule import ReminderSchedule, WEEKDAYS, local_wall_time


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
_RECURRING = re.compile(
    rf"^remind me to (?P<title>.+?) every (?P<pattern>day|weekday|{'|'.join(WEEKDAYS)}) at {_CLOCK}$",
    re.IGNORECASE,
)
_ID = rf"(?P<id>\d{{1,18}}|{'|'.join(_NUMBERS)})"
_SNOOZE = re.compile(rf"^snooze reminder (?:#|number )?{_ID} (?:for|in) {_DURATION}$", re.IGNORECASE)
_RELATIVE = (
    re.compile(rf"^remind me (?:to )?(?P<title>.+?) in {_DURATION}$", re.IGNORECASE),
    re.compile(rf"^remind me in {_DURATION} (?:to )?(?P<title>.+)$", re.IGNORECASE),
    re.compile(rf"^(?:set |start )?(?:a )?timer (?:for )?{_DURATION}$", re.IGNORECASE),
)
_ADD_TASK = re.compile(r"^(?:add|create|new) (?:a )?task:? (?:to )?(?P<title>.+)$"
                       r"|^add (?P<item>.+) to my (?:tasks|task list|to-?do list)$", re.IGNORECASE)
_LIST = re.compile(r"^(?:(?:list|show)(?: me)? |what are )?(?:my )?"
                   r"(?P<kind>tasks|reminders)(?: (?:due )?(?P<day>today|tomorrow))?$", re.IGNORECASE)
_DONE = re.compile(rf"^(?:complete|finish|mark) (?P<kind>task|reminder) (?:#|number )?"
                   rf"{_ID}(?: (?:as )?done)?$", re.IGNORECASE)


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


def _clock(match: re.Match[str]) -> time:
    hour = _integer(match["hour"].casefold())
    minute = int(match["minute"] or 0)
    if match["ampm"]:
        if not 1 <= hour <= 12:
            raise ValueError("Out of range")
        hour = hour % 12 + (12 if match["ampm"][0].casefold() == "p" else 0)
    return time(hour, minute)


def _absolute_time(match: re.Match[str], now: datetime) -> datetime:
    local = local_wall_time(_day(match["day"], now), _clock(match))
    if local is None:
        raise ValueError("Local clock change")
    return local


def _after_duration(match: re.Match[str], now: datetime) -> datetime:
    amount = _integer(match["amount"].casefold())
    unit = match["unit"][0].casefold()
    delta = timedelta(seconds=amount * {"s": 1, "m": 60, "h": 3600}[unit])
    return (now.astimezone(timezone.utc) + delta).astimezone()


def _save_reminder(
    store: MemoryStore, title: str, when: datetime, now: datetime, repeat: ReminderSchedule | None = None,
) -> str:
    if when <= now:
        return "That reminder time has already passed. Choose a future time."
    item = store.create_reminder(title.strip(), when, repeat=repeat)
    label = f" {repeat.label}." if repeat is not None else ""
    return f"Reminder set for {when:%a %d %b at %H:%M}. {title.strip()} (reminder {item}).{label}"


def _show_work(store: MemoryStore, kind: str, scope: str) -> str:
    target = _day(scope, _today()) if scope else None
    rows = []
    if kind == "tasks":
        for task in store.list_tasks():
            if target is not None:
                due_day = date.fromisoformat(task.due_on) if task.due_on else None
                if due_day != target and not (scope == "today" and due_day is not None and due_day < target):
                    continue
            due = f" (due {task.due_on})" if task.due_on else ""
            rows.append(f"Task {task.id}. {task.title}{due}")
    else:
        scheduled = []
        for reminder in store.list_reminders():
            when = datetime.fromisoformat(reminder.remind_at).astimezone()
            if target is not None and when.date() != target:
                if when.date() > target or reminder.repeat is None:
                    continue
                when = reminder.repeat.occurrence_on(target)
                if when is None:
                    continue
            label = f" ({reminder.repeat.label})" if reminder.repeat is not None else ""
            scheduled.append((when, reminder.id, f"Reminder {reminder.id}. {when:%a %d %b %H:%M}. {reminder.title}{label}"))
        rows = [rendered for _, _, rendered in sorted(scheduled)]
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
    if match := _SNOOZE.fullmatch(text):
        item = _integer(match["id"].casefold())
        now = _today()
        try:
            when = _after_duration(match, now)
        except OverflowError:
            return "That duration is too long."
        if when <= now:
            return "Choose a snooze duration greater than zero."
        if store.snooze_reminder(item, when):
            return f"Snoozed reminder {item} until {when:%a %d %b at %H:%M}."
        return f"No open reminder {item}."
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
    if match := _RECURRING.fullmatch(text):
        now = _today()
        try:
            repeat = ReminderSchedule(match["pattern"].casefold(), _clock(match))
            when = repeat.next_after(now)
        except ValueError:
            return "Choose a valid local time, such as every weekday at 9 AM."
        return _save_reminder(store, match["title"], when, now, repeat)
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
            now = _today()
            try:
                when = _after_duration(match, now)
            except OverflowError:
                return "That duration is too long."
            return _save_reminder(store, match.groupdict().get("title") or "Timer finished", when, now)
    if re.match(r"^(?:set|start) (?:a )?timer\b", text, re.IGNORECASE):
        return "Give the timer a duration, such as five seconds or 10 minutes."
    if re.match(r"^snooze reminder\b", text, re.IGNORECASE):
        return "Give the reminder ID and a duration, such as “snooze reminder 2 for 10 minutes.”"
    if re.match(r"^remind me(?:$| (?:to|in|on|today|tomorrow)\b)", text, re.IGNORECASE):
        return "When should I remind you? Try “remind me to stretch tomorrow at 9 AM.”"
    return None
