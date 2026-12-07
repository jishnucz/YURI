"""JARVIS-style built-in commands that YURI runs directly, before asking the LLM."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import re
import sys
import time
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, quote_plus
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from yuri import network
from yuri.integrations.google import (
    PACKAGE_QUERY,
    CalendarEvent,
    GoogleIntegrationError,
)
from yuri.integrations.quick import load_services
from yuri.memory.store import MemoryStore
from yuri.work_commands import run_work_command
from yuri.profile import set_user_city, set_user_name, user_city, user_name

# Only these launch targets are allowed, so a misheard phrase can never run arbitrary programs.
APPS = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "file explorer": "explorer.exe",
    "explorer": "explorer.exe",
    "files": "explorer.exe",
    "task manager": "taskmgr.exe",
    "settings": "ms-settings:",
    "camera": "microsoft.windows.camera:",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "word": "winword.exe",
    "excel": "excel.exe",
    "powerpoint": "powerpnt.exe",
    "spotify": "spotify:",
    "downloads": "shell:Downloads",
    "documents": "shell:Personal",
    "desktop": "shell:Desktop",
    "pictures": "shell:My Pictures",
    "music": "shell:My Music",
    "videos": "shell:My Video",
    "screenshots": "shell:My Pictures\\Screenshots",
}
SITES = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "google calendar": "https://calendar.google.com",
    "google drive": "https://drive.google.com",
    "drive": "https://drive.google.com",
    "maps": "https://www.google.com/maps",
    "github": "https://github.com",
    "whatsapp": "https://web.whatsapp.com",
    "instagram": "https://www.instagram.com",
    "linkedin": "https://www.linkedin.com",
    "netflix": "https://www.netflix.com",
    "amazon": "https://www.amazon.in",
    "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai",
}
HELP_TEXT = (
    "Built-in commands: 'status report', 'internet status', 'what time is it', "
    "'weather', 'news', 'wikipedia <topic>', 'check github', "
    "'open Hermes', 'open <app, folder or site>', 'search for <topic>', 'play <song> on YouTube', "
    "'volume up / down', 'mute', 'take a screenshot', 'lock the computer', "
    "'show my tasks', 'add task <title> due tomorrow', 'complete task <id>', "
    "'show my reminders', 'remind me to <thing> every weekday at 9 AM', 'snooze reminder <id> for 10 minutes', "
    "'remind me to <thing> tomorrow at 9 AM', 'remind me in 10 minutes to <thing>', "
    "'set a timer for 5 minutes', 'remember that <fact>', 'what do you remember', "
    "'check my email', 'my calendar', 'calendar tomorrow', 'next meeting', "
    "'join meeting', 'any packages', and 'daily briefing'."
)

_PREFIX = re.compile(
    r"^(?:(?:hey |ok |okay )?yuri\b[,!.]?\s*|please\s+|can you\s+|could you\s+|would you\s+|tell me\s+)",
    re.IGNORECASE,
)
_last_cpu_sample: tuple[int, int] | None = None


def _clean(text: str) -> str:
    text = text.strip().rstrip(" .!?")
    for _ in range(3):
        text = _PREFIX.sub("", text).strip()
    return re.sub(r"\s+please$", "", text, flags=re.IGNORECASE).strip()


# --- Windows system readings (ctypes, no extra dependencies) -------------------


def _cpu_times() -> tuple[int, int]:
    idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
    ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    )
    return idle.value, kernel.value + user.value  # kernel time already includes idle


def cpu_percent() -> float | None:
    global _last_cpu_sample
    if sys.platform != "win32":
        return None
    if _last_cpu_sample is None:
        _last_cpu_sample = _cpu_times()
        time.sleep(0.15)
    idle0, total0 = _last_cpu_sample
    idle1, total1 = _cpu_times()
    _last_cpu_sample = (idle1, total1)
    total = total1 - total0
    return 0.0 if total <= 0 else max(0.0, min(100.0, 100.0 * (1 - (idle1 - idle0) / total)))


def memory_percent() -> float | None:
    if sys.platform != "win32":
        return None

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            *[(name, ctypes.c_ulonglong) for name in (
                "total_phys", "avail_phys", "total_page", "avail_page",
                "total_virtual", "avail_virtual", "avail_extended",
            )],
        ]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return float(status.dwMemoryLoad)


def battery() -> tuple[int, bool] | None:
    """Return (percent, plugged_in), or None on desktops without a battery."""
    if sys.platform != "win32":
        return None

    class PowerStatus(ctypes.Structure):
        _fields_ = [
            ("ac_line", ctypes.c_byte),
            ("flag", ctypes.c_byte),
            ("percent", ctypes.c_byte),
            ("saver", ctypes.c_byte),
            ("life", ctypes.c_ulong),
            ("full_life", ctypes.c_ulong),
        ]

    status = PowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return None
    percent = status.percent & 0xFF
    if percent == 255 or status.flag & 0x80:  # 255 = unknown, 0x80 = no system battery
        return None
    return percent, status.ac_line == 1


def status_report() -> str:
    parts = []
    cpu, mem, power = cpu_percent(), memory_percent(), battery()
    if cpu is not None:
        parts.append(f"CPU load is at {cpu:.0f} percent")
    if mem is not None:
        parts.append(f"memory usage at {mem:.0f} percent")
    if power is not None:
        percent, plugged = power
        parts.append(f"battery at {percent} percent{' and charging' if plugged else ''}")
    if not parts:
        return "System telemetry is only available on Windows."
    verdict = "All systems nominal." if (cpu or 0) < 85 and (mem or 0) < 90 else "Running hot."
    sentence = ", ".join(parts)
    return f"{verdict} {sentence[0].upper()}{sentence[1:]}."


def _press_key(virtual_key: int, times: int = 1) -> None:
    for _ in range(times):
        ctypes.windll.user32.keybd_event(virtual_key, 0, 0, 0)
        ctypes.windll.user32.keybd_event(virtual_key, 0, 2, 0)  # 2 = KEYEVENTF_KEYUP


# --- Connected services --------------------------------------------------------


_OFFLINE = "We're offline at the moment, so I can't reach that service."


def _get(url: str, headers: dict[str, str] | None = None) -> bytes:
    request = Request(url, headers={"User-Agent": "curl/8", **(headers or {})})
    with urlopen(request, timeout=6) as response:
        return response.read()


def internet_status() -> str:
    if not network.is_online(max_age=0):
        return "No internet connection. I'm running on the local model and offline commands."
    started = time.perf_counter()
    network.is_online(max_age=0)
    latency = (time.perf_counter() - started) * 1000
    return f"We're online. Round trip to the cloud is about {latency:.0f} milliseconds."


# WMO weather codes used by Open-Meteo, grouped into plain words.
_WEATHER_CODES = {
    0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "foggy", 48: "foggy",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
    65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow",
    75: "heavy snow", 80: "rain showers", 81: "rain showers", 82: "violent rain showers",
    95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail",
}


def _weather_place() -> tuple[str, float, float]:
    """(name, latitude, longitude) for your saved city, else from this connection's IP."""
    city = user_city()
    if city:
        results = json.loads(_get(
            "https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + quote(city)
        )).get("results") or []
        if not results:
            raise LookupError(city)
        place = results[0]
        return place["name"], float(place["latitude"]), float(place["longitude"])
    # IP location is the provider's hub, often the wrong town: "I live in <city>" fixes it.
    place = json.loads(_get("https://get.geojs.io/v1/ip/geo.json"))
    return place.get("city") or "your area", float(place["latitude"]), float(place["longitude"])


