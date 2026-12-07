"""Opt-in conversational voice loop for the terminal and desktop assistant."""

from __future__ import annotations

import queue
import random
import re
from collections.abc import Callable, Iterable
from threading import Event

from yuri.ai.ollama import OllamaError
from yuri.assistant import Assistant
from yuri.briefing import DailyBriefing
from yuri.voice.windows_speech import WindowsSpeech, WindowsSpeechError

StatusCallback = Callable[[str], None]

# A sentence ends at . ! ? or a newline followed by space; "3.5" or "e.g." mid-word don't split.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")


def split_sentences(text: str) -> tuple[list[str], str]:
    """(complete sentences ready to speak, unfinished remainder)."""
    parts = _SENTENCE_END.split(text)
    done = [_speakable(part) for part in parts[:-1]]
    return [part for part in done if part], parts[-1]


def _speakable(text: str) -> str:
    return re.sub(r"[*#`_>|]+", "", text).strip(" -")  # markdown reads badly aloud


class VoiceSession:
    def __init__(
        self,
        assistant: Assistant,
        speech: WindowsSpeech,
        wake_phrase: str,
        on_status: StatusCallback = print,
        on_response: StatusCallback | None = None,
        startup_briefing: DailyBriefing | None = None,
        stop_event: Event | None = None,
        continuous: bool = False,
        announcements: queue.Queue[str] | None = None,
        user_name: str = "",
        on_turn: Callable[[str], bool] | None = None,
        handle_reminders: bool = True,
        on_wake: Callable[[], None] | None = None,
    ) -> None:
        self.assistant = assistant
        self.speech = speech
        self.wake_phrase = wake_phrase
        self.on_status = on_status
        self.on_response = on_response or (lambda _: None)
        self.startup_briefing = startup_briefing
        self.stop_event = stop_event or Event()
        self.continuous = continuous
        # Other threads queue text here so it is spoken between turns, never over the mic.
        self.announcements = announcements or queue.Queue()
        self._answered = False  # whether the last turn produced a spoken answer
        self.user_name = user_name
        self.on_turn = on_turn
        self.handle_reminders = handle_reminders
        self.on_wake = on_wake

    def run_wake_word(self, conversation_id: int) -> None:
        self._speak_startup_briefing()
        self.on_status(
            f"Microphone active; listening locally for '{self.wake_phrase}'. "
            "Press Ctrl+C to stop."
        )
        while not self.stop_event.is_set():
            try:
                if not self._wake_cycle(conversation_id):
                    return
            except WindowsSpeechError as exc:
                # One bad clip or a mic hiccup must not switch hands-free mode off.
                self.on_status(f"Voice problem: {exc} Retrying...")
                self.stop_event.wait(2)

    def _wake_cycle(self, conversation_id: int) -> bool:
        self._announce_due_reminder()
        if self.stop_event.is_set():
            return False
        if self.speech.wait_for_wake_phrase(self.wake_phrase):
            if self.stop_event.is_set():
                return False
            if self.on_wake is not None:
                self.on_wake()
            # "Hey Yuri, what's the weather?" in one breath is answered directly.
            take = getattr(self.speech, "take_pending_command", None)
            command = take() if take else None
            if not command:
                self._speak(self._greeting())
            if not self._handle_turn(conversation_id, command):
                return False
            # Conversation mode: answer follow-ups without the wake phrase until silence.
            for _ in range(3):
                if not self._answered or self.stop_event.is_set():
                    break
                if not self._handle_turn(conversation_id):
                    return False
            self.on_status(f"Standing by for '{self.wake_phrase}'.")
        return True

    def run_continuous(self, conversation_id: int) -> None:
        """JARVIS-style continuous voice: always listening, no wake phrase needed."""
        self._speak_startup_briefing()
        self.on_status("JARVIS mode active. Always listening...")
        while not self.stop_event.is_set():
            self._announce_due_reminder()
            if self.stop_event.is_set():
                return
            if not self._handle_turn(conversation_id):
                return
            # After speaking, immediately go back to listening (continuous loop).
            self.on_status("Listening...")

    def run_push_to_talk(self, conversation_id: int) -> None:
        self._speak_startup_briefing()
        self.on_status("Push-to-talk active. Press Enter to record; Ctrl+C to stop.")
        while True:
            input()
            if not self._handle_turn(conversation_id):
                return

    def _speak_startup_briefing(self) -> None:
        if self.startup_briefing is None:
            return
        self.on_status("YURI is speaking today's briefing...")
        self.on_response(self.startup_briefing.text)
        # The full briefing is on screen; only a short summary is read aloud.
        self.speech.speak(self.startup_briefing.spoken or self.startup_briefing.text)
        if self.handle_reminders:
            self.assistant.store.mark_reminders_notified(self.startup_briefing.due_reminders)

    def _announce_due_reminder(self) -> None:
        while not self.announcements.empty():
            self._speak(self.announcements.get_nowait())
        if not self.handle_reminders:
            return
        reminders = self.assistant.store.claim_due_reminders(limit=1)
        if not reminders:
            return
        reminder = reminders[0]
        message = f"Reminder {reminder.id}. {reminder.title}."
        self.on_response(message)
        self.speech.speak(message)

    def _greeting(self) -> str:
        name = self.user_name
        options = (
            [f"Yes, {name}?", f"Hi {name}, how can I help?", f"I'm listening, {name}."]
            if name
            else ["Yes?", "How can I help?", "I'm listening."]
        )
        return random.choice(options)

    def _handle_turn(self, conversation_id: int, heard: str | None = None) -> bool:
        self._answered = False
        self.on_status("Listening for your request...")
        user_text = heard or self.speech.listen()
        if self.stop_event.is_set():
            return False
        if not user_text:
            if self.continuous:
                self.on_status("Listening...")
                return True
            self.on_status("No speech recognized. Listening again.")
            return True
        if user_text.casefold().strip(" .!?") in {
            "stop listening",
            "exit voice mode",
            "stop voice",
        }:
            self.on_status("Voice mode stopped.")
            return False
        if user_text.casefold().strip(" .!?") in {
            "stop speaking",
            "yuri stop",
            "be quiet",
        }:
            self.on_status("Interrupted. Listening...")
            return True

        if self.on_turn is not None:
            self._answered = self.on_turn(user_text)
            discard = getattr(self.speech, "discard_pending_audio", None)
            if discard is not None:
                discard()
            return not self.stop_event.is_set()

        self.on_status(f"You: {user_text}")
        self.on_status("YURI is thinking...")
        # Speak each sentence as soon as it is generated instead of waiting for the
        # whole answer: the first words are heard ~1 s after thinking starts.
        parts: list[str] = []
        pending = ""
        muted = False
        try:
            chunks: Iterable[str] = self.assistant.stream_reply(conversation_id, user_text)
            for chunk in chunks:
                parts.append(chunk)
                pending += chunk
                sentences, pending = split_sentences(pending)
                for sentence in sentences:
                    muted = muted or self._interrupted()
                    if not muted:
                        self.on_status("YURI is speaking...")
                        self.speech.speak(sentence)
        except OllamaError as exc:
            self.on_status(f"Local AI is unavailable: {exc}")
            self._speak(f"I can't answer right now. {exc}")
            return True
        response = "".join(parts).strip()
        if not response:
            self.on_status("YURI returned an empty response.")
            return True
        if not (muted or self._interrupted()) and _speakable(pending):
            self.on_status("YURI is speaking...")
            self.speech.speak(_speakable(pending))
        self.on_response(response)
        self._answered = not (muted or self._interrupted())
        return True

    def _interrupted(self) -> bool:
        """Stop button / Esc was pressed while she was talking."""
        return bool(getattr(self.speech, "stopped", lambda: False)())

    def _speak(self, text: str) -> None:
        self.on_response(text)
        self.on_status("YURI is speaking...")
        self.speech.speak(text)
