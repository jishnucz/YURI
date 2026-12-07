"""Cached internet reachability check (laptops often boot before Wi-Fi connects)."""

from __future__ import annotations

import socket
import time

_PROBE = ("ollama.com", 443)  # the host cloud models need, so "online" means usable
_cache: tuple[float, bool] = (float("-inf"), False)


def is_online(max_age: float = 30.0) -> bool:
    global _cache
    checked_at, online = _cache
    if time.monotonic() - checked_at < max_age:
        return online
    try:
        with socket.create_connection(_PROBE, timeout=2):
            online = True
    except OSError:
        online = False
    _cache = (time.monotonic(), online)
    return online