def weather_now() -> dict[str, Any]:
    """Current conditions as numbers, for the dashboard. Raises LookupError / OSError / ValueError."""
    # Open-Meteo: free, no API key. (wttr.in was used before but goes down regularly.)
    name, latitude, longitude = _weather_place()
    current = json.loads(_get(
        "https://api.open-meteo.com/v1/forecast?timezone=auto"
        f"&latitude={latitude}&longitude={longitude}"
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
    ))["current"]
    return {
        "place": name,
        "temp": round(current["temperature_2m"]),
        "feels": round(current["apparent_temperature"]),
        "humidity": round(current["relative_humidity_2m"]),
        "wind": round(current["wind_speed_10m"]),
        "sky": _WEATHER_CODES.get(int(current.get("weather_code", -1)), "mixed conditions"),
    }


def weather() -> str:
    try:
        w = weather_now()
    except LookupError:
        return "I couldn't find that place. Say 'I live in' and your city."
    except (URLError, TimeoutError, OSError, ValueError, KeyError):
        return "I couldn't reach the weather service. Check the internet connection."
    return (
        f"In {w['place']} it's {w['temp']} degrees and {w['sky']}, feels like {w['feels']}, "
        f"humidity {w['humidity']} percent, wind {w['wind']} kilometres an hour."
    )


