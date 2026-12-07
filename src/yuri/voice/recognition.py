"""The result of a local wake-phrase attempt, before command dispatch."""

from dataclasses import dataclass


@dataclass(frozen=True)
class WakePreview:
    matched: bool
    transcript: str = ""
    command: str = ""
