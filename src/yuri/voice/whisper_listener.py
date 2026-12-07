"""Accurate offline listening with Whisper (faster-whisper) plus Windows voices for speaking.

System.Speech dictation mishears most accents ("check my email" -> "B130"), so YURI
records with sounddevice, detects speech by loudness, and transcribes locally with Whisper.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

import numpy as np

from yuri.voice.windows_speech import WindowsSpeech, WindowsSpeechError
from yuri.voice.microphone import FRAME_SECONDS, Microphone, open_microphone, resample
from yuri.voice.recognition import WakePreview

SAMPLE_RATE = 16000
# Words Whisper should expect; biases spelling of the wake word and commands.
_PROMPT = (
    "Check my email. What's the weather? Next meeting. "
    "Show my tasks. Set a timer. Status report. Stop listening."
)
_WAKE = re.compile(r"^\W*(?:(?:hey|hi|hello|ok|okay|a)\W+)?(?:yuri|yuuri|yury|yori|yoori|uri|yuri's)\b\W*", re.I)
# Whisper's habitual output on silence/noise; never treat these as speech.
_HALLUCINATIONS = {"", "you", "thank you", "thanks for watching", "bye", "okay", "uh", "um", "hmm"}

_model_lock = threading.Lock()
_models: dict[str, Any] = {}


def _model(name: str) -> Any:
    with _model_lock:
        if name not in _models:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from faster_whisper import WhisperModel  # heavy import: only when voice is used

            try:
                # Cached copy first: works offline at sign-in and skips a network check.
                _models[name] = WhisperModel(name, device="cpu", compute_type="int8",
                                             local_files_only=True)
            except Exception:  # not downloaded yet
                logging.info("Downloading Whisper model %s (one time, ~150 MB).", name)
                _models[name] = WhisperModel(name, device="cpu", compute_type="int8")
        return _models[name]


def preload(name: str) -> None:
    """Load (and on first run download) the model before the user speaks."""
    try:
        _model(name)
    except Exception as exc:
        raise WindowsSpeechError(f"Could not load speech recognition: {exc}") from exc


_GREETINGS = ("hey", "hi", "hello", "ok", "okay", "hai", "hay")
_NOT_YURI = {"you", "your", "you're", "yours", "yes", "yeah", "europe", "euro"}


def match_wake(text: str, phrase: str = "Hey Yuri") -> tuple[bool, str]:
    """(heard the wake word?, whatever was said after it in the same breath)."""
    text = text.strip()
    phrase_words = re.findall(r"[^\W_]+", phrase.casefold())
    if phrase_words != ["hey", "yuri"]:
        words = list(re.finditer(r"[^\W_]+", text))
        prefix = [word.group().casefold() for word in words[:len(phrase_words)]]
        if phrase_words and prefix == phrase_words:
            return True, text[words[len(phrase_words) - 1].end():].strip(" ,.!?")
        return False, ""
    match = _WAKE.match(text)
    if match:
        return True, text[match.end():].strip(" ,.!?")
    # Accents give spellings like "Hi Yoorie" or "Heyuri": accept a close match, but only
    # right after a greeting so ordinary sentences never wake her.
    for word in re.finditer(r"[a-z']+", text.casefold()):
        token = word.group()
        if token in _GREETINGS:
            continue
        for greeting in _GREETINGS:
            if token.startswith(greeting) and len(token) > len(greeting) + 2:
                token = token[len(greeting):]  # "hiyuri" -> "yuri"
                break
        else:
            if word.start() == 0:
                return False, ""  # no greeting before it
        sound = re.sub(r"(ie|ee|ey|y)$", "i", re.sub(r"oo|ou|uu", "u", token))  # "yoorie" -> "yuri"
        close = token not in _NOT_YURI and difflib.SequenceMatcher(None, sound, "yuri").ratio() >= 0.75
        return (True, text[word.end():].strip(" ,.!?")) if close else (False, "")
    return False, ""


class WhisperSpeech:
    """Drop-in for WindowsSpeech: same listen / wait_for_wake_phrase / speak / stop."""

    def __init__(
        self,
        voice: WindowsSpeech,
        model_name: str = "base.en",
        timeout_seconds: int = 8,
        recorder: Callable[..., np.ndarray | None] | None = None,
        transcriber: Callable[[np.ndarray], str] | None = None,
        *,
        wake_phrase: str = "Hey Yuri",
        cancel_event: threading.Event | None = None,
        microphone_device: str = "",
    ) -> None:
        self.voice = voice
        self.model_name = model_name
        self.timeout_seconds = timeout_seconds
        self.wake_phrase = wake_phrase
        self.cancel_event = cancel_event
        self.microphone_device = microphone_device
        self._record = recorder or self._record_utterance
        self._transcribe = transcriber or self._whisper
        self._stop = threading.Event()
        self.pending_command: str | None = None  # "Hey Yuri, <command>" in one breath
        self._microphone: Microphone | None = None
        self._floor = 0.0
        self._drain = False

    # --- speaking is delegated to the Windows voice -------------------------------

    def speak(self, text: str) -> None:
        self.voice.speak(text)
        self.discard_pending_audio()

    def discard_pending_audio(self) -> None:
        self._drain = True  # discard microphone audio collected while YURI spoke

    def prepare_capture(self) -> None:
        if not self._cancelled():
            self._open_stream()

    def stop(self) -> None:
        self._stop.set()
        self.voice.stop()

    def stopped(self) -> bool:
        """True from a Stop press until the next time she listens."""
        return self._stop.is_set()

    # --- listening ------------------------------------------------------------------

    def listen(self) -> str | None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            return None
        audio = self._record(wait_seconds=self.timeout_seconds, max_seconds=15)
        text = self._clean(self._transcribe(audio)) if audio is not None else ""
        return text or None

    def wait_for_wake_phrase(self, phrase: str, timeout_seconds: int = 5) -> bool:
        outcome = self.check_wake_phrase(phrase, timeout_seconds)
        self.pending_command = outcome.command or None
        return outcome.matched

    def check_wake_phrase(self, phrase: str, timeout_seconds: int = 5) -> WakePreview:
        self.wake_phrase = phrase
        if self.cancel_event is not None and self.cancel_event.is_set():
            return WakePreview(False)
        audio = self._record(wait_seconds=timeout_seconds, max_seconds=8)
        if audio is None:
            return WakePreview(False)
        text = self._clean(self._transcribe(audio))
        heard, rest = match_wake(text, phrase)
        return WakePreview(heard, text, rest)

    def take_pending_command(self) -> str | None:
        command, self.pending_command = self.pending_command, None
        return command

    def _clean(self, text: str) -> str:
        text = text.strip()
        return "" if text.casefold().strip(" .!?,") in _HALLUCINATIONS else text

    def _whisper(self, audio: np.ndarray) -> str:
        try:
            segments, _info = _model(self.model_name).transcribe(
                audio,
                language="en",
                beam_size=1,
                initial_prompt=f"{self.wake_phrase}. {_PROMPT}",
                condition_on_previous_text=False,
            )
            return " ".join(segment.text.strip() for segment in segments).strip()
        except Exception as exc:  # model download/load failures surface as voice errors
            raise WindowsSpeechError(f"Speech recognition failed: {exc}") from exc

    def _open_stream(self) -> Microphone:
        """Keep the input open for wake and follow-up turns."""
        if self._microphone is None:
            self._microphone = open_microphone(self.microphone_device)
            noise = []
            for index in range(20):
                frame = self._microphone.read_frame(self._cancelled)
                if frame is None:
                    break
                if index >= 10:
                    noise.append(_rms(frame))
            self._floor = float(np.median(noise)) if noise else 0.0
        if self._drain:
            self._drain = False
            self._microphone.discard()
            for _ in range(5):
                if self._microphone.read_frame(self._cancelled) is None:
                    break
        return self._microphone

    def close(self) -> None:
        if self._microphone is not None:
            try:
                self._microphone.close()
            except Exception:  # PortAudio errors on close are harmless here
                pass
            self._microphone = None

    def _record_utterance(self, wait_seconds: float, max_seconds: float) -> np.ndarray | None:
        """Record one utterance: wait for speech, stop after ~0.8 s of silence."""
        self._stop.clear()
        if self._cancelled():
            return None
        try:
            microphone = self._open_stream()
            # The wake phrase can be quieter than the command that trips the
            # activity threshold. Keep enough earlier audio to recognize both.
            pre_roll: deque[np.ndarray] = deque(maxlen=34)
            recent_levels: deque[bool] = deque(maxlen=5)
            captured: list[np.ndarray] = []
            quiet_run = waited = 0
            while not self._cancelled():
                frame = microphone.read_frame(self._cancelled)
                if frame is None:
                    return None
                level = _rms(frame)
                threshold = min(0.05, max(0.0008, self._floor * 4))
                loud = level > threshold
                if not captured:
                    if not loud:  # learn the room slowly, only from quiet frames
                        self._floor = 0.98 * self._floor + 0.02 * level
                    pre_roll.append(frame)
                    recent_levels.append(loud)
                    waited += 1
                    if sum(recent_levels) >= 3:
                        captured.extend(pre_roll)
                    elif waited * FRAME_SECONDS >= wait_seconds:
                        return None
                    continue
                captured.append(frame)
                quiet_run = 0 if loud else quiet_run + 1
                if quiet_run >= 27 or len(captured) * FRAME_SECONDS >= max_seconds:
                    break
        except WindowsSpeechError:
            self.close()
            raise
        except Exception as exc:  # PortAudio raises its own error types
            self.close()
            raise WindowsSpeechError(f"Microphone unavailable: {exc}") from exc
        if self._cancelled() or not captured:
            return None
        audio = resample(np.concatenate(captured), microphone.rate, SAMPLE_RATE)
        if not audio.size:
            return None
        peak = float(np.abs(audio).max())
        return audio * (0.9 / peak) if 0 < peak < 0.9 else audio  # lift quiet voices

    def _cancelled(self) -> bool:
        return self._stop.is_set() or (self.cancel_event is not None and self.cancel_event.is_set())


def _rms(frame: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(frame))))