def news() -> str:
    # BBC's public RSS feed; set YURI_NEWS_FEED to any other RSS URL (e.g. an India feed).
    url = os.environ.get("YURI_NEWS_FEED", "https://feeds.bbci.co.uk/news/world/rss.xml")
    try:
        feed = ElementTree.fromstring(_get(url))
    except HTTPError:
        return "The news service is busy right now. Try again in a minute."
    except (URLError, TimeoutError, OSError):
        return _OFFLINE
    except ElementTree.ParseError:
        return "The news feed returned something I couldn't read."
    titles = [
        (item.findtext("title") or "").rsplit(" - ", 1)[0]
        for item in feed.iter("item")
    ][:5]
    if not titles:
        return "No headlines are available right now."
    return "Top headlines. " + " ... ".join(titles) + "."


def wikipedia(topic: str) -> str:
    url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(topic.strip().replace(" ", "_"))
    try:
        data = json.loads(_get(url))
    except HTTPError as exc:
        if exc.code == 404:
            return f"Wikipedia has no article called {topic}."
        return _OFFLINE
    except (URLError, TimeoutError, OSError, ValueError):
        return _OFFLINE
    extract = str(data.get("extract") or "").strip()
    if not extract:
        return f"Wikipedia has no summary for {topic}."
    sentences = re.split(r"(?<=[.!?])\s+", extract)
    return " ".join(sentences[:3])


