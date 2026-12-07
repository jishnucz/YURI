"""SQLite persistence for conversations and user-selected memories."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path

from yuri.reminder_schedule import ReminderSchedule


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Message:
    role: str
    content: str


@dataclass(frozen=True)
class Conversation:
    id: int
    title: str
    preview: str
    created_at: str


@dataclass(frozen=True)
class Memory:
    id: int
    content: str
    created_at: str


@dataclass(frozen=True)
class Task:
    id: int
    title: str
    due_on: str | None
    created_at: str
    completed_at: str | None


@dataclass(frozen=True)
class Reminder:
    id: int
    title: str
    remind_at: str
    created_at: str
    notified_at: str | None
    completed_at: str | None
    repeat: ReminderSchedule | None = None


_REMINDER_ROWS = """
    SELECT r.id, r.title, r.remind_at, r.created_at, r.notified_at, r.completed_at,
           schedule.pattern, schedule.local_time
    FROM reminders r
    LEFT JOIN reminder_schedules schedule ON schedule.reminder_id = r.id
"""


def _read_reminder(row: sqlite3.Row) -> Reminder:
    repeat = None
    if row["pattern"] is not None:
        repeat = ReminderSchedule(row["pattern"], time.fromisoformat(row["local_time"]))
    return Reminder(row["id"], row["title"], row["remind_at"], row["created_at"],
                    row["notified_at"], row["completed_at"], repeat)


def _reminder_timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Reminder time must include a timezone.")
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


class MemoryStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id INTEGER NOT NULL REFERENCES conversations(id),
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_conversation_id_id
                    ON messages(conversation_id, id);
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    due_on TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    remind_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    notified_at TEXT,
                    completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS reminders_pending_due
                    ON reminders(completed_at, notified_at, remind_at);
                CREATE TABLE IF NOT EXISTS reminder_schedules (
                    reminder_id INTEGER PRIMARY KEY REFERENCES reminders(id),
                    pattern TEXT NOT NULL,
                    local_time TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dismissed_deliveries (
                    notice_key TEXT PRIMARY KEY
                );
                """
            )

    def dismissed_delivery_keys(self) -> set[str]:
        with self._connection() as connection:
            return {row[0] for row in connection.execute("SELECT notice_key FROM dismissed_deliveries")}

    def dismiss_delivery(self, notice_keys: Iterable[str]) -> None:
        with self._connection() as connection:
            connection.executemany("INSERT OR IGNORE INTO dismissed_deliveries VALUES (?)",
                                   ((key,) for key in notice_keys))

    def create_task(self, title: str, due_on: str | None = None) -> int:
        normalized = title.strip()
        if not normalized:
            raise ValueError("Task title cannot be empty.")
        if due_on is not None:
            try:
                parsed_date = date.fromisoformat(due_on)
            except ValueError as exc:
                raise ValueError("Task due date must use YYYY-MM-DD format.") from exc
            if parsed_date.isoformat() != due_on:
                raise ValueError("Task due date must use YYYY-MM-DD format.")
            due_on = parsed_date.isoformat()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO tasks (title, due_on, created_at)
                VALUES (?, ?, ?)
                """,
                (normalized, due_on, _utc_now()),
            )
            return int(cursor.lastrowid)

    def list_tasks(self, include_completed: bool = False) -> list[Task]:
        query = """
            SELECT id, title, due_on, created_at, completed_at
            FROM tasks
        """
        if not include_completed:
            query += " WHERE completed_at IS NULL"
        query += " ORDER BY due_on IS NULL, due_on, id"
        with self._connection() as connection:
            rows = connection.execute(query).fetchall()
        return [
            Task(
                id=int(row["id"]),
                title=row["title"],
                due_on=row["due_on"],
                created_at=row["created_at"],
                completed_at=row["completed_at"],
            )
            for row in rows
        ]

    def complete_task(self, task_id: int) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE tasks SET completed_at = ?
                WHERE id = ? AND completed_at IS NULL
                """,
                (_utc_now(), task_id),
            )
            return cursor.rowcount > 0

    def create_reminder(self, title: str, remind_at: datetime, *, repeat: ReminderSchedule | None = None) -> int:
        normalized = title.strip()
        if not normalized:
            raise ValueError("Reminder title cannot be empty.")
        stored_time = _reminder_timestamp(remind_at)
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO reminders (title, remind_at, created_at)
                VALUES (?, ?, ?)
                """,
                (normalized, stored_time, _utc_now()),
            )
            reminder_id = int(cursor.lastrowid)
            if repeat is not None:
                connection.execute(
                    "INSERT INTO reminder_schedules (reminder_id, pattern, local_time) VALUES (?, ?, ?)",
                    (reminder_id, repeat.pattern, repeat.clock.isoformat()),
                )
            return reminder_id

    def list_reminders(self, include_completed: bool = False) -> list[Reminder]:
        query = _REMINDER_ROWS
        if not include_completed:
            query += " WHERE completed_at IS NULL"
        query += " ORDER BY remind_at, id"
        with self._connection() as connection:
            rows = connection.execute(query).fetchall()
        return [_read_reminder(row) for row in rows]

    def reminders_through_today(self, now: datetime) -> list[Reminder]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Briefing time must include a timezone.")
        local_now = now.astimezone()
        reminders = self.list_reminders()
        return [
            reminder
            for reminder in reminders
            if datetime.fromisoformat(reminder.remind_at).astimezone().date() <= local_now.date()
        ]

    def due_reminders(
        self, now: datetime | None = None, limit: int = 1
    ) -> list[Reminder]:
        with self._connection() as connection:
            return self._due_rows(connection, now or datetime.now(timezone.utc), limit)

    @staticmethod
    def _due_rows(connection: sqlite3.Connection, now: datetime, limit: int) -> list[Reminder]:
        if limit < 1:
            raise ValueError("Reminder query limit must be at least 1.")
        rows = connection.execute(
            _REMINDER_ROWS + """
                WHERE completed_at IS NULL AND notified_at IS NULL AND remind_at <= ?
                ORDER BY remind_at, id LIMIT ?
            """,
            (_reminder_timestamp(now), limit),
        ).fetchall()
        return [_read_reminder(row) for row in rows]

    def claim_due_reminders(self, now: datetime | None = None, limit: int = 1) -> list[Reminder]:
        """Return each due occurrence to only one poller and rearm repeating reminders."""
        check_time = now or datetime.now(timezone.utc)
        claimed = []
        with self._connection() as connection:
            for item in self._due_rows(connection, check_time, limit):
                next_time, notified_at = item.remind_at, _reminder_timestamp(check_time)
                if item.repeat is not None:
                    next_time = _reminder_timestamp(item.repeat.next_after(check_time))
                    notified_at = None
                cursor = connection.execute(
                    """
                    UPDATE reminders SET remind_at = ?, notified_at = ?
                    WHERE id = ? AND remind_at = ? AND notified_at IS NULL AND completed_at IS NULL
                    """,
                    (next_time, notified_at, item.id, item.remind_at),
                )
                if cursor.rowcount:
                    claimed.append(item)
        return claimed

    def mark_reminders_notified(self, reminders: Iterable[Reminder]) -> int:
        """Acknowledge one-shot occurrences whose due time is still the one announced."""
        notified_at = _utc_now()
        occurrences = [(notified_at, reminder.id, reminder.remind_at) for reminder in reminders]
        if not occurrences:
            return 0
        with self._connection() as connection:
            cursor = connection.executemany(
                """
                UPDATE reminders SET notified_at = ?
                WHERE id = ? AND remind_at = ? AND completed_at IS NULL
                    AND notified_at IS NULL
                    AND id NOT IN (SELECT reminder_id FROM reminder_schedules)
                """,
                occurrences,
            )
            return cursor.rowcount

    def snooze_reminder(self, reminder_id: int, remind_at: datetime) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE reminders SET remind_at = ?, notified_at = NULL
                WHERE id = ? AND completed_at IS NULL
                """,
                (_reminder_timestamp(remind_at), reminder_id),
            )
            return cursor.rowcount > 0

    def complete_reminder(self, reminder_id: int) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE reminders SET completed_at = ?
                WHERE id = ? AND completed_at IS NULL
                """,
                (_utc_now(), reminder_id),
            )
            return cursor.rowcount > 0

    def latest_conversation_id(self) -> int | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id FROM conversations ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return int(row["id"]) if row else None

    def search_conversations(self, query: str = "", limit: int = 100) -> list[Conversation]:
        needle = query.strip()
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT c.id, c.title, c.created_at,
                       (SELECT substr(content, 1, 120) FROM messages
                        WHERE conversation_id = c.id AND role = 'user' ORDER BY id LIMIT 1) AS first_prompt,
                       (SELECT substr(content, max(1, instr(lower(content), lower(?)) - 32), 124)
                        FROM messages WHERE conversation_id = c.id AND content LIKE ? ESCAPE '\\'
                        ORDER BY id DESC LIMIT 1) AS preview
                FROM conversations c
                WHERE ? = '' OR c.title LIKE ? ESCAPE '\\' OR EXISTS (
                    SELECT 1 FROM messages WHERE conversation_id = c.id AND content LIKE ? ESCAPE '\\'
                )
                ORDER BY c.id DESC LIMIT ?
                """,
                (needle, pattern, needle, pattern, pattern, limit),
            ).fetchall()
        return [
            Conversation(
                row["id"],
                row["first_prompt"] or row["title"] if row["title"] == "New conversation" else row["title"],
                row["preview"] or "",
                row["created_at"],
            )
            for row in rows
        ]

    def conversation_messages(self, conversation_id: int) -> list[Message]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id",
                (conversation_id,),
            ).fetchall()
        return [Message(row["role"], row["content"]) for row in rows]

    def create_conversation(self, title: str = "New conversation") -> int:
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO conversations (title, created_at) VALUES (?, ?)",
                (title[:120], _utc_now()),
            )
            return int(cursor.lastrowid)

    def add_message(self, conversation_id: int, role: str, content: str) -> None:
        if role not in {"user", "assistant"}:
            raise ValueError("Message role must be 'user' or 'assistant'.")
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO messages (conversation_id, role, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (conversation_id, role, content, _utc_now()),
            )

    def recent_messages(self, conversation_id: int, limit: int) -> list[Message]:
        if limit <= 0:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT role, content FROM (
                    SELECT id, role, content
                    FROM messages
                    WHERE conversation_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (conversation_id, limit),
            ).fetchall()
        return [Message(role=row["role"], content=row["content"]) for row in rows]

    def remember(self, content: str) -> int:
        normalized = content.strip()
        if not normalized:
            raise ValueError("Memory content cannot be empty.")
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO memories (content, created_at) VALUES (?, ?)",
                (normalized, _utc_now()),
            )
            return int(cursor.lastrowid)

    def list_memories(self) -> list[Memory]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id, content, created_at FROM memories ORDER BY id DESC"
            ).fetchall()
        return [
            Memory(
                id=int(row["id"]),
                content=row["content"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def recent_memories(self, limit: int = 10) -> list[Memory]:
        if limit <= 0:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, content, created_at FROM memories
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            Memory(
                id=int(row["id"]),
                content=row["content"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def search_memories(self, query: str) -> list[Memory]:
        query = query.strip()
        if not query:
            return []
        escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped_query}%"
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, content, created_at FROM memories
                WHERE content LIKE ? ESCAPE '\\'
                ORDER BY id DESC
                """,
                (pattern,),
            ).fetchall()
        return [
            Memory(
                id=int(row["id"]),
                content=row["content"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def delete_memory(self, memory_id: int) -> bool:
        with self._connection() as connection:
            cursor = connection.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            return cursor.rowcount > 0

    def update_memory(self, memory_id: int, content: str) -> bool:
        normalized = content.strip()
        if not normalized:
            raise ValueError("Memory content cannot be empty.")
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE memories SET content = ? WHERE id = ?",
                (normalized, memory_id),
            )
            return cursor.rowcount > 0
