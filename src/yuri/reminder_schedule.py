"""Calendar rules for reminders that recur at a local wall-clock time."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def local_wall_time(day: date, clock: time) -> datetime | None:
    naive = datetime.combine(day, clock)
    local = naive.astimezone()
    # A clock-change gap has no corresponding local instant.
    return local if datetime.fromtimestamp(local.timestamp()) == naive else None


@dataclass(frozen=True)
class ReminderSchedule:
    pattern: str
    clock: time

    def __post_init__(self) -> None:
        if self.pattern not in ("day", "weekday", *WEEKDAYS) or self.clock.tzinfo is not None:
            raise ValueError("Choose a daily, weekday, or weekly schedule at a local time.")

    @property
    def label(self) -> str:
        return f"Every {self.pattern.title() if self.pattern in WEEKDAYS else self.pattern} at {self.clock:%H:%M}"

    def runs_on(self, day: date) -> bool:
        return (
            self.pattern == "day"
            or (self.pattern == "weekday" and day.weekday() < 5)
            or self.pattern == WEEKDAYS[day.weekday()]
        )

    def occurrence_on(self, day: date) -> datetime | None:
        return local_wall_time(day, self.clock) if self.runs_on(day) else None

    def next_after(self, now: datetime) -> datetime:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Schedule time must include a timezone.")
        local_day = now.astimezone().date()
        # A weekly schedule can meet one skipped clock time at a DST boundary.
        for offset in range(15):
            day = local_day + timedelta(days=offset)
            candidate = self.occurrence_on(day)
            if candidate is not None and candidate > now:
                return candidate
        raise ValueError("Could not find the next local occurrence.")
