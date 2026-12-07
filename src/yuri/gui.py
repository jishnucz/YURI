"""Dark Windows desktop interface for YURI."""

from __future__ import annotations

import logging
import math
import os
import sys
import queue
import time
import sqlite3
import tkinter as tk
import weakref
import webbrowser
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from threading import Event, Thread
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Literal

from yuri import network, skills
from yuri.ai.api import PROVIDERS, ApiClient
from yuri.ai.ollama import OllamaError, model_installed
from yuri.ai.reply import ReplyCancelled, ReplyControl
from yuri.assistant import Assistant
from yuri.briefing import DailyBriefing, build_daily_briefing
from yuri.config import Settings
from yuri.integrations.google import GoogleIntegrationError, GoogleServices
from yuri.integrations.quick import APP_PASSWORD_PAGE, QuickServices, load_services
from yuri.image_panel import ImagesPanel
from yuri.memory.archive import copy_database, export_conversation
from yuri.memory.store import MemoryStore
from yuri.monitor import Watcher, split_sender
from yuri.voice.session import VoiceSession, split_sentences
from yuri.voice.listener import make_listener
from yuri.voice.recognition import WakePreview
from yuri.profile import user_name
from yuri.reminder_schedule import ReminderSchedule, WEEKDAYS
from yuri.voice.windows_speech import WindowsSpeech, WindowsSpeechError

_BACKGROUND = "#080e18"
_PANEL = "#0e1929"
_PANEL_LIGHT = "#132238"
_LINE = "#304862"
_TEXT = "#e2edfc"
_MUTED = "#a7bad2"
_CYAN = "#75dff4"
_AMBER = "#f4c484"
_GREEN = "#8be5bf"
_RED = "#ff9aaa"
_STATUS_COLOURS = {"Out for delivery": _AMBER, "Delivered": _GREEN, "Shipped": _CYAN}
_STAGE_INDEX = {"Ordered": 0, "Packed": 1, "Shipped": 2, "Out for delivery": 3, "Delivered": 4}
_WINDOW_TITLE = "Y.U.R.I. | Personal Intelligence System"
_HUD_FONT = "Bahnschrift"
_MONO_FONT = "Consolas"
_REACTOR_CENTER = 72

# Arc reactor colour and animation speed per assistant state.
_STATES = {
    "standby": (_CYAN, 1.0, "STANDBY"),
    "listening": (_GREEN, 2.2, "LISTENING"),
    "thinking": (_AMBER, 4.0, "PROCESSING"),
    "speaking": ("#9ff3ff", 3.0, "SPEAKING"),
    "offline": (_MUTED, 0.4, "MIC OFF"),
}
_QUICK_COMMANDS = (
    "Daily briefing",
    "Show my tasks",
    "Check my email",
    "Help",
)


@dataclass
class _VoiceTurn:
    done: Event = field(default_factory=Event)
    answered: bool = False


@dataclass
class _EditReview:
    path: str
    diff: str
    done: Event = field(default_factory=Event)
    approved: bool = False


