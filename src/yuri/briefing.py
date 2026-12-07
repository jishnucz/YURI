"""Build a truthful, local-only daily briefing for YURI."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime

from yuri.integrations.google import GoogleDailyUpdates, GoogleIntegrationError, GoogleServices
from yuri.memory.store import MemoryStore, Reminder
from yuri.monitor import delivery_notice, delivery_source


@dataclass(frozen=True)
class DailyBriefing:
    text: str
    due_reminders: tuple[Reminder, ...]
    spoken: str = ""  # short version read aloud; empty means read `text`


def build_daily_briefing(
    store: MemoryStore,
    now: datetime | None = None,
    google_services: GoogleServices | None = None,
    google_error: str | None = None,
    user_name: str = "",
) -> DailyBriefing:
    local_now = (now or datetime.now().astimezone()).astimezone()
    today = local_now.date()
    greeting = (
        "Good morning"
        if local_now.hour < 12
        else "Good afternoon"
        if local_now.hour < 17
        else "Good evening"
    )
    date_text = today.strftime("%A, %B %d, %Y").replace(" 0", " ")
    if user_name:
        greeting += f", {user_name}"
    lines = [f"{greeting}. Today is {date_text}."]

    tasks = store.list_tasks()
    spoken_counts = [
        f"{count} {noun}{'s' if count != 1 else ''}"
        for count, noun in (
            (len(tasks), "open task"),
            (len(store.reminders_through_today(local_now)), "reminder"),
        )
        if count
    ]
    overdue_tasks = [task for task in tasks if task.due_on and task.due_on < today.isoformat()]
    today_tasks = [task for task in tasks if task.due_on == today.isoformat()]
    other_tasks = len(tasks) - len(overdue_tasks) - len(today_tasks)
    if not tasks:
        lines.append("You have no open local tasks.")
    else:
        lines.append(
            f"You have {len(tasks)} open task"
            f"{'s' if len(tasks) != 1 else ''}."
        )
        for label, grouped_tasks in (
            ("Overdue", overdue_tasks),
            ("Due today", today_tasks),
        ):
            if grouped_tasks:
                details = "; ".join(task.title for task in grouped_tasks[:5])
                remaining = len(grouped_tasks) - 5
                if remaining > 0:
                    details += f"; and {remaining} more"
                lines.append(f"{label}: {details}.")
        if other_tasks:
            lines.append(
                f"{other_tasks} other task"
                f"{'s are' if other_tasks != 1 else ' is'} scheduled later "
                "or have no due date."
            )

    reminders = store.reminders_through_today(local_now)
    if not reminders:
        lines.append("You have no local reminders today.")
    else:
        lines.append(
            f"You have {len(reminders)} outstanding local reminder"
            f"{'s' if len(reminders) != 1 else ''} due today or overdue."
        )
        for reminder in reminders[:5]:
            due_text = _reminder_due_text(reminder, local_now)
            lines.append(f"{due_text}: {reminder.title}.")
        remaining = len(reminders) - 5
        if remaining > 0:
            lines.append(f"And {remaining} more outstanding reminders.")

    if google_error:
        lines.append(
            "Google Mail and Calendar updates are unavailable right now. "
            "Check the YURI log for details."
        )
    elif google_services is None:
        lines.append("Email and Calendar are not connected yet.")
    else:
        try:
            updates = google_services.todays_updates(local_now)
        except GoogleIntegrationError as exc:
            logging.warning("Google daily briefing unavailable: %s", exc)
            lines.append(
                "Google Mail and Calendar updates are unavailable right now. "
                "Check the YURI log for details."
            )
        else:
            if updates.order_message_ids:
                dismissed = store.dismissed_delivery_keys()
                source = delivery_source(google_services)
                updates = replace(updates, order_emails=tuple(
                    summary for message_id, summary in zip(updates.order_message_ids, updates.order_emails, strict=True)
                    if not delivery_notice(message_id, summary, source).keys & dismissed
                ))
            lines.extend(_google_briefing_lines(updates))
            for count, noun in (
                (len(updates.calendar_events), "calendar event"),
                (len(updates.unread_emails), "unread email"),
                (len(updates.order_emails), "delivery update"),
            ):
                if count:
                    spoken_counts.append(f"{count} {noun}{'s' if count != 1 else ''}")

    due_reminders = tuple(
        reminder
        for reminder in store.due_reminders(local_now, limit=1000)
        if reminder.repeat is None
    )
    if spoken_counts:
        summary = ", ".join(spoken_counts[:-1]) + (" and " if len(spoken_counts) > 1 else "")
        spoken = f"{lines[0]} You have {summary}{spoken_counts[-1]}. The details are on screen."
    else:
        spoken = f"{lines[0]} Nothing needs your attention right now."
    return DailyBriefing("\n".join(lines), due_reminders, spoken)


def _google_briefing_lines(updates: GoogleDailyUpdates) -> list[str]:
    lines = ["Google Mail and Calendar are connected."]
    if updates.calendar_events:
        lines.append("Today's calendar: " + "; ".join(updates.calendar_events) + ".")
    else:
        lines.append("No calendar events are scheduled for today.")
    if updates.unread_emails:
        lines.append(
            f"You have {len(updates.unread_emails)} unread email"
            f"{'s' if len(updates.unread_emails) != 1 else ''} today: "
            + "; ".join(updates.unread_emails)
            + "."
        )
    else:
        lines.append("No unread emails were found today.")
    if updates.order_emails:
        lines.append(
            "Order or delivery updates: " + "; ".join(updates.order_emails) + "."
        )
    else:
        lines.append("No order or delivery emails were found today.")
    return lines


def _reminder_due_text(reminder: Reminder, now: datetime) -> str:
    remind_at = datetime.fromisoformat(reminder.remind_at).astimezone(now.tzinfo)
    if remind_at.date() < now.date():
        return f"Overdue since {remind_at:%B %d at %I:%M %p}".replace(" 0", " ")
    return f"Today at {remind_at:%I:%M %p}".replace(" 0", " ")
