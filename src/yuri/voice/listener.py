"""Select and prepare the same speech recognizer in desktop and terminal mode."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event

from yuri.config import Settings
from yuri.voice.windows_speech import WindowsSpeech, WindowsSpeechError


def make_listener(
    settings: Settings, *, stop_event: Event | None = None,
    on_status: Callable[[str], None] = lambda _text: None, voice: WindowsSpeech | None = None,
):
    voice = voice or WindowsSpeech(
        language=settings.speech_language, voice=settings.speech_voice, rate=settings.speech_rate,
        timeout_seconds=settings.speech_timeout_seconds, cancel_event=stop_event,
    )
    if settings.speech_engine == "windows" or (stop_event is not None and stop_event.is_set()):
        return voice
    try:
        from yuri.voice.whisper_listener import WhisperSpeech, preload

        on_status("Preparing local Whisper recognition…")
        preload(settings.whisper_model)
    except (ImportError, WindowsSpeechError):
        on_status("Whisper is unavailable. Trying the Windows speech recognizer.")
        return voice
    return WhisperSpeech(
        voice, settings.whisper_model, settings.speech_timeout_seconds,
        wake_phrase=settings.wake_phrase, cancel_event=stop_event, microphone_device=settings.microphone_device,
    )
