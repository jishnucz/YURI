"""Local SQLite snapshots and plain-text conversation exports."""

from collections.abc import Callable
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
import time

from yuri.memory.store import MemoryStore


_CORE_COLUMNS = {
    "conversations": {"id", "title", "created_at"},
    "messages": {"id", "conversation_id", "role", "content", "created_at"},
    "memories": {"id", "content", "created_at"},
}
_WORK_COLUMNS = {
    "tasks": {"id", "title", "due_on", "created_at", "completed_at"},
    "reminders": {"id", "title", "remind_at", "created_at", "notified_at", "completed_at"},
    "reminder_schedules": {"reminder_id", "pattern", "local_time"},
    "dismissed_deliveries": {"notice_key"},
}


def _save_new(destination: Path, write: Callable[[Path], None]) -> None:
    if os.path.lexists(destination):
        raise FileExistsError("Choose a new filename. The existing file was kept.")
    with NamedTemporaryFile(dir=destination.parent, prefix=".yuri-data-", delete=False) as file:
        temporary = Path(file.name)
    try:
        write(temporary)
        with temporary.open("rb+") as file:
            os.fsync(file.fileno())
        try:
            # Windows rename and POSIX link both publish without replacing a file.
            if os.name == "nt":
                temporary.rename(destination)
            else:
                os.link(temporary, destination)
        except FileExistsError:
            raise FileExistsError("Choose a new filename. The existing file was kept.") from None
    finally:
        temporary.unlink(missing_ok=True)


def _validate_database(connection: sqlite3.Connection) -> None:
    schema = dict(connection.execute("SELECT name, type FROM sqlite_schema"))
    if any(kind in {"trigger", "view"} for kind in schema.values()):
        raise ValueError("Choose a YURI backup or a copy of a YURI database.")
    known_tables = _CORE_COLUMNS | {name: columns for name, columns in _WORK_COLUMNS.items() if name in schema}
    for table, expected in known_tables.items():
        if schema.get(table) != "table":
            raise ValueError("This file is missing expected YURI data tables.")
        columns = {row[1] for row in connection.execute("SELECT * FROM pragma_table_info(?)", (table,))}
        if not expected <= columns:
            raise ValueError("This file does not have the expected YURI database format.")
    if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
        raise ValueError("This YURI database did not pass SQLite's integrity check.")


def copy_database(source: Path, destination: Path) -> None:
    """Snapshot a live YURI database or restore a backup into a fresh file."""
    if not source.is_file():
        raise FileNotFoundError("The source YURI database was not found.")
    if any(os.path.lexists(str(destination) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise FileExistsError("This filename has existing SQLite files. Choose a different name.")

    def write(path: Path) -> None:
        source_uri = source.resolve().as_uri() + "?mode=ro"
        deadline = time.monotonic() + 8

        def wait_for_source(status: int, _remaining: int, _total: int) -> None:
            if status in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} and time.monotonic() >= deadline:
                raise TimeoutError("The database is busy. Wait a moment and try again.")

        try:
            with closing(sqlite3.connect(source_uri, uri=True, timeout=2)) as original, closing(
                sqlite3.connect(path),
            ) as snapshot:
                original.execute("PRAGMA trusted_schema = OFF")
                original.backup(snapshot, pages=128, progress=wait_for_source)
                snapshot.execute("PRAGMA trusted_schema = OFF")
                _validate_database(snapshot)
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT}:
                raise ValueError("This file is damaged or cannot be read as a SQLite database.") from None
            raise

    _save_new(destination, write)


def export_conversation(store: MemoryStore, conversation_id: int, destination: Path) -> None:
    """Write only the selected conversation, in its original message order."""
    messages = store.conversation_messages(conversation_id)
    if not messages:
        raise ValueError("This conversation has no messages to export.")

    def write(path: Path) -> None:
        with path.open("w", encoding="utf-8") as file:
            file.write(f"YURI conversation {conversation_id}\n")
            for message in messages:
                speaker = "You" if message.role == "user" else "YURI"
                file.write(f"\n{speaker}\n{message.content}\n")

    _save_new(destination, write)
