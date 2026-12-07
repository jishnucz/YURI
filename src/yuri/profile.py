"""What YURI knows about you (name, city), kept in %LOCALAPPDATA%\\Yuri\\profile.json."""

from __future__ import annotations

import json
import os
from pathlib import Path


def _path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Yuri" / "profile.json"


def _load() -> dict[str, str]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(key: str, value: str) -> str:
    cleaned = " ".join(value.strip(" .!?").split())[:40].title()
    if not cleaned:
        raise ValueError(f"{key.title()} cannot be empty.")
    data = _load()
    data[key] = cleaned
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return cleaned


def user_name() -> str:
    return os.environ.get("YURI_USER_NAME", "").strip() or str(_load().get("name", "")).strip()


def set_user_name(name: str) -> str:
    return _save("name", name)


def user_city() -> str:
    return os.environ.get("YURI_WEATHER_LOCATION", "").strip() or str(_load().get("city", "")).strip()


def set_user_city(city: str) -> str:
    return _save("city", city)