def _blend(colour: str, other: str, amount: float) -> str:
    """Mix two #rrggbb colours; Tk has no alpha, so glows are faked with blends."""
    a = [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
    b = [int(other[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * amount):02x}" for x, y in zip(a, b))


def _parse_reminder_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.astimezone()
    return parsed


def _parse_due_date(value: str) -> str | None:
    normalized = value.strip()
    if not normalized:
        return None
    try:
        parsed = date.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("Due date must use YYYY-MM-DD format.") from exc
    if parsed.isoformat() != normalized:
        raise ValueError("Due date must use YYYY-MM-DD format.")
    return normalized


def _day(event: Any) -> str:
    today = datetime.now().date()
    date = event.start.date()
    if date == today:
        return "TODAY"
    if (date - today).days == 1:
        return "TOMORROW"
    return f"{event.start:%a %d}".upper()


def _when(event: Any) -> str:
    time_text = "all day" if event.all_day else f"{event.start:%H:%M}"
    return time_text if event.start.date() == datetime.now().date() else f"{event.start:%a} {time_text}"


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class YuriDesktopApp:
    def __init__(
        self,
        root: tk.Tk,
        settings: Settings,
        store: MemoryStore | None = None,
        *,
        background: bool = False,
    ) -> None:
        self.root = root
        self.settings = settings
        self.store = store or MemoryStore(settings.database_path)
        self.assistant = Assistant(settings, self.store)
        self._hermes_mode = tk.BooleanVar(master=root, value=self.assistant.use_hermes)
        self._local_only = tk.BooleanVar(master=root, value=False)
        self._use_memories = tk.BooleanVar(master=root, value=True)
        self.conversation_id = (
            self.store.latest_conversation_id()
            or self.store.create_conversation()
        )
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._chat_control: ReplyControl | None = None
        self._chat_has_text = False
        self._voice_turn: _VoiceTurn | None = None
        self._approval_dialog: tuple[tk.Toplevel, _EditReview] | None = None
        self._pending_chat_notices: list[str] = []
        self._voice_thread: Thread | None = None
        self._voice_stop_event: Event | None = None
        self._voice_listener: Any = None
        self._wake_enabled = settings.start_listening
        self._announcements: queue.Queue[str] = queue.Queue()
        self._speakers: weakref.WeakSet[Any] = weakref.WeakSet()  # for Stop
        self._speaker_preview_stop: Event | None = None
        self._ptt_busy = False
        self._ptt_diagnostic: Literal["microphone", "wake"] | None = None
        self._ptt_stop: Event | None = None
        self._ptt_listener: Any = None
        self._ptt_reply: _VoiceTurn | None = None
        self._speak_reply = False  # speak the next chat reply (question came from the mic)
        # Sentences of a spoken reply, played in order by one thread as they stream in.
        self._say: queue.Queue[tuple[str | None, _VoiceTurn | None]] = queue.Queue()
        self._say_closing = Event()
        self._say_pending = ""
        Thread(target=self._say_loop, daemon=True).start()
        self._online: bool | None = None  # None until the first network probe
        self._online_update_sent = False
        self._model_warmed = False
        self._watcher = Watcher(store=self.store)
        self._task_ids: list[int] = []
        self._reminder_ids: list[int] = []
        self._data_running = False
        self._memory_ids: list[int] = []

        self._configure_window()
        self._build_ui()
        self._render_history()
        self._refresh_today()
        self._refresh_memories()
        self.root.after(1000, self._tick)
        self.root.protocol("WM_DELETE_WINDOW", self._close_window)
        self.root.after(100, self._drain_events)
        self.root.after(150, self._check_model)
        self.root.after(250, self._refresh_google_status)
        self.root.after(300, self._check_network)
        self.root.after(8000, self._check_google_alerts)
        Thread(target=self._hotkey_worker, daemon=True).start()
        if background:
            self.root.iconify()
        self.root.after(500, self._start_voice_session, not background)

    def _configure_window(self) -> None:
        self.root.title(_WINDOW_TITLE)
        self.root.geometry("1170x760+60+40")
        self.root.minsize(980, 620)
        self.root.state("normal")
        self.root.configure(background=_BACKGROUND)

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            ".",
            background=_BACKGROUND,
            foreground=_TEXT,
            fieldbackground=_PANEL,
            bordercolor=_LINE,
            lightcolor=_LINE,
            darkcolor=_LINE,
            troughcolor=_PANEL,
            font=("Segoe UI", 10),
        )
        style.configure("TFrame", background=_BACKGROUND)
        style.configure("Panel.TFrame", background=_PANEL)
        style.configure("TLabel", background=_BACKGROUND, foreground=_TEXT)
        style.configure("Muted.TLabel", foreground=_MUTED)
        style.configure("Page.TLabel", font=(_HUD_FONT, 20, "bold"), foreground=_TEXT)
        style.configure("Panel.TLabel", background=_PANEL, foreground=_TEXT)
        style.configure("PanelMuted.TLabel", background=_PANEL, foreground=_MUTED)
        style.configure(
            "TEntry",
            fieldbackground=_PANEL_LIGHT,
            foreground=_TEXT,
            insertcolor=_CYAN,
            padding=(10, 8),
        )
        style.map("TEntry", bordercolor=[("focus", _CYAN)], lightcolor=[("focus", _CYAN)])
        style.configure("TCheckbutton", focuscolor=_CYAN)
        style.map("TCheckbutton", foreground=[("disabled", _MUTED), ("focus", _CYAN)])
        style.configure(
            "TButton",
            background=_PANEL_LIGHT,
            foreground=_TEXT,
            padding=(14, 8),
            borderwidth=1,
            focuscolor=_CYAN,
            font=(_HUD_FONT, 10),
        )
        style.map(
            "TButton",
            background=[("active", "#173a5a"), ("disabled", _PANEL)],
            foreground=[("active", _CYAN), ("disabled", _MUTED)],
            bordercolor=[("focus", _CYAN), ("active", _CYAN)],
        )
        style.configure("Accent.TButton", background="#0c3a50", foreground=_CYAN, bordercolor=_CYAN)
        style.map("Accent.TButton", background=[("active", "#10506c")])
        style.configure("Danger.TButton", background="#3a1220", foreground=_RED, bordercolor=_RED)
        style.map("Danger.TButton", background=[("active", "#55182d")], foreground=[("active", "#ffd0da")])
        style.configure("Mic.TButton", background="#0c3a2c", foreground=_GREEN, bordercolor=_GREEN,
                        padding=(12, 8), font=(_HUD_FONT, 11))
        style.map("Mic.TButton", background=[("active", "#0f5a43")])
        style.configure("TCombobox", fieldbackground=_PANEL_LIGHT, background=_PANEL_LIGHT,
                        foreground=_TEXT, arrowcolor=_CYAN, padding=(8, 6))
        style.map("TCombobox", fieldbackground=[("readonly", _PANEL_LIGHT)],
                  foreground=[("readonly", _TEXT)], selectbackground=[("readonly", _PANEL_LIGHT)])
        self.root.option_add("*TCombobox*Listbox.background", _PANEL_LIGHT)
        self.root.option_add("*TCombobox*Listbox.foreground", _TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", _LINE)
        style.configure("Card.TFrame", background=_PANEL, bordercolor=_LINE, relief="solid", borderwidth=1)
        style.configure("Chip.TButton", padding=(10, 4), font=(_HUD_FONT, 9), foreground=_MUTED)
        style.configure("Nav.TButton", background=_BACKGROUND, foreground=_MUTED,
                        padding=(14, 8), font=(_HUD_FONT, 11), bordercolor=_BACKGROUND)
        style.configure("NavActive.TButton", background=_PANEL_LIGHT, foreground=_CYAN,
                        padding=(14, 8), font=(_HUD_FONT, 11), bordercolor=_CYAN)
        style.configure("HUD.Horizontal.TProgressbar", background=_CYAN, troughcolor=_PANEL_LIGHT,
                        bordercolor=_PANEL, lightcolor=_CYAN, darkcolor=_CYAN, thickness=6)
        style.configure("TNotebook", background=_BACKGROUND, borderwidth=0)
        style.layout("TNotebook.Tab", [])  # navigation lives in the HUD nav bar instead
        style.configure("TSeparator", background=_LINE)
        style.configure("Vertical.TScrollbar", background=_PANEL_LIGHT, troughcolor=_PANEL,
                        bordercolor=_PANEL, arrowcolor=_CYAN, lightcolor=_PANEL_LIGHT,
                        darkcolor=_PANEL_LIGHT, gripcount=0)
        style.map("Vertical.TScrollbar", background=[("active", _LINE)])

    def _build_ui(self) -> None:
        self.root.columnconfigure(1, weight=1)
        self.root.rowconfigure(0, weight=1)
        self._build_hud()

        main = ttk.Frame(self.root, padding=(18, 14, 18, 16))
        main.grid(row=0, column=1, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)

        nav = ttk.Frame(main)
        nav.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        self.notebook = ttk.Notebook(main)
        self.notebook.grid(row=1, column=0, sticky="nsew")
        self.chat_tab = ttk.Frame(self.notebook, padding=4)
        self.today_tab = ttk.Frame(self.notebook, padding=4)
        self.tasks_tab = ttk.Frame(self.notebook, padding=4)
        self.memory_tab = ttk.Frame(self.notebook, padding=4)
        self.connections_tab = ttk.Frame(self.notebook, padding=4)
        self.images_tab = ttk.Frame(self.notebook, padding=4)
        self._nav_buttons: list[ttk.Button] = []
        for index, (tab, label) in enumerate(
            (
                (self.chat_tab, "Chat"),
                (self.today_tab, "Today"),
                (self.tasks_tab, "Tasks"),
                (self.memory_tab, "Memory"),
                (self.connections_tab, "Connections"),
                (self.images_tab, "Images"),
            )
        ):
            self.notebook.add(tab, text=label)
            button = ttk.Button(nav, text=label, style="Nav.TButton",
                                command=lambda i=index: self._select_tab(i))
            button.grid(row=0, column=index, padx=(0, 6))
            self._nav_buttons.append(button)
        self._build_chat_tab()
        self._build_today_tab()
        self._build_tasks_tab()
        self._build_memory_tab()
        self._build_connections_tab()
        self.images = ImagesPanel(self.images_tab, self.settings, self._events)
        self._select_tab(0)
        self.root.bind("<Control-n>", lambda _event: self._new_conversation())
        self.root.bind("<Control-f>", lambda _event: self._show_history())
        for index in range(len(self._nav_buttons)):
            self.root.bind(f"<Alt-Key-{index + 1}>", lambda _event, i=index: self._select_tab(i))

    def _select_tab(self, index: int) -> None:
        self.notebook.select(index)
        for i, button in enumerate(self._nav_buttons):
            button.configure(style="NavActive.TButton" if i == index else "Nav.TButton")
        if index == 0:
            self.message_entry.focus_set()

    def _build_hud(self) -> None:
        hud = ttk.Frame(self.root, style="Panel.TFrame", padding=(15, 18, 15, 15))
        hud.grid(row=0, column=0, sticky="ns")
        hud.columnconfigure(0, weight=1)
        ttk.Label(hud, text="YURI", style="Panel.TLabel", foreground=_CYAN,
                  font=(_HUD_FONT, 25, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(hud, text="Desktop assistant", style="PanelMuted.TLabel").grid(row=1, column=0, sticky="w")

        self.reactor = tk.Canvas(hud, width=2 * _REACTOR_CENTER, height=2 * _REACTOR_CENTER,
                                 background=_PANEL, highlightthickness=0)
        self.reactor.grid(row=2, column=0, pady=(10, 2))
        self.state_label = ttk.Label(hud, style="Panel.TLabel", foreground=_CYAN, font=(_HUD_FONT, 11, "bold"))
        self.state_label.grid(row=3, column=0)
        self._build_reactor()
        self.status_label = ttk.Label(hud, text="Starting assistant…",
                                      style="PanelMuted.TLabel", wraplength=168,
                                      justify="center", anchor="center")
        self.status_label.grid(row=4, column=0, sticky="ew", pady=(4, 10))
        controls = ttk.Frame(hud, style="Panel.TFrame")
        controls.grid(row=5, column=0, sticky="ew")
        controls.columnconfigure(0, weight=1)
        self.voice_button = ttk.Button(controls, text="Start listening", command=self._toggle_voice,
                                       style="Accent.TButton")
        self.voice_button.grid(row=0, column=0, sticky="ew")
        ttk.Button(controls, text="Stop speech", command=self._stop_speaking).grid(
            row=1, column=0, sticky="ew", pady=(5, 0))
        ttk.Button(controls, text="Quit YURI", command=self.close, style="Chip.TButton").grid(
            row=2, column=0, sticky="ew", pady=(5, 0))
        self.root.bind("<Escape>", self._escape)

        ttk.Separator(hud).grid(row=6, column=0, sticky="ew", pady=16)
        self.clock_label = ttk.Label(hud, style="Panel.TLabel", font=(_HUD_FONT, 22))
        self.clock_label.grid(row=7, column=0, sticky="w")
        self.date_label = ttk.Label(hud, style="PanelMuted.TLabel", font=(_MONO_FONT, 9))
        self.date_label.grid(row=8, column=0, sticky="w", pady=(0, 12))

        self._meters: dict[str, tuple[ttk.Progressbar, ttk.Label]] = {}
        for row, name in enumerate(("CPU", "MEMORY", "POWER"), start=9):
            line = ttk.Frame(hud, style="Panel.TFrame")
            line.grid(row=row, column=0, sticky="ew", pady=3)
            line.columnconfigure(1, weight=1)
            ttk.Label(line, text=name, width=8, style="PanelMuted.TLabel",
                      font=(_MONO_FONT, 9)).grid(row=0, column=0, sticky="w")
            bar = ttk.Progressbar(line, style="HUD.Horizontal.TProgressbar", maximum=100)
            bar.grid(row=0, column=1, sticky="ew", padx=6)
            value = ttk.Label(line, text="--", width=6, anchor="e", style="Panel.TLabel",
                              font=(_MONO_FONT, 9))
            value.grid(row=0, column=2)
            self._meters[name] = (bar, value)

        ttk.Separator(hud).grid(row=12, column=0, sticky="ew", pady=12)
        links = ttk.Frame(hud, style="Panel.TFrame")
        links.grid(row=13, column=0, sticky="ew")
        self._link_labels: dict[str, ttk.Label] = {}
        for column, name in enumerate(("NET", "CORE AI", "GOOGLE", "VOICE")):
            label = ttk.Label(links, text=f"{name} · —", style="PanelMuted.TLabel",
                              font=(_MONO_FONT, 8))
            label.grid(row=column // 2, column=column % 2, sticky="w", padx=(0, 10))
            self._link_labels[name] = label

    def _set_link(self, name: str, ok: bool | None) -> None:
        colour = _MUTED if ok is None else _GREEN if ok else _RED
        state = "—" if ok is None else "On" if ok else "Off"
        self._link_labels[name].configure(text=f"{name} · {state}", foreground=colour)

    def _build_reactor(self) -> None:
        c, canvas = _REACTOR_CENTER, self.reactor
        canvas.create_oval(5, 5, 139, 139, outline=_LINE, dash=(2, 5))
        for degree in range(0, 360, 15):
            radians = math.radians(degree)
            inner = 64 if degree % 30 else 62
            canvas.create_line(c + inner * math.cos(radians), c + inner * math.sin(radians),
                               c + 67 * math.cos(radians), c + 67 * math.sin(radians),
                               fill=_LINE)
        self._outer_arcs = [canvas.create_arc(c - 54, c - 54, c + 54, c + 54, style="arc",
                                              extent=70, width=3) for _ in range(3)]
        self._inner_arcs = [canvas.create_arc(c - 44, c - 44, c + 44, c + 44, style="arc",
                                              extent=38, width=2) for _ in range(4)]
        self._ring = canvas.create_oval(c - 35, c - 35, c + 35, c + 35, width=1)
        self._glows = [canvas.create_oval(0, 0, 0, 0, width=1) for _ in range(2)]
        self._core = canvas.create_oval(0, 0, 0, 0, width=2)
        self._core_inner = canvas.create_oval(0, 0, 0, 0, width=0)
        self._phase = 0.0
        self._set_state("offline")
        self._animate_reactor()

    def _animate_reactor(self) -> None:
        colour, speed, _ = _STATES[self._state]
        self._phase += speed
        c, canvas = _REACTOR_CENTER, self.reactor
        for i, arc in enumerate(self._outer_arcs):
            canvas.itemconfigure(arc, start=(self._phase * 1.5 + i * 120) % 360, outline=colour)
        for i, arc in enumerate(self._inner_arcs):
            canvas.itemconfigure(arc, start=(-self._phase * 2.2 + i * 90) % 360,
                                 outline=_blend(colour, _PANEL, 0.35))
        canvas.itemconfigure(self._ring, outline=_blend(colour, _PANEL, 0.7))
        pulse = (math.sin(self._phase / 6) + 1) / 2
        radius = 17 + pulse * (3 if self._state != "offline" else 1)
        for i, glow in enumerate(self._glows, start=1):
            r = radius + i * 4
            canvas.coords(glow, c - r, c - r, c + r, c + r)
            canvas.itemconfigure(glow, outline=_blend(colour, _PANEL, 0.45 + i * 0.17))
        canvas.coords(self._core, c - radius, c - radius, c + radius, c + radius)
        canvas.itemconfigure(self._core, outline=colour, fill=_blend(colour, _PANEL, 0.82))
        r = radius * 0.45
        canvas.coords(self._core_inner, c - r, c - r, c + r, c + r)
        canvas.itemconfigure(self._core_inner, fill=_blend(colour, "#ffffff", 0.35 * pulse))
        self.root.after(66, self._animate_reactor)

    def _set_state(self, state: str) -> None:
        self._state = state
        colour, _, label = _STATES[state]
        self.state_label.configure(text=f"● {label}", foreground=colour)

    def _idle_state(self) -> str:
        return "standby" if self._voice_thread and self._voice_thread.is_alive() else "offline"

    def _set_status(self, text: str) -> None:
        self.status_label.configure(text=text)
        lowered = text.casefold()
        if text.startswith("You: "):
            self._append_message("YOU", text[5:], "user")
        elif "listening for your request" in lowered or lowered == "listening...":
            self._set_state("listening")
            self._summon()
        elif "thinking" in lowered or "preparing" in lowered:
            self._set_state("thinking")
        elif "speaking" in lowered:
            self._set_state("speaking")
        elif any(k in lowered for k in ("microphone active", "always listening", "standing by")):
            self._set_state("standby")
            self._set_link("VOICE", True)

    def _tick(self) -> None:
        now = datetime.now()
        self.clock_label.configure(text=now.strftime("%H:%M:%S"))
        self.date_label.configure(text=now.strftime("%A · %d %B %Y").upper())
        if now.second % 3 == 0 or self._meters["CPU"][1].cget("text") == "--":
            power = skills.battery()
            readings = {
                "CPU": skills.cpu_percent(),
                "MEMORY": skills.memory_percent(),
                "POWER": None if power is None else float(power[0]),
            }
            for name, value in readings.items():
                bar, label = self._meters[name]
                bar.configure(value=value or 0)
                suffix = "⚡" if name == "POWER" and power and power[1] else "%"
                label.configure(text="--" if value is None else f"{value:.0f}{suffix}")
        self._fire_due_reminders()
        self.root.after(1000 - now.microsecond // 1000, self._tick)

    def _fire_due_reminders(self) -> None:
        """Alert when a reminder falls due, even while the assistant is working."""
        due = self.store.claim_due_reminders(limit=5)
        if not due:
            return
        text = " ".join(f"Reminder {reminder.id}. {reminder.title}." for reminder in due)
        self._refresh_today()
        self._summon()
        self.root.bell()
        self._announce(text)

    def _announce(self, text: str) -> None:
        """Show and speak text without fighting the voice loop for the speaker."""
        if self._voice_thread and self._voice_thread.is_alive():
            self._announcements.put(text)  # the voice loop shows and speaks it
            return
        self._show_chat_notice(text)
        if not self._ptt_busy and self._ptt_reply is None:
            Thread(target=self._speak_once, args=(text,), daemon=True).start()

    def _show_chat_notice(self, text: str) -> None:
        if self._chat_control is not None:
            self._pending_chat_notices.append(text)
        else:
            self._append_message("YURI", text, "assistant")

    def _speak_once(self, text: str) -> None:
        try:
            self._speech().speak(text)
        except WindowsSpeechError as exc:
            logging.warning("Could not speak announcement: %s", exc)

    def _listener(self, stop: Event) -> Any:
        return make_listener(self.settings, stop_event=stop, voice=self._speech(stop),
                             on_status=lambda text: self._events.put(("status", text)))

    def _speech(self, stop: Event | None = None) -> WindowsSpeech:
        speech = WindowsSpeech(
            language=self.settings.speech_language,
            voice=self.settings.speech_voice,
            rate=self.settings.speech_rate,
            timeout_seconds=self.settings.speech_timeout_seconds,
            cancel_event=stop,
        )
        self._speakers.add(speech)
        return speech

    # --- internet watch: laptops often sign in before Wi-Fi is up -----------------

    def _summon(self) -> None:
        """Restore and raise the window; brief topmost beats Windows focus-stealing rules."""
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(400, lambda: self.root.attributes("-topmost", False))
        self._select_tab(0)

    # --- proactive Gmail/Calendar watch -------------------------------------------

    def _check_google_alerts(self) -> None:
        if self._online:
            Thread(target=self._google_alerts_worker, daemon=True).start()
        self.root.after(180000, self._check_google_alerts)

    def _google_alerts_worker(self) -> None:
        try:
            alerts = self._watcher.check()
        except GoogleIntegrationError as exc:
            # Still refresh the panel: a single Gmail timeout at sign-in left it
            # saying "Connect mail" for 3 minutes.
            logging.warning("Google watch skipped: %s", exc)
            alerts = []
        if alerts:
            self._events.put(("alert", " ".join(alerts)))
        try:
            self._events.put(("dashboard", self._watcher.dashboard()))
        except GoogleIntegrationError as exc:
            logging.warning("Dashboard refresh skipped: %s", exc)
            self._events.put(("dashboard_error", "Mail and calendar could not refresh. Check Connections."))
        try:
            self._events.put(("weather", skills.weather_now()))
        except (LookupError, OSError, ValueError, KeyError) as exc:
            logging.warning("Weather refresh skipped: %s", exc)
            self._events.put(("weather_error", "Weather unavailable"))

    def _show_dashboard(self, data: dict[str, Any] | None) -> None:
        if data is None:  # mail not connected
            self._summary_label.configure(text=f"{datetime.now():%A, %d %B} · Mail and calendar disconnected")
            for body in (self._meetings_body, self._parcels_body, self._inbox_body):
                self._fill(body, [])
                self._connect_hint(body)
            return
        events, parcels, unread = data["events"], data["parcels"], data["unread"]
        coming = [p for p in parcels if p["status"] != "Delivered"]

        # Meetings card.
        self._fill(self._meetings_body, events)
        self._meetings_badge.configure(text=f"{len(events)} THIS WEEK" if events else "")
        if not events:
            self._empty(self._meetings_body, "No meetings this week.",
                        "Invites in your Gmail show up here. Add your calendar link in "
                        "Connections for your full schedule.")
        for event in events:
            row = self._row(self._meetings_body)
            when = tk.Frame(row, bg=_PANEL, width=74)
            when.pack(side="left", fill="y")
            when.pack_propagate(False)
            tk.Label(when, text=_day(event), bg=_PANEL, fg=_MUTED, font=(_MONO_FONT, 8),
                     anchor="w").pack(fill="x")
            tk.Label(when, text="ALL DAY" if event.all_day else f"{event.start:%H:%M}", bg=_PANEL,
                     fg=_AMBER, font=(_HUD_FONT, 14), anchor="w").pack(fill="x")
            info = tk.Frame(row, bg=_PANEL)
            info.pack(side="left", fill="both", expand=True)
            self._wrap(tk.Label(info, text=event.title, bg=_PANEL, fg=_TEXT, font=("Segoe UI", 10),
                                anchor="w", justify="left"))
            if event.link:
                ttk.Button(info, text="Join call", style="Chip.TButton",
                           command=lambda url=event.link: webbrowser.open(url)).pack(anchor="w")

        # Deliveries card.
        self._fill(self._parcels_body, parcels)
        self._parcels_badge.configure(text=f"{len(coming)} ON THE WAY" if coming else "")
        if not parcels:
            self._empty(self._parcels_body, "Nothing in transit.",
                        "Shipping emails from the last 10 days appear here.")
        for parcel in parcels[:4]:
            row = self._row(self._parcels_body)
            top = tk.Frame(row, bg=_PANEL)
            top.pack(fill="x")
            tk.Label(top, text=parcel["shop"], bg=_PANEL, fg=_TEXT, font=("Segoe UI Semibold", 10),
                     anchor="w").pack(side="left")
            colour = _STATUS_COLOURS.get(parcel["status"], _MUTED)
            tk.Label(top, text=parcel["status"].upper(), bg=_PANEL_LIGHT, fg=colour,
                     font=(_HUD_FONT, 8), padx=6, pady=1).pack(side="right")
            if parcel["item"]:
                self._wrap(tk.Label(row, text=parcel["item"], bg=_PANEL, fg=_MUTED,
                                    font=("Segoe UI", 9), anchor="w", justify="left"))
            self._tracker(row, _STAGE_INDEX.get(parcel["status"], 0), colour)

        # Inbox card.
        self._fill(self._inbox_body, unread)
        self._inbox_badge.configure(text=f"{len(unread)} UNREAD" if unread else "")
        if not unread:
            self._empty(self._inbox_body, "Inbox zero.", "No unread mail in your primary inbox this week.")
        for summary in unread:
            subject, sender = split_sender(summary)
            row = self._row(self._inbox_body, pady=3)
            name = tk.Label(row, text=_short(sender, 26), bg=_PANEL, fg=_TEXT, width=24,
                            font=("Segoe UI Semibold", 9), anchor="w", cursor="hand2")
            name.pack(side="left")
            text = tk.Label(row, text=_short(subject, 90), bg=_PANEL, fg=_MUTED,
                            font=("Segoe UI", 9), anchor="w", cursor="hand2")
            text.pack(side="left", fill="x", expand=True)
            url = "https://mail.google.com/mail/u/0/#search/" + quote(f'subject:"{subject[:60]}"')
            text.configure(takefocus=True, highlightthickness=1, highlightbackground=_PANEL, highlightcolor=_CYAN)
            for widget in (name, text):
                widget.bind("<Button-1>", lambda _e, u=url: webbrowser.open(u))
            text.bind("<Return>", lambda _e, u=url: webbrowser.open(u))
            text.bind("<space>", lambda _e, u=url: webbrowser.open(u))

        self._summary_label.configure(text=" · ".join(filter(None, (
            f"{datetime.now():%A, %d %B}",
            f"{len(events)} meeting{'s' if len(events) != 1 else ''} this week" if events else "no meetings",
            f"{len(coming)} order{'s' if len(coming) != 1 else ''} on the way" if coming else "",
            f"{len(unread)} unread" if unread else "inbox zero",
        ))))

    def _show_weather(self, weather: dict[str, Any]) -> None:
        self._weather_temp.configure(text=f"{weather['temp']}°")
        self._weather_sky.configure(text=str(weather["sky"]).capitalize())
        self._weather_place.configure(text=str(weather["place"]).upper())
        self._weather_details.configure(
            text=f"Feels {weather['feels']}°   ·   Humidity {weather['humidity']}%   ·   Wind {weather['wind']} km/h"
        )

    # --- dashboard building blocks ---------------------------------------------------------

    def _card(self, parent: Any, title: str, accent: str, row: int, column: int,
              columnspan: int = 1) -> tuple[tk.Frame, tk.Label]:
        card = tk.Frame(parent, bg=_PANEL, highlightbackground=_LINE, highlightthickness=1)
        card.grid(row=row, column=column, columnspan=columnspan, sticky="nsew", padx=5, pady=5)
        tk.Frame(card, bg=accent, width=3).pack(side="left", fill="y")
        inner = tk.Frame(card, bg=_PANEL)
        inner.pack(side="left", fill="both", expand=True, padx=14, pady=(10, 12))
        head = tk.Frame(inner, bg=_PANEL)
        head.pack(fill="x")
        tk.Label(head, text=title, bg=_PANEL, fg=accent, font=(_HUD_FONT, 11)).pack(side="left")
        badge = tk.Label(head, text="", bg=_PANEL, fg=_MUTED, font=(_MONO_FONT, 8))
        badge.pack(side="right")
        tk.Frame(inner, bg=_LINE, height=1).pack(fill="x", pady=(6, 8))
        body = tk.Frame(inner, bg=_PANEL)
        body.pack(fill="both", expand=True)
        return body, badge

    def _fill(self, body: tk.Frame, _items: Any) -> None:
        for child in body.winfo_children():
            child.destroy()

    def _row(self, body: tk.Frame, pady: int = 5) -> tk.Frame:
        row = tk.Frame(body, bg=_PANEL)
        row.pack(fill="x", pady=pady)
        return row

    def _wrap(self, label: tk.Label) -> None:
        """Pack a label that wraps to its column's width as the window resizes."""
        label.pack(fill="x")
        label.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(120, e.width - 4)))

    def _empty(self, body: tk.Frame, title: str, hint: str) -> None:
        tk.Label(body, text=title, bg=_PANEL, fg=_TEXT, font=("Segoe UI", 10), anchor="w").pack(fill="x")
        self._wrap(tk.Label(body, text=hint, bg=_PANEL, fg=_MUTED, font=("Segoe UI", 9),
                            anchor="w", justify="left"))

    def _connect_hint(self, body: tk.Frame) -> None:
        self._empty(body, "Connection needed", "Connect a read-only account to show this information.")
        ttk.Button(body, text="Open Connections", style="Chip.TButton",
                   command=lambda: self._select_tab(4)).pack(anchor="w", pady=(6, 0))

    def _tracker(self, parent: tk.Frame, stage: int, colour: str) -> None:
        """ordered → packed → shipped → out for delivery → delivered, as a lit-up line."""
        canvas = tk.Canvas(parent, height=12, bg=_PANEL, highlightthickness=0)
        canvas.pack(fill="x", pady=(4, 0))

        def draw(_event: Any = None) -> None:
            canvas.delete("all")
            width = max(60, canvas.winfo_width() - 8)
            xs = [4 + width * i / 4 for i in range(5)]
            canvas.create_line(xs[0], 6, xs[-1], 6, fill=_LINE, width=2)
            canvas.create_line(xs[0], 6, xs[stage], 6, fill=colour, width=2)
            for i, x in enumerate(xs):
                lit = i <= stage
                canvas.create_oval(x - 4, 2, x + 4, 10, outline=colour if lit else _LINE,
                                   fill=colour if lit else _PANEL, width=1.5)

        canvas.bind("<Configure>", draw)

    def _refresh_dashboard(self) -> None:
        if self._online is False:
            self._summary_label.configure(text="Offline · Local tasks and reminders are available")
            return
        self._summary_label.configure(text="Refreshing...")
        Thread(target=self._google_alerts_worker, daemon=True).start()

    def _hotkey_worker(self) -> None:
        """Ctrl+Alt+Y anywhere in Windows summons YURI."""
        if sys.platform != "win32":
            return
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        # MOD_ALT | MOD_CONTROL | MOD_NOREPEAT; registered on this thread's message queue.
        if not user32.RegisterHotKey(None, 1, 0x0001 | 0x0002 | 0x4000, ord("Y")):
            logging.warning("Ctrl+Alt+Y is taken by another app; hotkey disabled.")
            return
        message = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == 0x0312:  # WM_HOTKEY
                self._events.put(("summon", None))

    def _check_network(self) -> None:
        Thread(
            target=lambda: self._events.put(("network", network.is_online(max_age=0))),
            daemon=True,
        ).start()
        self.root.after(20000, self._check_network)

    def _network_changed(self, online: bool) -> None:
        previous, self._online = self._online, online
        self._set_link("NET", online)
        if previous is None and online:
            # First result of the network probe: fill the dashboard now, not in 3 minutes.
            Thread(target=self._google_alerts_worker, daemon=True).start()
        if not online:
            self._summary_label.configure(text="Offline · Local tasks and reminders are available")
            self._weather_sky.configure(text="Weather needs internet")
            if previous is None:
                for body in (self._meetings_body, self._parcels_body, self._inbox_body):
                    self._fill(body, [])
                    self._empty(body, "Offline", "Connect to the internet to refresh.")
            elif previous:
                self._set_status("Internet connection lost.")
            return
        if previous is None or previous == online:
            return
        Thread(target=self._google_alerts_worker, daemon=True).start()
        Thread(target=self._online_update_worker, daemon=True).start()

    def _online_update_worker(self) -> None:
        # The cloud model is not announced: it can be refused (e.g. no credits) until first use.
        lines = ["Internet connection established."]
        if not self._online_update_sent:
            self._online_update_sent = True  # first time only: catch up on the briefing
            lines.append(skills.weather())
            try:
                if load_services() is not None:
                    lines.append(skills.google_summary(want_calendar=False))
            except GoogleIntegrationError as exc:
                logging.warning("Google unavailable after reconnect: %s", exc)
        self._events.put(("announce", " ".join(lines)))

    def _build_chat_tab(self) -> None:
        tab = self.chat_tab
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        heading = ttk.Frame(tab)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        heading.columnconfigure(0, weight=1)
        ttk.Label(heading, text="Chat", style="Page.TLabel").grid(row=0, column=0, sticky="w")
        self.history_button = ttk.Button(heading, text="Search history", command=self._show_history)
        self.history_button.grid(row=0, column=1, padx=(0, 6))
        self.new_button = ttk.Button(heading, text="New conversation", command=self._new_conversation)
        self.new_button.grid(row=0, column=2, sticky="e")
        options = ttk.Frame(heading)
        options.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 2))
        self.hermes_button = ttk.Checkbutton(options, text="Use Hermes", variable=self._hermes_mode,
                                            command=self._set_hermes_mode)
        self.hermes_button.pack(side="left", padx=(0, 14))
        self.memories_button = ttk.Checkbutton(options, text="Include saved memories", variable=self._use_memories,
                                               command=self._update_chat_route)
        self.memories_button.pack(side="left", padx=(0, 14))
        self.local_only_button = ttk.Checkbutton(options, text="Local only", variable=self._local_only,
                                                 command=self._update_chat_route)
        self.local_only_button.pack(side="left")
        self.chat_route = ttk.Label(heading, style="Muted.TLabel", justify="left")
        self.chat_route.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(3, 0))
        self.hermes_status = ttk.Label(heading, style="Muted.TLabel", justify="left")
        self.hermes_status.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(2, 0))
        self.hermes_status.configure(text=self._hermes_idle_text())
        self._update_chat_route()

        def wrap_status(event) -> None:
            self.chat_route.configure(wraplength=event.width)
            self.hermes_status.configure(wraplength=event.width)

        heading.bind("<Configure>", wrap_status)
        transcript_frame = tk.Frame(tab, background=_PANEL, highlightthickness=1,
                                    highlightbackground=_LINE)
        transcript_frame.grid(row=1, column=0, sticky="nsew")
        transcript_frame.columnconfigure(0, weight=1)
        transcript_frame.rowconfigure(0, weight=1)
        self.transcript = tk.Text(
            transcript_frame,
            wrap="word",
            state="disabled",
            background=_PANEL,
            foreground=_TEXT,
            insertbackground=_CYAN,
            selectbackground="#1d4766",
            relief="flat",
            borderwidth=0,
            padx=20,
            pady=16,
            font=("Segoe UI", 11),
            spacing1=3,
            spacing3=6,
            spacing2=3,
            highlightthickness=1,
            highlightcolor=_CYAN,
            highlightbackground=_PANEL,
            takefocus=True,
        )
        self.transcript.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(
            transcript_frame, orient="vertical", command=self.transcript.yview
        )
        scroll.grid(row=0, column=1, sticky="ns")
        self.transcript.configure(yscrollcommand=scroll.set)
        self.transcript.tag_configure("user", foreground=_CYAN,
                                      font=(_MONO_FONT, 9, "bold"), spacing1=14)
        self.transcript.tag_configure("assistant", foreground=_AMBER,
                                      font=(_MONO_FONT, 9, "bold"), spacing1=14)
        self.transcript.tag_configure("user_body", foreground="#bfe9ff", lmargin1=14, lmargin2=14)
        self.transcript.tag_configure("assistant_body", lmargin1=14, lmargin2=14)
        self.transcript.tag_configure("error", foreground=_RED, lmargin1=14, lmargin2=14)
        self.transcript.tag_configure("activity", foreground=_MUTED, lmargin1=14, lmargin2=14)
        self.transcript.tag_configure("intro", foreground=_MUTED, lmargin1=14, lmargin2=14, spacing1=12)
        self.transcript.bind("<Tab>", lambda _event: self._move_focus(self.transcript, True))
        self.transcript.bind("<Shift-Tab>", lambda _event: self._move_focus(self.transcript, False))

        chips = ttk.Frame(tab)
        chips.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        for column, command in enumerate(_QUICK_COMMANDS):
            ttk.Button(chips, text=command, style="Chip.TButton",
                       command=lambda c=command: self._quick_command(c)).grid(
                row=0, column=column, padx=(0, 6))

        composer = ttk.Frame(tab)
        composer.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        composer.columnconfigure(0, weight=1)
        self.message_entry = ttk.Entry(composer, font=("Segoe UI", 11))
        self.message_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.message_entry.bind("<Return>", lambda _event: self._send_message())
        self.send_button = ttk.Button(
            composer,
            text="Send",
            command=self._send_message,
            style="Accent.TButton",
        )
        self.send_button.grid(row=0, column=2)
        self.cancel_button = ttk.Button(composer, text="Cancel reply", command=self._cancel_chat, state="disabled")
        self.cancel_button.grid(row=0, column=3, padx=(8, 0))
        self.mic_button = ttk.Button(composer, text="Talk", command=self._push_to_talk, style="Mic.TButton")
        self.mic_button.grid(row=0, column=1, padx=(0, 8))
        self.chat_status = ttk.Label(tab, text="Ready", style="Muted.TLabel", justify="left")
        self.chat_status.grid(row=4, column=0, sticky="ew", pady=(5, 0))
        composer.bind("<Configure>", lambda event: self.chat_status.configure(wraplength=event.width))

    # --- talking to YURI ---------------------------------------------------------------

    def _stop_speaking(self) -> None:
        if self._speaker_preview_stop is not None:
            self._speaker_preview_stop.set()
        while True:
            try:
                _text, turn = self._say.get_nowait()
            except queue.Empty:
                break
            if turn:
                turn.done.set()
        for speaker in list(self._speakers):
            speaker.stop()
        self._speak_reply = False
        if self._chat_control is None:
            self._set_state(self._idle_state())
        self.status_label.configure(text="Speech stopped.")

    def _escape(self, _event=None) -> str:
        if self._chat_control is not None:
            self._cancel_chat()
        elif self._ptt_stop is not None:
            self._ptt_stop.set()
            if self._ptt_listener is not None:
                self._ptt_listener.stop()
        else:
            self._stop_speaking()
        return "break"

    @staticmethod
    def _move_focus(widget: tk.Widget, forward: bool) -> str:
        (widget.tk_focusNext() if forward else widget.tk_focusPrev()).focus_set()
        return "break"

    def _push_to_talk(self, *, diagnostic: Literal["microphone", "wake"] | None = None) -> None:
        if self._ptt_busy or self._chat_control is not None:
            if diagnostic:
                self.voice_test_label.configure(text="Wait for the current turn to finish.")
            return
        self._ptt_busy = True
        self._ptt_diagnostic = diagnostic
        self._ptt_stop = Event()
        self._stop_speaking()
        self.mic_button.configure(text="Starting mic…", state="disabled")
        if diagnostic:
            self.voice_test_label.configure(text="Opening the microphone…")
        if self._voice_thread is not None:
            self._stop_wake_worker()
        else:
            self._begin_ptt()

    def _begin_ptt(self) -> None:
        stop = self._ptt_stop
        if stop is None or stop.is_set():
            self._finish_ptt(None)
            return
        Thread(target=self._ptt_worker, args=(stop,), daemon=True).start()

    def _ptt_worker(self, stop: Event) -> None:
        listener = None
        try:
            listener = self._listener(stop)
            self._ptt_listener = listener
            prepare = getattr(listener, "prepare_capture", None)
            if prepare is not None:
                prepare()
            if stop.is_set():
                heard = None
            else:
                self._events.put(("ptt_listening", None))
                if self._ptt_diagnostic == "wake":
                    heard = listener.check_wake_phrase(self.settings.wake_phrase, self.settings.speech_timeout_seconds)
                else:
                    heard = listener.listen()
        except WindowsSpeechError as exc:
            result = None, str(exc)
        else:
            result = heard, ""
        finally:
            getattr(listener, "close", lambda: None)()
            self._ptt_listener = None
        self._events.put(("ptt_complete", (None, "") if stop.is_set() else result))

    def _finish_ptt(self, heard: str | WakePreview | None, error: str = "") -> None:
        cancelled = self._ptt_stop is not None and self._ptt_stop.is_set()
        self._ptt_stop = None
        self._ptt_busy = False
        diagnostic, self._ptt_diagnostic = self._ptt_diagnostic, None
        self.mic_button.configure(text="Talk")
        self._set_chat_controls(self._chat_control is not None)
        if self._chat_control is None:
            self._set_state(self._idle_state())
        if diagnostic:
            if error:
                text = f"Microphone problem. {error}"
            elif cancelled:
                text = "Voice test cancelled."
            elif isinstance(heard, WakePreview):
                if heard.matched:
                    text = f"Wake phrase matched: {self.settings.wake_phrase}."
                    if heard.command:
                        text += f" Command heard: {_short(heard.command, 220)}"
                elif heard.transcript:
                    text = f"Wake phrase did not match. Heard: {_short(heard.transcript, 220)}"
                else:
                    text = "Wake phrase did not match. Use Test microphone to check the input."
            else:
                text = (f"Heard: {_short(heard, 280)}" if isinstance(heard, str) and heard
                        else "No speech heard. Try speaking closer to the microphone.")
            self.voice_test_label.configure(text=text)
            self._resume_wake()
            return
        turn = _VoiceTurn()
        if not cancelled and isinstance(heard, str) and heard and self._start_chat(heard, speak=True, voice_turn=turn):
            self._ptt_reply = turn
            self._resume_wake()
            return
        if error:
            self.status_label.configure(text=f"Microphone problem. {error}")
        elif not cancelled and not heard:
            self.status_label.configure(text="I didn't catch that. Press Talk and try again.")
        self._resume_wake()

    def _resume_wake(self) -> None:
        if self._ptt_reply is not None:
            if not self._ptt_reply.done.is_set():
                self.root.after(100, self._resume_wake)
                return
            self._ptt_reply = None
        if self._wake_enabled and not self._ptt_busy and self._chat_control is None and self._voice_thread is None:
            self._start_voice_session(announce_briefing=False)

    def _say_loop(self) -> None:
        speech: WindowsSpeech | None = None
        while True:
            text, turn = self._say.get()
            if self._say_closing.is_set():
                return
            if text is None:
                if turn:
                    turn.done.set()
                self._events.put(("speech_done", None))
                continue
            self._events.put(("status", "YURI is speaking..."))
            try:
                speech = speech or self._speech()
                speech.speak(text)
            except WindowsSpeechError as exc:
                logging.warning("Could not speak reply: %s", exc)

    def _quick_command(self, command: str) -> None:
        self._start_chat(command)

    def _set_hermes_mode(self) -> None:
        enabled = self._hermes_mode.get()
        try:
            self.settings.set_hermes_enabled(enabled)
        except OSError as exc:
            self._hermes_mode.set(self.assistant.use_hermes)
            self._set_status(f"Could not save the chat backend: {exc}")
            return
        self.assistant.use_hermes = enabled
        self.hermes_status.configure(text=self._hermes_idle_text(), foreground=_MUTED)
        self._update_chat_route()

    def _update_chat_route(self) -> None:
        if self._hermes_mode.get():
            description = "Model replies use local Hermes, with local Ollama as a fallback."
        elif self._local_only.get():
            description = "Model replies use local Ollama."
        else:
            data = "Chat history and included memories" if self._use_memories.get() else "Chat messages"
            description = f"{data} may go to your configured cloud provider."
        self.chat_route.configure(text=description)

    def _hermes_idle_text(self) -> str:
        if not self.assistant.use_hermes:
            return "Hermes off"
        return "Hermes enabled · starts on the next message · local project tools"

    def _build_today_tab(self) -> None:
        tab = self.today_tab
        tab.columnconfigure((0, 1, 2), weight=1, uniform="dash")
        tab.rowconfigure(1, weight=3)
        tab.rowconfigure(2, weight=2)

        header = ttk.Frame(tab)
        header.grid(row=0, column=0, columnspan=3, sticky="ew", padx=5, pady=(0, 6))
        header.columnconfigure(0, weight=1)
        hour = datetime.now().hour
        part = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"
        name = user_name()
        ttk.Label(header, text=f"Good {part}{', ' + name if name else ''}.",
                  font=(_HUD_FONT, 20)).grid(row=0, column=0, sticky="w")
        self._summary_label = ttk.Label(header, text=f"{datetime.now():%A, %d %B} · checking mail...",
                                        style="Muted.TLabel")
        self._summary_label.grid(row=1, column=0, sticky="w")
        self._today_work = ttk.Label(header, style="Muted.TLabel")
        self._today_work.grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Button(header, text="Refresh", command=self._refresh_dashboard,
                   style="Chip.TButton").grid(row=0, column=1, rowspan=2, sticky="e")
        ttk.Button(header, text="Open tasks and reminders", command=lambda: self._select_tab(2),
                   style="Chip.TButton").grid(row=2, column=1, sticky="e")

        self._meetings_body, self._meetings_badge = self._card(tab, "MEETINGS", _AMBER, 1, 0)
        self._parcels_body, self._parcels_badge = self._card(tab, "DELIVERIES", _GREEN, 1, 1)
        weather_body, _badge = self._card(tab, "WEATHER", _CYAN, 1, 2)
        self._inbox_body, self._inbox_badge = self._card(tab, "INBOX", _CYAN, 2, 0, columnspan=2)
        briefing_body, _badge = self._card(tab, "BRIEFING", _MUTED, 2, 2)
        for body in (self._meetings_body, self._parcels_body, self._inbox_body):
            self._empty(body, "Loading...", "")

        self._weather_place = tk.Label(weather_body, text="", bg=_PANEL, fg=_MUTED, font=(_MONO_FONT, 9),
                                       anchor="w")
        self._weather_place.pack(fill="x")
        self._weather_temp = tk.Label(weather_body, text="", bg=_PANEL, fg=_TEXT,
                                      font=(_HUD_FONT, 32), anchor="w")
        self._weather_temp.pack(fill="x")
        self._weather_sky = tk.Label(weather_body, text="Checking...", bg=_PANEL, fg=_CYAN,
                                     font=("Segoe UI", 11), anchor="w")
        self._weather_sky.pack(fill="x")
        self._weather_details = tk.Label(weather_body, text="", bg=_PANEL, fg=_MUTED,
                                         font=("Segoe UI", 9), anchor="w", justify="left")
        self._wrap(self._weather_details)

        self.briefing_text = tk.Text(briefing_body, height=5, width=15, wrap="word", state="disabled",
                                     background=_PANEL, foreground=_MUTED, relief="flat",
                                     font=("Segoe UI", 9), highlightthickness=0, borderwidth=0)
        briefing_scroll = ttk.Scrollbar(briefing_body, orient="vertical", command=self.briefing_text.yview)
        briefing_scroll.pack(side="right", fill="y")
        self.briefing_text.pack(side="left", fill="both", expand=True)
        self.briefing_text.configure(yscrollcommand=briefing_scroll.set)
        self._set_text(self.briefing_text, build_daily_briefing(self.store).text)

    def _build_tasks_tab(self) -> None:
        lists = self.tasks_tab
        lists.columnconfigure(0, weight=1)
        lists.columnconfigure(1, weight=1)
        lists.rowconfigure(0, weight=1)
        tasks = ttk.Frame(lists, style="Panel.TFrame", padding=10)
        reminders = ttk.Frame(lists, style="Panel.TFrame", padding=10)
        tasks.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        reminders.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        self._build_task_controls(tasks)
        self._build_reminder_controls(reminders)

    def _build_task_controls(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(4, weight=1)
        ttk.Label(parent, text="Tasks", style="Panel.TLabel", foreground=_CYAN, font=(_HUD_FONT, 12)).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(parent, text="Task title", style="PanelMuted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(8, 2)
        )
        self.task_title_entry = ttk.Entry(parent)
        self.task_title_entry.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        task_form = ttk.Frame(parent, style="Panel.TFrame")
        task_form.grid(row=3, column=0, sticky="ew", pady=(0, 5))
        task_form.columnconfigure(0, weight=1)
        self.task_due_entry = ttk.Entry(task_form, width=15)
        self.task_due_entry.insert(0, "YYYY-MM-DD")
        self.task_due_entry.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        ttk.Button(task_form, text="Add", command=self._add_task).grid(row=0, column=1)
        self.task_list = tk.Listbox(
            parent,
            background=_PANEL,
            foreground=_TEXT,
            selectbackground="#24506a",
            relief="flat",
            highlightthickness=1,
            highlightbackground=_LINE,
            highlightcolor=_CYAN,
            height=5,
            font=("Segoe UI", 9),
        )
        self.task_list.grid(row=4, column=0, sticky="nsew")
        ttk.Button(
            parent, text="Complete selected", command=self._complete_task
        ).grid(row=5, column=0, sticky="e", pady=(6, 0))

    def _build_reminder_controls(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(5, weight=1)
        ttk.Label(parent, text="Reminders", style="Panel.TLabel", foreground=_CYAN, font=(_HUD_FONT, 12)).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(parent, text="Reminder title", style="PanelMuted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(8, 2)
        )
        self.reminder_title_entry = ttk.Entry(parent)
        self.reminder_title_entry.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        reminder_form = ttk.Frame(parent, style="Panel.TFrame")
        reminder_form.grid(row=3, column=0, sticky="ew", pady=(0, 5))
        reminder_form.columnconfigure(0, weight=1)
        self.reminder_time_entry = ttk.Entry(reminder_form)
        self.reminder_time_entry.insert(0, "YYYY-MM-DD HH:MM")
        self.reminder_time_entry.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        ttk.Button(reminder_form, text="Add", command=self._add_reminder).grid(
            row=0, column=1,
        )
        recurrence = ttk.Frame(parent, style="Panel.TFrame")
        recurrence.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(recurrence, text="Repeat", style="PanelMuted.TLabel").pack(side="left", padx=(0, 6))
        self.reminder_repeat = ttk.Combobox(
            recurrence, state="readonly", values=("Once", "Every day", "Weekdays", "Weekly (start day)"),
            width=23,
        )
        self.reminder_repeat.current(0)
        self.reminder_repeat.pack(side="left", fill="x", expand=True)
        self.reminder_list = tk.Listbox(
            parent,
            background=_PANEL,
            foreground=_TEXT,
            selectbackground="#24506a",
            relief="flat",
            highlightthickness=1,
            highlightbackground=_LINE,
            highlightcolor=_CYAN,
            height=5,
            font=("Segoe UI", 9),
            exportselection=False,
        )
        self.reminder_list.grid(row=5, column=0, sticky="nsew")
        actions = ttk.Frame(parent, style="Panel.TFrame")
        actions.grid(row=6, column=0, sticky="e", pady=(6, 0))
        ttk.Button(actions, text="Snooze 10 min", command=self._snooze_reminder).pack(side="left", padx=(0, 6))
        ttk.Button(
            actions,
            text="Complete selected",
            command=self._complete_reminder,
        ).pack(side="left")

    def _build_memory_tab(self) -> None:
        tab = self.memory_tab
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        ttk.Label(tab, text="Memory", style="Page.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(
            tab,
            text="Saved notes are available to Chat when Include saved memories is selected.",
            style="Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 10))
        self.memory_list = tk.Listbox(
            tab,
            background=_PANEL,
            foreground=_TEXT,
            selectbackground="#24506a",
            highlightcolor=_CYAN,
            highlightbackground=_LINE,
            highlightthickness=1,
            exportselection=False,
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.memory_list.grid(row=2, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.memory_list.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        self.memory_list.configure(yscrollcommand=scroll.set)
        self.memory_list.bind("<<ListboxSelect>>", self._select_memory)
        self.memory_entry = ttk.Entry(tab)
        self.memory_entry.grid(row=3, column=0, sticky="ew", pady=10)
        buttons = ttk.Frame(tab)
        buttons.grid(row=4, column=0, sticky="e")
        ttk.Button(buttons, text="Save new", command=self._save_memory).grid(
            row=0, column=0, padx=(0, 6)
        )
        ttk.Button(buttons, text="Update selected", command=self._update_memory).grid(
            row=0, column=1, padx=(0, 6)
        )
        ttk.Button(buttons, text="Delete selected", command=self._delete_memory).grid(
            row=0, column=2
        )

    def _build_connections_tab(self) -> None:
        page = self.connections_tab
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        ttk.Label(page, text="Connections", style="Page.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 10))
        canvas = tk.Canvas(page, background=_BACKGROUND, highlightthickness=0, height=1, width=1,
                           takefocus=True)
        canvas.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        tab = ttk.Frame(canvas)
        interior = canvas.create_window(0, 0, window=tab, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(interior, width=event.width))
        tab.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        self._connections_canvas = canvas
        self._connections_focus = tab
        self.root.bind("<FocusIn>", self._scroll_focused_connection, add="+")
        self.root.bind("<MouseWheel>", self._scroll_connections, add="+")
        canvas.bind("<Down>", lambda _event: canvas.yview_scroll(1, "units"))
        canvas.bind("<Up>", lambda _event: canvas.yview_scroll(-1, "units"))
        canvas.bind("<Next>", lambda _event: canvas.yview_scroll(1, "pages"))
        canvas.bind("<Prior>", lambda _event: canvas.yview_scroll(-1, "pages"))
        tab.columnconfigure((0, 1), weight=1, uniform="systems")
        tab.rowconfigure(0, weight=1)
        left = ttk.Frame(tab, style="Panel.TFrame", padding=16)
        right = ttk.Frame(tab, style="Panel.TFrame", padding=16)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        for frame in (left, right):
            frame.columnconfigure(0, weight=1)

        def heading(parent: ttk.Frame, row: int, text: str) -> None:
            ttk.Label(parent, text=text, style="Panel.TLabel", foreground=_CYAN,
                      font=(_HUD_FONT, 13)).grid(row=row, column=0, sticky="w", pady=(0, 2))

        def hint(parent: ttk.Frame, row: int, text: str) -> ttk.Label:
            label = ttk.Label(parent, text=text, style="PanelMuted.TLabel", wraplength=440,
                              justify="left", font=("Segoe UI", 9))
            label.grid(row=row, column=0, sticky="w", pady=(0, 6))
            # Wrap to the column's real width so nothing is clipped at any window size.
            parent.bind("<Configure>", lambda e, lb=label: lb.configure(wraplength=max(200, e.width - 36)), add="+")
            return label

        def buttons(parent: ttk.Frame, row: int, *specs: tuple[str, Any, str]) -> list[ttk.Button]:
            frame = ttk.Frame(parent, style="Panel.TFrame")
            frame.grid(row=row, column=0, sticky="w", pady=(2, 4))
            controls = []
            for column, (text, command, style) in enumerate(specs):
                button = ttk.Button(frame, text=text, command=command, style=style)
                button.grid(row=0, column=column, padx=(0, 6))
                controls.append(button)
            return controls

        # Left: mail + calendar ------------------------------------------------------
        heading(left, 0, "MAIL & CALENDAR")
        self.google_label = hint(left, 1, "Checking...")
        hint(left, 2, "Gmail address")
        self.mail_address_entry = ttk.Entry(left)
        self.mail_address_entry.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        hint(left, 4, "Gmail app password (16 letters — not your normal password)")
        self.app_password_entry = ttk.Entry(left, show="•")
        self.app_password_entry.grid(row=5, column=0, sticky="ew", pady=(0, 4))
        buttons(left, 6,
                ("Connect mail", self._connect_mail, "Accent.TButton"),
                ("Get app password ↗", lambda: webbrowser.open(APP_PASSWORD_PAGE), "TButton"))
        hint(left, 7, "Calendar private link (Google Calendar → Settings → your calendar → "
                      "“Secret address in iCal format”; Outlook and iCloud .ics links work too)")
        self.calendar_entry = ttk.Entry(left, show="•")
        self.calendar_entry.grid(row=8, column=0, sticky="ew", pady=(0, 4))
        buttons(left, 9,
                ("Connect calendar", self._connect_calendar, "Accent.TButton"),
                ("Settings ↗",
                 lambda: webbrowser.open("https://calendar.google.com/calendar/r/settings"), "TButton"),
                ("Disconnect", self._forget_quick, "TButton"))
        self.quick_label = hint(left, 10, "Read-only: YURI sees subjects, senders and events — "
                                          "never email bodies, and it can't send or delete.")
        ttk.Separator(left).grid(row=11, column=0, sticky="ew", pady=10)
        hint(left, 12, "Advanced: Google Cloud OAuth (needs your account added as a test user)")
        buttons(left, 13,
                ("Connect with OAuth", self._connect_google, "TButton"),
                ("Remove OAuth", self._disconnect_google, "TButton"))
        ttk.Separator(left).grid(row=14, column=0, sticky="ew", pady=10)
        heading(left, 15, "LOCAL DATA")
        hint(left, 16, "Backups and chat exports are private files. Restore creates a separate database.")
        self.data_buttons = buttons(left, 17, ("Back up data…", self._backup_data, "TButton"),
                                    ("Restore backup…", self._restore_data, "TButton"))
        self.data_buttons += buttons(left, 18, ("Export current chat…", self._export_chat, "TButton"))
        self.data_status = hint(left, 19, "")

        # Right: AI + voice ------------------------------------------------------------
        heading(right, 0, "INTELLIGENCE")
        self.model_label = hint(right, 1, f"Ollama · {self.settings.model} · Checking...")
        hint(right, 2, "Optional cloud chat sends conversation context and any included saved memories.")
        self.api_provider = ttk.Combobox(right, values=list(PROVIDERS), state="readonly")
        self.api_provider.current(0)
        self.api_provider.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.api_key_entry = ttk.Entry(right, show="•")
        self.api_key_entry.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        self.api_model_entry = ttk.Entry(right)
        self.api_model_entry.grid(row=5, column=0, sticky="ew", pady=(0, 4))
        self.api_model_entry.insert(0, PROVIDERS[self.api_provider.get()][1])
        self.api_provider.bind("<<ComboboxSelected>>", self._provider_changed)
        buttons(right, 6,
                ("Save API key", self._save_api, "Accent.TButton"),
                ("Get a key ↗", lambda: webbrowser.open(PROVIDERS[self.api_provider.get()][2]), "TButton"),
                ("Remove key", self._forget_api, "TButton"))
        self.api_label = hint(right, 7, "Key is stored in Windows Credential Manager. Chats sent "
                                        "to the provider while this is on.")
        try:
            saved = ApiClient.load()
        except (GoogleIntegrationError, ValueError, KeyError):
            saved = None
        if saved is not None:
            backup = f", backup {saved.backup_model}" if saved.backup_model else ""
            self.api_label.configure(text=f"Connected · {saved.model}{backup}. Used first while online; "
                                          "local model offline.", foreground=_GREEN)
        ttk.Separator(right).grid(row=8, column=0, sticky="ew", pady=10)
        heading(right, 9, "VOICE")
        hint(right, 10, f"{self.settings.speech_voice} · say “{self.settings.wake_phrase}”, "
                        "press Talk, or Ctrl+Alt+Y. Esc stops a reply or speech.")
        buttons(right, 11, ("Test speaker", self._test_voice, "TButton"),
                ("Test microphone", lambda: self._push_to_talk(diagnostic="microphone"), "TButton"))
        buttons(right, 12, ("Test wake phrase", lambda: self._push_to_talk(diagnostic="wake"), "TButton"),
                ("Run diagnostics", self._run_diagnostics, "Accent.TButton"))
        self.voice_test_label = hint(right, 13, "Voice tests show what YURI heard.")
        ttk.Separator(right).grid(row=14, column=0, sticky="ew", pady=10)
        heading(right, 15, "Images")
        buttons(right, 16, ("Open Images", lambda: self._select_tab(5), "TButton"))

    def _scroll_connections(self, event: tk.Event) -> None:
        if str(event.widget).startswith(str(self._connections_canvas)):
            self._connections_canvas.yview_scroll(-int(event.delta / 120), "units")

    def _scroll_focused_connection(self, event: tk.Event) -> None:
        widget = event.widget
        if not str(widget).startswith(str(self._connections_focus)):
            return
        canvas = self._connections_canvas
        top = widget.winfo_rooty() - canvas.winfo_rooty()
        bottom = top + widget.winfo_height()
        available = canvas.winfo_height()
        scroll_region = canvas.bbox("all")
        if scroll_region and (top < 0 or bottom > available):
            origin = canvas.canvasy(0)
            adjustment = top if top < 0 else bottom - available
            canvas.yview_moveto((origin + adjustment) / max(1, scroll_region[3]))

    def _run_diagnostics(self) -> None:
        self._select_tab(0)
        self._append_message("YURI", "Running diagnostics on every system. One moment...", "assistant")
        self._set_state("thinking")

        def worker() -> None:
            from yuri.doctor import format_report, run_checks

            report = format_report(run_checks(self.settings, self.assistant))
            self._events.put(("diagnostics", report))

        Thread(target=worker, daemon=True).start()

    def _data_file(self, title: str, name: str, *, text_file: bool = False) -> str:
        extension = ".txt" if text_file else ".sqlite3"
        filetype = "Text" if text_file else "SQLite database"
        return filedialog.asksaveasfilename(parent=self.root, title=title, initialfile=name,
                                            defaultextension=extension, confirmoverwrite=False,
                                            filetypes=[(filetype, f"*{extension}"), ("All files", "*.*")])

    def _backup_data(self) -> None:
        filename = self._data_file("Back up YURI data", f"YURI-backup-{date.today()}.sqlite3")
        if filename:
            self._run_data_action(lambda: copy_database(self.store.database_path, Path(filename)),
                                  f"Backup saved to {filename}.")

    def _restore_data(self) -> None:
        backup = filedialog.askopenfilename(parent=self.root, title="Choose a YURI backup",
                                             filetypes=[("SQLite database", "*.sqlite3 *.db"), ("All files", "*.*")])
        if not backup:
            return
        filename = self._data_file("Restore to a new database file", f"YURI-restored-{date.today()}.sqlite3")
        if filename:
            self._run_data_action(lambda: copy_database(Path(backup), Path(filename)),
                                  f"Restored to {filename}. Quit YURI, then start it with YURI_DB_PATH set to this file.")

    def _export_chat(self) -> None:
        conversation_id = self.conversation_id
        filename = self._data_file("Export current chat", f"YURI-chat-{conversation_id}.txt", text_file=True)
        if filename:
            self._run_data_action(lambda: export_conversation(self.store, conversation_id, Path(filename)),
                                  f"Chat exported to {filename}.")

    def _run_data_action(self, action: Callable[[], None], success: str) -> None:
        if self._data_running:
            return
        self._data_running = True
        self.data_status.configure(text="Working…", foreground=_MUTED)
        for button in self.data_buttons:
            button.state(["disabled"])

        def worker() -> None:
            try:
                action()
            except (OSError, ValueError, sqlite3.Error) as exc:
                self._events.put(("data_status", (False, str(exc))))
            else:
                self._events.put(("data_status", (True, success)))

        Thread(target=worker).start()

    def _provider_changed(self, _event: Any) -> None:
        self.api_model_entry.delete(0, "end")
        self.api_model_entry.insert(0, PROVIDERS[self.api_provider.get()][1])

    def _connect_mail(self) -> None:
        address, password = self.mail_address_entry.get().strip(), self.app_password_entry.get()
        self.quick_label.configure(text="Signing in to Gmail...", foreground=_MUTED)
        self._run_setup("quick_status", lambda: QuickServices.save(address=address, app_password=password),
                        f"Mail connected: {address}")

    def _connect_calendar(self) -> None:
        url = self.calendar_entry.get().strip()
        self.quick_label.configure(text="Checking the calendar link...", foreground=_MUTED)
        self._run_setup("quick_status", lambda: QuickServices.save(calendar_url=url), "Calendar connected.")

    def _forget_quick(self) -> None:
        QuickServices.forget()
        self.quick_label.configure(text="Quick connect removed.", foreground=_MUTED)
        self._refresh_google_status()

    def _save_api(self) -> None:
        provider, key, model = self.api_provider.get(), self.api_key_entry.get(), self.api_model_entry.get()
        self.api_label.configure(text="Checking the key...", foreground=_MUTED)
        self._run_setup("api_status", lambda: ApiClient.save(provider, key, model),
                        f"{provider} connected · {model or PROVIDERS[provider][1]}")

    def _forget_api(self) -> None:
        ApiClient.forget()
        self.assistant.reset_cloud()
        self.api_label.configure(text="Chat API key removed. Routing uses your Ollama settings.", foreground=_MUTED)

    def _run_setup(self, kind: str, action: Any, success: str) -> None:
        """Run a slow connect/verify step off the UI thread and report the result."""
        def worker() -> None:
            try:
                action()
            except (GoogleIntegrationError, OllamaError, OSError, ValueError) as exc:
                self._events.put((kind, (False, str(exc))))
            else:
                self._events.put((kind, (True, success)))

        Thread(target=worker, daemon=True).start()

    def _render_history(self) -> None:
        self._set_text(self.transcript, "")
        messages = self.store.conversation_messages(self.conversation_id)
        if not messages:
            self._append_transcript("How can I help today?\n\n"
                                    "Ask a question, add a task, or set a reminder.\n"
                                    "Press Enter to send, or use Talk to speak.", "intro")
        for message in messages:
            tag = "user" if message.role == "user" else "assistant"
            self._append_message("You" if tag == "user" else "YURI", message.content, tag)
        self._empty_chat = not messages
        self.transcript.see("end")

    def _append_message(self, name: str, text: str | None, tag: str) -> None:
        """Write a speaker header; the body follows unless it will be streamed in."""
        self._append_transcript(f"{name}\n", tag)
        if text is not None:
            self._append_transcript(f"{text}\n", f"{tag}_body")

    def _append_transcript(self, text: str, tag: str | None = None) -> None:
        follow = self.transcript.yview()[1] >= 0.995
        self.transcript.configure(state="normal")
        self.transcript.insert("end", text, tag or ())
        if follow:
            self.transcript.see("end")
        self.transcript.configure(state="disabled")

    def _set_text(self, widget: tk.Text, value: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")

    def _send_message(self) -> None:
        if self._start_chat(self.message_entry.get()):
            self.message_entry.delete(0, "end")

    def _start_chat(self, prompt: str, *, speak: bool = False, voice_turn: _VoiceTurn | None = None) -> bool:
        prompt = prompt.strip()
        if self._chat_control is not None or not prompt:
            return False
        self._stop_speaking()
        control = ReplyControl(
            status=lambda value: self._events.put(("chat_status", (control, value))),
            activity=lambda value: self._events.put(("chat_activity", (control, value))),
            approve=lambda path, diff: self._request_review(control, path, diff),
        )
        self._chat_control = control
        self._chat_has_text = False
        self._voice_turn = voice_turn
        self._speak_reply = speak
        self._say_pending = ""
        if self._empty_chat:
            self._set_text(self.transcript, "")
            self._empty_chat = False
        self.transcript.see("end")
        self._append_message("You", prompt, "user")
        self._set_state("thinking")
        self._set_chat_controls(True)
        self.chat_status.configure(text="Preparing reply…", foreground=_CYAN)
        Thread(target=self._stream_chat,
               args=(self.conversation_id, prompt, control, self._use_memories.get(), self._local_only.get()),
               daemon=True).start()
        return True

    def _stream_chat(self, conversation_id: int, prompt: str, control: ReplyControl,
                     include_memories: bool, local_only: bool) -> None:
        try:
            for chunk in self.assistant.stream_reply(conversation_id, prompt, control=control,
                                                     include_memories=include_memories, local_only=local_only):
                control.check()
                self._events.put(("chat_chunk", (control, chunk)))
            control.check()
        except ReplyCancelled:
            self._events.put(("chat_cancelled", (control, None)))
        except (OllamaError, OSError, ValueError, sqlite3.Error) as exc:
            self._events.put(("chat_error", (control, str(exc))))
        else:
            self._events.put(("chat_done", (control, control.source or "YURI")))

    def _set_chat_controls(self, busy: bool) -> None:
        for button in (self.send_button, self.new_button, self.history_button, self.hermes_button,
                       self.memories_button, self.local_only_button):
            button.state(["disabled"] if busy else ["!disabled"])
        self.mic_button.state(["disabled"] if busy or self._ptt_busy else ["!disabled"])
        self.cancel_button.state(["!disabled"] if busy else ["disabled"])

    def _cancel_chat(self) -> None:
        control = self._chat_control
        if control is None or control.cancelled.is_set():
            return
        control.cancel()
        if self._approval_dialog:
            self._finish_review(False)
        self._stop_speaking()
        if self.assistant.use_hermes and (not control.source or control.source.startswith("Hermes")):
            message = "Hermes · cancellation requested · waiting for the gateway"
            self.hermes_status.configure(text=message, foreground=_CYAN)
            self.chat_status.configure(text=message, foreground=_CYAN)
            self.cancel_button.state(["disabled"])
            return
        self._finish_cancelled_chat(control, "Reply cancelled in YURI. The model may still be finishing.")

    def _finish_cancelled_chat(self, control: ReplyControl, message: str) -> None:
        if self._chat_has_text:
            self._append_transcript("\n")
        self._append_transcript(f"{message}\n", "activity")
        if control.changed_files:
            applied = ", ".join(dict.fromkeys(control.changed_files))
            self._append_transcript(f"Edits applied before cancellation: {applied}\n", "activity")
        self.chat_status.configure(text=message, foreground=_MUTED)
        self._finish_chat()

    def _finish_chat(self) -> None:
        if self._voice_turn and not self._speak_reply:
            self._voice_turn.done.set()
        self._voice_turn = None
        self._speak_reply = False
        self._say_pending = ""
        self._chat_control = None
        self._set_chat_controls(False)
        self._set_state(self._idle_state())
        for notice in self._pending_chat_notices:
            self._show_chat_notice(notice)
        self._pending_chat_notices.clear()
        if self._ptt_reply is None:
            self._resume_wake()

    def _request_review(self, control: ReplyControl, path: str, diff: str) -> bool:
        review = _EditReview(path, diff)
        self._events.put(("chat_review", (control, review)))
        expires = time.monotonic() + 75
        while not review.done.wait(0.1):
            if control.cancelled.is_set() or time.monotonic() >= expires:
                self._events.put(("chat_review_expired", (control, review)))
                return False
        return review.approved and not control.cancelled.is_set()

    def _show_edit_review(self, review: _EditReview) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Review Hermes edit")
        dialog.transient(self.root)
        dialog.geometry("690x440")
        dialog.minsize(440, 300)
        frame = ttk.Frame(dialog, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, text="Approve this file edit?", style="Page.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(frame, text=review.path, style="Muted.TLabel", wraplength=405).grid(
            row=1, column=0, sticky="w", pady=(0, 8))
        diff = tk.Text(frame, wrap="word", background=_PANEL, foreground=_TEXT,
                       font=(_MONO_FONT, 10), padx=8, pady=6)
        diff.grid(row=2, column=0, sticky="nsew")
        diff.tag_configure("added", foreground=_GREEN)
        diff.tag_configure("removed", foreground=_RED)
        for line in review.diff.splitlines():
            tag = "added" if line.startswith("+") else "removed" if line.startswith("-") else ""
            diff.insert("end", line + "\n", tag)
        diff.configure(state="disabled")
        diff.bind("<Tab>", lambda _event: self._move_focus(diff, True))
        diff.bind("<Shift-Tab>", lambda _event: self._move_focus(diff, False))
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=diff.yview)
        scrollbar.grid(row=2, column=1, sticky="ns")
        diff.configure(yscrollcommand=scrollbar.set)
        actions = ttk.Frame(frame)
        actions.grid(row=3, column=0, columnspan=2, sticky="e", pady=(8, 0))
        decline = ttk.Button(actions, text="Decline", command=lambda: self._finish_review(False))
        decline.pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Approve edit", style="Accent.TButton",
                   command=lambda: self._finish_review(True)).pack(side="left")
        self._approval_dialog = (dialog, review)
        dialog.protocol("WM_DELETE_WINDOW", lambda: self._finish_review(False))
        dialog.bind("<Escape>", lambda _event: self._escape())
        dialog.grab_set()
        decline.focus_set()

    def _finish_review(self, approve: bool) -> None:
        if self._approval_dialog is None:
            return
        dialog, review = self._approval_dialog
        self._approval_dialog = None
        review.approved = approve
        review.done.set()
        dialog.destroy()

    def _new_conversation(self) -> None:
        if self._chat_control is not None:
            return
        self._open_conversation(self.store.create_conversation())

    def _open_conversation(self, conversation_id: int) -> None:
        self.conversation_id = conversation_id
        self._render_history()
        self._select_tab(0)
        self.chat_status.configure(text="Ready", foreground=_MUTED)
        self.message_entry.focus_set()

    def _show_history(self) -> None:
        if self._chat_control is not None:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Search conversations")
        dialog.transient(self.root)
        dialog.geometry("650x380")
        frame = ttk.Frame(dialog, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, text="Search saved messages", style="Page.TLabel").grid(row=0, column=0, sticky="w")
        query = tk.StringVar(master=dialog)
        search = ttk.Entry(frame, textvariable=query)
        search.grid(row=1, column=0, columnspan=2, sticky="ew", pady=8)
        results = ttk.Treeview(frame, columns=("title", "preview", "date"), show="headings", selectmode="browse")
        for name, title, width in (("title", "Conversation", 185), ("preview", "Message preview", 288),
                                   ("date", "Started", 95)):
            results.heading(name, text=title)
            results.column(name, width=width, minwidth=80)
        results.grid(row=2, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=results.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        results.configure(yscrollcommand=scroll.set)
        feedback = ttk.Label(frame, style="Muted.TLabel")
        feedback.grid(row=3, column=0, sticky="w", pady=(8, 0))

        def refresh(*_args: str) -> None:
            results.delete(*results.get_children())
            rows = self.store.search_conversations(query.get())
            for row in rows:
                created = datetime.fromisoformat(row.created_at).astimezone().strftime("%d %b %Y")
                results.insert("", "end", iid=str(row.id), values=(
                    _short(" ".join(row.title.split()), 44), " ".join(row.preview.split()), created,
                ))
            if rows:
                results.selection_set(str(rows[0].id))
                results.focus(str(rows[0].id))
            feedback.configure(text="Showing up to 100 conversations." if rows else "No conversations match.")

        def choose(_event=None) -> None:
            selected = results.selection()
            if selected and self._chat_control is None:
                dialog.destroy()
                self._open_conversation(int(selected[0]))

        ttk.Button(frame, text="Open conversation", style="Accent.TButton", command=choose).grid(
            row=3, column=0, sticky="e", pady=(8, 0))
        query.trace_add("write", refresh)
        refresh()
        results.bind("<Double-1>", choose)
        results.bind("<Return>", choose)
        search.bind("<Return>", choose)
        search.bind("<Down>", lambda _event: results.focus_set())
        dialog.bind("<Escape>", lambda _event: (dialog.destroy(), "break")[1])
        dialog.grab_set()
        search.focus_set()

    def _refresh_today(self) -> None:
        tasks = self.store.list_tasks()
        self._task_ids = [task.id for task in tasks]
        self.task_list.delete(0, "end")
        for task in tasks:
            due = f" · due {task.due_on}" if task.due_on else ""
            self.task_list.insert("end", f"[{task.id}] {task.title}{due}")

        reminders = self.store.list_reminders()
        today = datetime.now().astimezone()
        due = sum(bool(task.due_on and task.due_on <= today.date().isoformat()) for task in tasks)
        upcoming = sum(datetime.fromisoformat(reminder.remind_at).astimezone().date() <= today.date()
                       for reminder in reminders)
        task_label = "task" if len(tasks) == 1 else "tasks"
        reminder_label = "reminder" if upcoming == 1 else "reminders"
        self._today_work.configure(
            text=f"{len(tasks)} open {task_label} · {due} due by today · {upcoming} {reminder_label} through today"
        )
        selected = self.reminder_list.curselection()
        selected_id = self._reminder_ids[selected[0]] if selected else None
        self._reminder_ids = [reminder.id for reminder in reminders]
        self.reminder_list.delete(0, "end")
        for reminder in reminders:
            when = datetime.fromisoformat(reminder.remind_at).astimezone()
            detail = f" · {reminder.repeat.label}" if reminder.repeat else ""
            self.reminder_list.insert("end", f"[{reminder.id}] {when:%Y-%m-%d %H:%M} · {reminder.title}{detail}")
        if selected_id in self._reminder_ids:
            self.reminder_list.selection_set(self._reminder_ids.index(selected_id))

    def _add_task(self) -> None:
        title = self.task_title_entry.get().strip()
        try:
            due_on = _parse_due_date(self.task_due_entry.get())
            self.store.create_task(title, due_on)
        except ValueError as exc:
            messagebox.showerror("Could not add task", str(exc), parent=self.root)
            return
        self.task_title_entry.delete(0, "end")
        self.task_due_entry.delete(0, "end")
        self.task_due_entry.insert(0, "YYYY-MM-DD")
        self._refresh_today()

    def _complete_task(self) -> None:
        selected = self.task_list.curselection()
        if not selected:
            messagebox.showinfo("Tasks", "Select a task first.", parent=self.root)
            return
        self.store.complete_task(self._task_ids[selected[0]])
        self._refresh_today()

    def _add_reminder(self) -> None:
        title = self.reminder_title_entry.get().strip()
        try:
            remind_at = _parse_reminder_time(self.reminder_time_entry.get())
            repeat = None
            choice = self.reminder_repeat.current()
            if choice > 0:
                local_start = remind_at.astimezone()
                patterns = ("day", "weekday", WEEKDAYS[local_start.weekday()])
                repeat = ReminderSchedule(patterns[choice - 1], local_start.time().replace(microsecond=0))
                now = datetime.now().astimezone()
                if local_start <= now or not repeat.runs_on(local_start.date()):
                    remind_at = repeat.next_after(max(now, local_start))
            self.store.create_reminder(title, remind_at, repeat=repeat)
        except ValueError as exc:
            messagebox.showerror("Could not add reminder", str(exc), parent=self.root)
            return
        self.reminder_title_entry.delete(0, "end")
        self.reminder_time_entry.delete(0, "end")
        self.reminder_time_entry.insert(0, "YYYY-MM-DD HH:MM")
        self.reminder_repeat.current(0)
        self._refresh_today()

    def _complete_reminder(self) -> None:
        selected = self.reminder_list.curselection()
        if not selected:
            messagebox.showinfo("Reminders", "Select a reminder first.", parent=self.root)
            return
        self.store.complete_reminder(self._reminder_ids[selected[0]])
        self._refresh_today()

    def _snooze_reminder(self) -> None:
        selected = self.reminder_list.curselection()
        if not selected:
            messagebox.showinfo("Reminders", "Select a reminder first.", parent=self.root)
            return
        reminder_id = self._reminder_ids[selected[0]]
        when = datetime.now(timezone.utc) + timedelta(minutes=10)
        if self.store.snooze_reminder(reminder_id, when):
            self._set_status(f"Reminder {reminder_id} snoozed for 10 minutes.")
        self._refresh_today()

    def _refresh_memories(self) -> None:
        memories = self.store.list_memories()
        self._memory_ids = [memory.id for memory in memories]
        self.memory_list.delete(0, "end")
        for memory in memories:
            self.memory_list.insert("end", f"[{memory.id}] {memory.content}")

    def _select_memory(self, _event: tk.Event) -> None:
        selected = self.memory_list.curselection()
        if not selected:
            return
        memory = self.store.list_memories()[selected[0]]
        self.memory_entry.delete(0, "end")
        self.memory_entry.insert(0, memory.content)

    def _save_memory(self) -> None:
        try:
            self.store.remember(self.memory_entry.get())
        except ValueError as exc:
            messagebox.showerror("Could not save memory", str(exc), parent=self.root)
            return
        self.memory_entry.delete(0, "end")
        self._refresh_memories()

    def _update_memory(self) -> None:
        selected = self.memory_list.curselection()
        if not selected:
            messagebox.showinfo("Memory", "Select a memory first.", parent=self.root)
            return
        memory_id = self._memory_ids[selected[0]]
        try:
            updated = self.store.update_memory(memory_id, self.memory_entry.get())
        except ValueError as exc:
            messagebox.showerror("Could not update memory", str(exc), parent=self.root)
            return
        if updated:
            self._refresh_memories()

    def _delete_memory(self) -> None:
        selected = self.memory_list.curselection()
        if not selected:
            messagebox.showinfo("Memory", "Select a memory first.", parent=self.root)
            return
        memory_id = self._memory_ids[selected[0]]
        if not messagebox.askyesno(
            "Delete memory",
            "Delete this saved memory? This cannot be undone.",
            parent=self.root,
        ):
            return
        self.store.delete_memory(memory_id)
        self.memory_entry.delete(0, "end")
        self._refresh_memories()

    def _check_model(self) -> None:
        Thread(target=self._check_model_worker, daemon=True).start()
        self.root.after(30000, self._check_model)

    def _check_model_worker(self) -> None:
        if self.assistant.use_hermes:
            self._events.put(("hermes_health", self.assistant.hermes.is_running()))
        try:
            models = self.assistant.client.list_models()
        except OllamaError as exc:
            self._events.put(("model_status", f"Local model offline · {exc}"))
            return
        if model_installed(self.settings.model, models):
            if not self._model_warmed:
                self._model_warmed = True
                self._events.put(("model_status", f"Loading {self.settings.model}..."))
                self._warm_model()
            cloud = self.assistant.cloud_client()
            text = f"Connected · local {self.settings.model}"
            if cloud is not None:
                text += f" · cloud {cloud.model} (used while online)"
        else:
            installed = ", ".join(models) or "no local models found"
            text = f"Model unavailable · {self.settings.model} · Installed: {installed}"
        self._events.put(("model_status", text))

    def _warm_model(self) -> None:
        try:
            on_gpu = self.assistant.client.warm()
            logging.info("Model %s loaded, %.1f GB on GPU.", self.settings.model, on_gpu / 1e9)
        except (OllamaError, OSError) as exc:
            logging.warning("Model warm-up failed: %s", exc)

    def _refresh_google_status(self) -> None:
        Thread(target=self._google_status_worker, daemon=True).start()

    def _google_status_worker(self) -> None:
        try:
            services = load_services()
        except GoogleIntegrationError as exc:
            self._events.put(("google_status", f"Unavailable · {exc}"))
            return
        if services is None:
            self._events.put(("google_status", "Not connected"))
            return
        try:
            account = services.account_email()
        except GoogleIntegrationError:
            account = "account unavailable offline"
        calendar = getattr(services, "calendar_url", True)
        source = "Gmail + calendar link" if calendar else "Gmail + meeting invites (add a calendar link for your full schedule)"
        self._events.put(("google_status", f"Connected · {account} · {source} · read-only"))

    def _connect_google(self) -> None:
        client_file = filedialog.askopenfilename(
            parent=self.root,
            title="Select Google OAuth Desktop client JSON",
            filetypes=(("Google OAuth client JSON", "*.json"), ("All files", "*.*")),
        )
        if not client_file:
            return
        self.google_label.configure(text="Connecting in your browser...")
        Thread(
            target=self._connect_google_worker,
            args=(Path(client_file),),
            daemon=True,
        ).start()

    def _connect_google_worker(self, client_file: Path) -> None:
        try:
            GoogleServices.connect(client_file)
        except (GoogleIntegrationError, OSError, ValueError) as exc:
            logging.warning("Google connection failed: %s", exc)
            self._events.put(("google_error", str(exc)))
            return
        self._events.put(("google_status", "Connected · read-only Gmail and Calendar"))

    def _disconnect_google(self) -> None:
        if not messagebox.askyesno(
            "Disconnect Google",
            "Remove YURI's saved Google authorization from Windows Credential Manager?",
            parent=self.root,
        ):
            return
        Thread(target=self._disconnect_google_worker, daemon=True).start()

    def _disconnect_google_worker(self) -> None:
        try:
            removed = GoogleServices.disconnect()
        except (GoogleIntegrationError, OSError) as exc:
            self._events.put(("google_error", str(exc)))
            return
        self._events.put(
            ("google_status", "Not connected" if removed else "No saved authorization")
        )

    def _test_voice(self) -> None:
        if self._speaker_preview_stop is not None:
            return
        if self._voice_thread and self._voice_thread.is_alive():
            messagebox.showinfo(
                "Voice test",
                "Stop listening before testing the voice.",
                parent=self.root,
            )
            return
        stop = Event()
        self._speaker_preview_stop = stop
        self.status_label.configure(text="Testing speech voice...")
        Thread(target=self._test_voice_worker, args=(stop,), daemon=True).start()

    def _test_voice_worker(self, stop: Event) -> None:
        error = ""
        try:
            speech = self._speech(stop)
            speech.speak("Voice systems online. I am YURI. How may I assist you?")
        except WindowsSpeechError as exc:
            error = str(exc)
        self._events.put(("speaker_preview_finished", (stop, error)))

    def _start_voice_session(self, announce_briefing: bool = True) -> None:
        if not self._wake_enabled or self._ptt_busy or self._ptt_reply is not None or self._voice_thread is not None:
            return
        stop_event = Event()
        self._voice_stop_event = stop_event
        self.voice_button.configure(text="Stop listening")
        if announce_briefing:
            self._set_status("Preparing today's briefing...")
        self._voice_thread = Thread(
            target=self._voice_worker,
            args=(stop_event, announce_briefing),
            daemon=True,
        )
        self._voice_thread.start()

    def _startup_briefing(self) -> DailyBriefing:
        google_services = None
        google_error = None
        online = network.is_online(max_age=0)
        if online:
            try:
                google_services = load_services()
            except GoogleIntegrationError as exc:
                google_error = str(exc)
                logging.warning("Google integration unavailable: %s", exc)
        else:
            google_error = "offline"
        briefing = build_daily_briefing(self.store, user_name=user_name(), google_services=google_services,
                                         google_error=google_error)
        if online:
            self._online_update_sent = True
            extra, spoken_extra = skills.weather(), ""
        else:
            extra = "Online services are unavailable. Local commands and saved information are available."
            spoken_extra = " We're offline for now."
        return replace(briefing, text=briefing.text + "\n" + extra, spoken=briefing.spoken + spoken_extra)

    def _voice_worker(self, stop_event: Event, announce_briefing: bool) -> None:
        speech: Any = None
        try:
            briefing = self._startup_briefing() if announce_briefing else None
            if briefing:
                self._events.put(("briefing", briefing))
            if stop_event.is_set():
                return
            speech = self._listener(stop_event)
            self._voice_listener = speech
            if stop_event.is_set():
                return
            session = VoiceSession(
                self.assistant,
                speech,
                self.settings.wake_phrase,
                on_status=lambda text: self._events.put(("status", text)),
                on_response=lambda text: self._show_voice_notice(text, briefing),
                startup_briefing=briefing,
                stop_event=stop_event,
                announcements=self._announcements,
                user_name=user_name(),
                on_turn=lambda text: self._desktop_voice_turn(text, stop_event),
                handle_reminders=False,
                on_wake=lambda: self._events.put(("wake_detected", stop_event)),
            )
            session.run_wake_word(self.conversation_id)
        except (
            OllamaError,
            WindowsSpeechError,
            OSError,
            ValueError,
            sqlite3.Error,
        ) as exc:
            logging.warning("Voice session unavailable: %s", exc)
            self._events.put(("voice_error", str(exc)))
        finally:
            getattr(speech, "close", lambda: None)()  # release the microphone
            self._voice_listener = None
            self._events.put(("voice_stopped", stop_event))

    def _toggle_voice(self) -> None:
        self._wake_enabled = not self._wake_enabled
        if not self._wake_enabled:
            self._stop_wake_worker()
            if self._voice_turn and self._ptt_reply is None:
                self._cancel_chat()
            self.status_label.configure(text="Wake listening off.")
            self.voice_button.configure(text="Start listening")
            return
        self.voice_button.configure(text="Stop listening")
        self._resume_wake()

    def _stop_wake_worker(self) -> None:
        if self._voice_stop_event:
            self._voice_stop_event.set()
        if self._voice_listener is not None:
            self._voice_listener.stop()

    def _show_voice_notice(self, text: str, briefing: DailyBriefing | None) -> None:
        if briefing is None or text != briefing.text:
            self._events.put(("voice_response", text))

    def _desktop_voice_turn(self, prompt: str, stop_event: Event) -> bool:
        turn = _VoiceTurn()
        self._events.put(("voice_turn", (prompt, turn, stop_event)))
        while not turn.done.wait(0.1):
            if stop_event.is_set():
                return False
        return turn.answered

    def _chat_event(self, kind: str, control: ReplyControl, value: Any) -> None:
        if control is not self._chat_control:
            return
        if control.cancelled.is_set() or kind == "chat_cancelled":
            if kind in {"chat_cancelled", "chat_done", "chat_error"}:
                message = control.hermes_stop or "Reply cancelled in YURI."
                if self.assistant.use_hermes:
                    self.hermes_status.configure(text=message, foreground=_MUTED)
                self._finish_cancelled_chat(control, message)
            return
        if kind == "chat_status":
            if value.startswith("Hermes ·"):
                self.hermes_status.configure(text=value, foreground=_RED if "unavailable" in value else _CYAN)
            self.chat_status.configure(text=value, foreground=_CYAN)
        elif kind == "chat_activity":
            self._append_transcript(f"{value}\n", "activity")
        elif kind == "chat_review":
            self._show_edit_review(value)
        elif kind == "chat_review_expired":
            if self._approval_dialog and self._approval_dialog[1] is value:
                self._finish_review(False)
        elif kind == "chat_chunk":
            if not self._chat_has_text:
                self._append_message("YURI", None, "assistant")
                self._chat_has_text = True
                self.chat_status.configure(text=f"Receiving reply · {control.source or 'YURI'}", foreground=_CYAN)
            self._append_transcript(str(value), "assistant_body")
            if self._speak_reply:
                sentences, self._say_pending = split_sentences(self._say_pending + str(value))
                for sentence in sentences:
                    self._say.put((sentence, self._voice_turn))
        elif kind == "chat_done":
            self._append_transcript("\n")
            if self._speak_reply:
                last, _rest = split_sentences(self._say_pending + "\n")
                for sentence in last:
                    self._say.put((sentence, self._voice_turn))
                if self._voice_turn:
                    self._voice_turn.answered = self._chat_has_text
                self._say.put((None, self._voice_turn))
            if self._chat_has_text:
                self.chat_status.configure(text=f"Answered by {value}", foreground=_MUTED)
            else:
                self.chat_status.configure(text="The model returned an empty reply. Try again.", foreground=_RED)
            self._finish_chat()
            self._refresh_today()
        elif kind == "chat_error":
            self._append_transcript(f"\nYURI could not answer. {value}\n", "error")
            if control.hermes_stop:
                self._append_transcript(f"{control.hermes_stop}\n", "activity")
            if control.changed_files:
                applied = ", ".join(dict.fromkeys(control.changed_files))
                self._append_transcript(f"Edits applied before the error: {applied}\n", "activity")
            if self.assistant.use_hermes and control.source.startswith("Hermes"):
                self.hermes_status.configure(text="Hermes · task failed", foreground=_RED)
            self.chat_status.configure(text="Reply failed", foreground=_RED)
            self._stop_speaking()
            self._finish_chat()

    def _drain_events(self) -> None:
        try:
            for _ in range(100):
                kind, value = self._events.get_nowait()
                if kind.startswith("chat_"):
                    self._chat_event(kind, *value)
                elif kind == "hermes_health":
                    if self.assistant.use_hermes and self._chat_control is None:
                        current = str(self.hermes_status.cget("text"))
                        if value and "unavailable" not in current and "complete" not in current:
                            self.hermes_status.configure(text="Hermes enabled · connected", foreground=_CYAN)
                        elif not value and "connected" in current:
                            self.hermes_status.configure(text=self._hermes_idle_text(), foreground=_MUTED)
                elif kind == "image_result":
                    self.images.finish(*value)
                elif kind == "image_saved":
                    self.images.finish_save(value)
                elif kind == "model_status":
                    self.model_label.configure(text=str(value))
                    self._set_link("CORE AI", str(value).startswith("Connected"))
                elif kind == "google_status":
                    self.google_label.configure(text=str(value))
                    self._set_link("GOOGLE", str(value).startswith("Connected") or None)
                elif kind == "google_error":
                    self.google_label.configure(text=f"Connection failed · {value}")
                    self._set_link("GOOGLE", False)
                    messagebox.showerror("Google connection failed", str(value), parent=self.root)
                elif kind == "briefing":
                    briefing = value
                    if isinstance(briefing, DailyBriefing):
                        self._set_text(self.briefing_text, briefing.text)
                elif kind == "voice_response":
                    self._show_chat_notice(str(value))
                elif kind == "voice_turn":
                    prompt, turn, stop = value
                    if stop.is_set() or not self._start_chat(prompt, speak=True, voice_turn=turn):
                        turn.done.set()
                    else:
                        self._select_tab(0)
                elif kind == "voice_error":
                    self.status_label.configure(text=f"Voice unavailable · {value}")
                    self.voice_button.configure(text="Start listening")
                    self._set_link("VOICE", False)
                elif kind == "speaker_preview_finished":
                    stop, error = value
                    self._speaker_preview_stop = None
                    if not stop.is_set():
                        self.status_label.configure(text=f"Speaker test failed · {error}" if error else
                                                    "Speaker test completed.")
                elif kind == "voice_stopped":
                    self._voice_thread = None
                    self._voice_stop_event = None
                    if self._ptt_busy:
                        self._begin_ptt()
                    elif value.is_set() and self._wake_enabled:
                        self._resume_wake()
                    else:
                        self._wake_enabled = False
                        self.voice_button.configure(text="Start listening")
                        if self._chat_control is None:
                            self._set_state("offline")
                        if value.is_set():
                            self._set_link("VOICE", None)
                elif kind == "status":
                    self._set_status(str(value))
                elif kind == "network":
                    self._network_changed(bool(value))
                elif kind == "announce":
                    self._announce(str(value))
                elif kind == "ptt_listening":
                    self.mic_button.configure(text="Listening…")
                    if self._ptt_diagnostic:
                        instruction = (f"Say “{self.settings.wake_phrase}” followed by a short request."
                                       if self._ptt_diagnostic == "wake" else "Speak a short sentence now.")
                        self.voice_test_label.configure(text=instruction)
                        self._set_state("listening")
                    else:
                        self._set_status("Listening for your request…")
                elif kind == "ptt_complete":
                    self._finish_ptt(*value)
                elif kind == "diagnostics":
                    self._append_message("YURI", str(value), "assistant")
                    self._set_state(self._idle_state())
                    self.status_label.configure(text="Diagnostics finished.")
                elif kind == "speech_done":
                    self._set_state(self._idle_state())
                elif kind == "quick_status":
                    ok, message = value
                    self.quick_label.configure(text=message, foreground=_GREEN if ok else _RED)
                    if ok:
                        self.app_password_entry.delete(0, "end")
                        self._refresh_google_status()
                        Thread(target=self._google_alerts_worker, daemon=True).start()
                elif kind == "api_status":
                    ok, message = value
                    self.api_label.configure(text=message, foreground=_GREEN if ok else _RED)
                    if ok:
                        self.api_key_entry.delete(0, "end")
                        self.assistant.reset_cloud()
                elif kind == "data_status":
                    ok, message = value
                    self._data_running = False
                    self.data_status.configure(text=message, foreground=_GREEN if ok else _RED)
                    for button in self.data_buttons:
                        button.state(["!disabled"])
                elif kind == "dashboard":
                    self._show_dashboard(value)
                elif kind == "dashboard_error":
                    self._summary_label.configure(text=str(value))
                elif kind == "weather":
                    self._show_weather(value)
                elif kind == "weather_error":
                    self._weather_sky.configure(text=str(value))
                elif kind == "summon":
                    self._summon()
                    self.message_entry.focus_force()
                elif kind == "wake_detected" and value is self._voice_stop_event and not value.is_set():
                    self._summon()
                elif kind == "alert":
                    self.root.bell()
                    self._summon()
                    self._announce(str(value))
        except queue.Empty:
            pass
        finally:
            if not self._say_closing.is_set():
                self.root.after(100 if self._events.empty() else 10, self._drain_events)

    def _close_window(self) -> None:
        if self._wake_enabled:
            self.root.iconify()
        else:
            self.close()

    def close(self) -> None:
        self._wake_enabled = False
        self._stop_wake_worker()
        if self._ptt_stop is not None:
            self._ptt_stop.set()
        if self._ptt_listener is not None:
            self._ptt_listener.stop()
        self._cancel_chat()
        self._stop_speaking()
        self._say_closing.set()
        self._say.put((None, None))
        self.root.destroy()
        self.assistant.hermes.close()


_instance_mutex = None


def _already_running() -> bool:
    global _instance_mutex
    if sys.platform != "win32":
        return False
    import ctypes

    from ctypes import wintypes

    create_mutex = ctypes.windll.kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    _instance_mutex = create_mutex(None, False, "Local\\YURI-desktop")
    return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS


def _show_existing_window() -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user32.FindWindowW.restype = wintypes.HWND
    hwnd = user32.FindWindowW(None, _WINDOW_TITLE)
    if hwnd:
        user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)


def main() -> None:
    background = "--background" in sys.argv[1:]
    log_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Yuri"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        filename=log_dir / "yuri.log",
        encoding="utf-8",
        force=True,  # `yuri --desktop` configures console logging first
    )
    # pythonw has no console, so every crash must land in the log file.
    sys.excepthook = lambda *exc: logging.critical("YURI crashed", exc_info=exc)
    import threading

    threading.excepthook = lambda args: logging.error(
        "Background task failed", exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
    )
    if _already_running():
        # A second copy would fight the first for the microphone; show the first instead.
        logging.info("YURI is already running; bringing its window forward.")
        if not background:
            _show_existing_window()
        return
    logging.info("YURI starting.")
    root = tk.Tk()
    root.report_callback_exception = lambda *exc: logging.error("UI action failed", exc_info=exc)
    try:
        settings = Settings.from_env()
        YuriDesktopApp(root, settings, background=background)
    except Exception as exc:  # top-level boundary: log and tell the user instead of vanishing
        logging.exception("YURI desktop could not start.")
        messagebox.showerror(
            "YURI could not start",
            f"{exc}\n\nDetails are in {log_dir / 'yuri.log'}",
            parent=root,
        )
        root.destroy()
        return
    root.mainloop()
    logging.info("YURI closed.")


if __name__ == "__main__":
    main()