def github_summary() -> str:
    token = os.environ.get("YURI_GITHUB_TOKEN", "").strip()
    if not token:
        return (
            "GitHub isn't linked. Create a personal access token with the notifications "
            "scope and set it as the YURI_GITHUB_TOKEN environment variable."
        )
    try:
        items = json.loads(_get(
            "https://api.github.com/notifications?per_page=5",
            {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        ))
    except HTTPError as exc:
        return "GitHub rejected the token." if exc.code in (401, 403) else _OFFLINE
    except (URLError, TimeoutError, OSError, ValueError):
        return _OFFLINE
    if not items:
        return "No unread GitHub notifications."
    titles = [f"{n['repository']['name']}: {n['subject']['title']}" for n in items]
    return f"You have {len(items)}{'+' if len(items) == 5 else ''} GitHub notifications. " + "; ".join(titles) + "."


def _recall(store: MemoryStore) -> str:
    memories = store.recent_memories()
    if not memories:
        return "Nothing saved yet. Say 'remember that' followed by a fact."
    return "Here's what I remember: " + "; ".join(m.content for m in memories) + "."


_NOT_CONNECTED = "Mail and calendar are disconnected. Open Connections to set them up."


def _google() -> Any:
    services = load_services()
    if services is None:
        raise GoogleIntegrationError(_NOT_CONNECTED)
    return services


def _when(event: CalendarEvent, now: datetime) -> str:
    if event.all_day:
        day = "today" if event.start.date() == now.date() else f"{event.start:%A}"
        return f"all day {day}"
    if event.start <= now:
        return "now, in progress"
    day = "" if event.start.date() == now.date() else (
        " tomorrow" if event.start.date() == (now + timedelta(days=1)).date() else f" {event.start:%A}"
    )
    return f"at {event.start:%I:%M %p}{day}".replace(" 0", " ")


def meetings(tomorrow: bool = False) -> str:
    now = datetime.now().astimezone()
    try:
        events = _google().upcoming_events(now, days=2 if tomorrow else 7)
    except GoogleIntegrationError as exc:
        return str(exc) if str(exc) == _NOT_CONNECTED else f"Google is unavailable right now: {exc}"
    if tomorrow:
        day = (now + timedelta(days=1)).date()
        events = [e for e in events if e.start.date() == day]
        if not events:
            return "Nothing on your calendar tomorrow."
        return "Tomorrow: " + "; ".join(f"{e.title} {_when(e, now)}" for e in events) + "."
    if not events:
        return "No meetings in the next seven days. Your calendar is clear."
    first, *rest = events
    text = f"Next up: {first.title}, {_when(first, now)}."
    if rest:
        text += " After that: " + "; ".join(f"{e.title} {_when(e, now)}" for e in rest[:3]) + "."
    return text


def join_meeting() -> str:
    now = datetime.now().astimezone()
    try:
        events = _google().upcoming_events(now - timedelta(hours=2), days=1)
    except GoogleIntegrationError as exc:
        return str(exc) if str(exc) == _NOT_CONNECTED else f"Google is unavailable right now: {exc}"
    # Events already running or starting within 15 minutes, that carry a call link.
    live = [e for e in events if e.link and not e.all_day and e.start <= now + timedelta(minutes=15)]
    if not live:
        return "I don't see a meeting with a call link starting now."
    event = live[-1]  # the most recent start is the one you're due in
    webbrowser.open(event.link)
    return f"Opening the call for {event.title}."


def packages() -> str:
    try:
        items = _google().recent_messages(f"newer_than:10d {PACKAGE_QUERY}", limit=15)
    except GoogleIntegrationError as exc:
        return str(exc) if str(exc) == _NOT_CONNECTED else f"Google is unavailable right now: {exc}"
    from yuri.monitor import track_parcels  # monitor imports skills' neighbours; avoid a cycle

    parcels = track_parcels(summary for _id, summary in items)
    coming = [p for p in parcels if p["status"] != "Delivered"]
    if not parcels:
        return "No shipping or delivery emails in the last ten days."
    if not coming:
        return "Everything you ordered recently has been delivered."
    lines = [f"{p['shop']}{' (' + p['item'] + ')' if p['item'] else ''}: {p['status'].lower()}" for p in coming]
    count = f"{len(coming)} order{'s' if len(coming) != 1 else ''}"
    return f"{count} on the way. " + "; ".join(lines) + "."


def google_summary(want_calendar: bool) -> str:
    try:
        services = load_services()
        if services is None:
            return _NOT_CONNECTED
        updates = services.todays_updates()
    except GoogleIntegrationError as exc:
        return f"Google is unavailable right now: {exc}"
    if want_calendar:
        if not updates.calendar_events:
            return "Your calendar is clear today."
        return "Today's schedule: " + "; ".join(updates.calendar_events) + "."
    if not updates.unread_emails:
        return "No unread email today. Inbox is quiet."
    count = len(updates.unread_emails)
    return (
        f"You have {count} unread email{'s' if count != 1 else ''} today: "
        + "; ".join(updates.unread_emails) + "."
    )


def _briefing(store: MemoryStore) -> str:
    from yuri.briefing import build_daily_briefing  # lazy: briefing imports Google too

    try:
        services = load_services()
        error = None
    except GoogleIntegrationError as exc:
        services, error = None, str(exc)
    return build_daily_briefing(
        store, google_services=services, google_error=error, user_name=user_name()
    ).text


# --- Command table ------------------------------------------------------------


def _open_hermes() -> str:
    if sys.platform != "win32":
        return "YURI can open Hermes Agent from this command on Windows."
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return "Windows didn't provide the location of your local apps."
    launcher = Path(local_app_data) / "hermes" / "bin" / "hermes.exe"
    project_dir = Path(__file__).resolve().parents[2]
    if not (project_dir / "pyproject.toml").is_file():
        project_dir = Path.home()
    try:
        subprocess.Popen([str(launcher)], cwd=project_dir, creationflags=subprocess.CREATE_NEW_CONSOLE)
    except FileNotFoundError:
        return "I couldn't find Hermes Agent in its default Windows install folder."
    except OSError as exc:
        return f"I couldn't open Hermes Agent: {exc}"
    return "Opening Hermes Agent in a terminal window."


def _open_target(name: str) -> str | None:
    key = name.casefold().removeprefix("the ").strip()
    if key in {"hermes", "hermes agent"}:
        return _open_hermes()
    if key in APPS:
        try:
            if APPS[key].startswith("shell:"):
                subprocess.Popen(["explorer.exe", APPS[key]])  # known folders
            else:
                os.startfile(APPS[key])  # type: ignore[attr-defined]  # Windows-only
        except OSError:
            if key in SITES:
                webbrowser.open(SITES[key])
                return f"Opening {name}."
            return f"I couldn't find {name} on this computer."
        return f"Opening {name}."
    if key in SITES:
        webbrowser.open(SITES[key])
        return f"Opening {name}."
    if re.fullmatch(r"[\w-]+(\.[\w-]+)+(/\S*)?", key):
        webbrowser.open(f"https://{key}")
        return f"Opening {key}."
    return None  # unknown target: let the LLM answer


def _screenshot() -> str:
    # Win+PrintScreen saves to Pictures\Screenshots without any extra library.
    ctypes.windll.user32.keybd_event(0x5B, 0, 0, 0)
    _press_key(0x2C)
    ctypes.windll.user32.keybd_event(0x5B, 0, 2, 0)
    return "Screenshot captured. It's in Pictures, Screenshots."


COMMANDS = [
    (r"^(?:help|what can you do|commands|list commands)$", lambda m, s: HELP_TEXT),
    (r"^(?:what(?:'s| is) the )?time(?: is it)?(?: now)?$|^what time is it$",
     lambda m, s: f"It's {datetime.now():%I:%M %p}.".replace(" 0", " ")),
    (r"^(?:what(?:'s| is) )?(?:the |today's )?date(?: today)?$|^what day is (?:it|today)$",
     lambda m, s: f"Today is {datetime.now():%A, %B %d, %Y}.".replace(" 0", " ")),
    (r"^(?:give me a |run a? ?)?(?:system )?(?:status|status report|diagnostics|system check|battery(?: level)?)$",
     lambda m, s: status_report()),
    (r"^(?:what(?:'s| is) the |how(?:'s| is) the )?weather(?: like)?(?: today| outside)?$",
     lambda m, s: weather()),
    (r"^(?:daily |morning )?briefing$|^brief me$", lambda m, s: _briefing(s)),
    (r"^(?:am i online|are we online|internet(?: status)?|network status|"
     r"check (?:the )?(?:internet|network|connection)(?: connection)?)$",
     lambda m, s: internet_status()),
    (r"^(?:the )?(?:latest )?(?:news|headlines)(?: today)?$|^what(?:'s| is) in the news(?: today)?$",
     lambda m, s: news()),
    (r"^(?:search )?(?:wikipedia|wiki)(?: for| about)? (?P<q>.+)$", lambda m, s: wikipedia(m["q"])),
    (r"^(?:check )?(?:my )?github(?: notifications)?$", lambda m, s: github_summary()),
    (r"^(?:take a )?screenshot$|^take a screen ?shot$", lambda m, s: _screenshot()),
    (r"^(?:what do you (?:remember|know)(?: about me)?|my memories|recall)$",
     lambda m, s: _recall(s)),
    (r"^(?:my name is|call me|i am called|you can call me) (?P<n>[a-z][a-z .'-]{0,38})$",
     lambda m, s: f"Nice to meet you, {set_user_name(m['n'])}. I'll remember that."),
    (r"^(?:i live in|my city is|set my (?:city|location) to|i(?:'m| am) (?:from|in)) (?P<c>[a-z][a-z .'-]{1,38})$",
     lambda m, s: f"Got it, I'll use {set_user_city(m['c'])} for the weather."),
    (r"^(?:what(?:'s| is) my name|who am i|do you know my name)$",
     lambda m, s: f"You're {user_name()}." if user_name() else "I don't know yet. Say 'call me' and your name."),
    (r"^remember (?:that )?(?P<t>.+)$",
     lambda m, s: (s.remember(m["t"]), f"Noted. I'll remember that {m['t']}.")[1]),
    (r"^(?:check|read)? ?(?:my )?(?:e-?mails?|mail|inbox)$|^any new e-?mails?$",
     lambda m, s: google_summary(want_calendar=False)),
    (r"^(?:what(?:'s| is) on )?(?:my )?(?:calendar|schedule|agenda) (?:for )?tomorrow$|"
     r"^(?:any |do i have (?:any )?)?meetings tomorrow$",
     lambda m, s: meetings(tomorrow=True)),
    (r"^(?:what(?:'s| is) )?(?:my )?next (?:meeting|event|appointment)$|"
     r"^(?:any |do i have (?:any )?)?(?:upcoming )?meetings(?: today| this week)?$|^upcoming meetings$",
     lambda m, s: meetings()),
    (r"^join (?:the |my )?(?:meeting|call)$", lambda m, s: join_meeting()),
    (r"^(?:any |check |track )?(?:my )?(?:packages?|parcels?|deliver(?:y|ies)|orders?|shipments?)"
     r"(?: coming| status| today| arriving)?$|^where(?:'s| is) my (?:package|parcel|order)$|"
     r"^(?:is|are) (?:any|my) (?:packages?|parcels?|orders?) (?:coming|arriving)(?: today)?$",
     lambda m, s: packages()),
    (r"^(?:what(?:'s| is) on )?(?:my )?(?:calendar|schedule|agenda)(?: today)?$",
     lambda m, s: google_summary(want_calendar=True)),
    (r"^play (?P<q>.+?)(?: on youtube)?$", lambda m, s: (
        webbrowser.open("https://www.youtube.com/results?search_query=" + quote_plus(m["q"])),
        f"Pulling up {m['q']} on YouTube.")[1]),
    (r"^(?:search(?: the web| google)?(?: for)?|google|look up) (?P<q>.+)$", lambda m, s: (
        webbrowser.open("https://www.google.com/search?q=" + quote_plus(m["q"])),
        f"Searching the web for {m['q']}.")[1]),
    (r"^(?:open|launch|start|go to) (?P<t>.+)$", lambda m, s: _open_target(m["t"])),
    (r"^(?:mute|unmute)(?: the)?(?: volume| sound| audio)?$",
     lambda m, s: (_press_key(0xAD), "Toggled mute.")[1]),
    (r"^(?:volume up|turn (?:it|the volume|the sound) up|louder)$",
     lambda m, s: (_press_key(0xAF, 5), "Volume up.")[1]),
    (r"^(?:volume down|turn (?:it|the volume|the sound) down|quieter)$",
     lambda m, s: (_press_key(0xAE, 5), "Volume down.")[1]),
    (r"^lock (?:the |my )?(?:computer|pc|screen|laptop|workstation)$",
     lambda m, s: (ctypes.windll.user32.LockWorkStation(), "Locking the workstation.")[1]),
]
COMMANDS = [(re.compile(pattern, re.IGNORECASE), action) for pattern, action in COMMANDS]


# Short requests phrased loosely ("do I have any new mails?") still reach the right command.
# Only used for <= 8 words, and never when the user wants to write/send something.
_KEYWORD_INTENTS: list[tuple[set[str], Any]] = [
    ({"email", "emails", "mail", "mails", "inbox", "gmail"}, lambda: google_summary(want_calendar=False)),
    ({"package", "packages", "parcel", "parcels", "delivery", "deliveries", "shipment", "courier"},
     lambda: packages()),
    ({"meeting", "meetings", "calendar", "schedule", "agenda", "appointment", "appointments"},
     lambda: meetings()),
    ({"weather", "temperature", "forecast", "raining", "rain"}, lambda: weather()),
    ({"news", "headlines"}, lambda: news()),
    ({"battery", "cpu"}, lambda: status_report()),
]
_WRITE_WORDS = {
    "send", "write", "compose", "draft", "reply", "forward", "create", "book", "cancel", "delete",
    "explain", "why", "define", "meaning", "history", "invented", "works",
}


def _keyword_intent(cleaned: str) -> str | None:
    words = set(re.findall(r"[a-z]+", cleaned.casefold()))
    if not words or len(cleaned.split()) > 8 or words & _WRITE_WORDS:
        return None
    for keywords, action in _KEYWORD_INTENTS:
        if words & keywords:
            return action()
    return None


def run_skill(text: str, store: MemoryStore) -> str | None:
    """Run a built-in command and return YURI's reply, or None to defer to the LLM."""
    cleaned = _clean(text)
    try:
        if reply := run_work_command(cleaned, store):
            return reply
        for pattern, action in COMMANDS:
            match = pattern.match(cleaned)
            if match:
                return action(match, store)
        return _keyword_intent(cleaned)
    except (OSError, AttributeError) as exc:  # AttributeError: windll off Windows
        return f"That command failed on this system: {exc}"
