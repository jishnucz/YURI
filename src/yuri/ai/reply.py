"""Cancellation and desktop callbacks for one assistant turn."""

from collections.abc import Callable
from threading import Event, Lock
from typing import Any


class ReplyCancelled(Exception):
    """The user stopped the active response."""


class ReplyControl:
    def __init__(
        self,
        status: Callable[[str], None] = lambda _text: None,
        activity: Callable[[str], None] = lambda _text: None,
        approve: Callable[[str, str], bool] = lambda _path, _diff: False,
    ) -> None:
        self.cancelled = Event()
        self.project_used = Event()
        self.changed_files: list[str] = []
        self.source = ""
        self.hermes_stop: str | None = None
        self.status = status
        self.activity = activity
        self.approve = approve
        self._commit_lock = Lock()

    def check(self) -> None:
        if self.cancelled.is_set():
            raise ReplyCancelled()

    def cancel(self) -> None:
        with self._commit_lock:
            self.cancelled.set()

    def commit(self, action: Callable[[], Any]) -> None:
        with self._commit_lock:
            self.check()
            action()
