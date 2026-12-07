"""Check local speech, assistant routing, and configured services."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import wave
from collections.abc import Callable
from pathlib import Path

from yuri import network
from yuri.ai.images import image_key
from yuri.ai.ollama import OllamaError, model_installed
from yuri.assistant import Assistant
from yuri.config import Settings
from yuri.integrations.quick import load_services
from yuri.voice.windows_speech import WindowsSpeech

Check = tuple[str, bool, str]

_TTS_TO_WAV = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.Rate = [int]$env:YURI_FIXTURE_RATE
if ($env:YURI_FIXTURE_VOICE) { $s.SelectVoice($env:YURI_FIXTURE_VOICE) }
$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s.SetOutputToWaveFile($env:YURI_WAV, $f); $s.Speak($env:YURI_TEXT); $s.Dispose()
"""


def make_speech_fixture(path: Path, text: str, settings: Settings) -> None:
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _TTS_TO_WAV],
        env={**os.environ, "YURI_WAV": str(path), "YURI_TEXT": text,
             "YURI_FIXTURE_RATE": str(settings.speech_rate), "YURI_FIXTURE_VOICE": settings.speech_voice},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=True, capture_output=True, timeout=30,
    )


def run_checks(settings: Settings, assistant: Assistant) -> list[Check]:
    checks: list[Check] = []

    def check(name: str, test: Callable[[], str]) -> None:
        try:
            checks.append((name, True, test()))
        except Exception as exc:  # a diagnostic must report every failure, whatever its type
            checks.append((name, False, str(exc) or type(exc).__name__))

    def local_ai() -> str:
        models = assistant.client.list_models()
        if not model_installed(settings.model, models):
            raise OllamaError(f"Install the local Ollama model '{settings.model}'.")
        return f"Ollama is reachable and {settings.model} is installed."

    def hermes() -> str:
        if not assistant.use_hermes:
            return "Disabled. Enable it in Chat to use project tools."
        assistant.hermes.check_setup()
        status = "Gateway connected" if assistant.hermes.is_running() else "Ready to start on the next Hermes request"
        return f"{status}. Local model {settings.hermes_model}."

    def internet() -> str:
        return "Online" if network.is_online(max_age=0) else "Offline. Local features are available."

    def online_ai() -> str:
        cloud = assistant.cloud_client()
        if cloud is None:
            return "Optional. Configure a chat API in Connections."
        if not network.is_online():
            return "Configured. The online model can be checked when connected."
        started = time.perf_counter()
        reply = "".join(cloud.stream_chat([{"role": "user", "content": "Reply with the word OK."}]))
        return f"{cloud.model} answered '{reply.strip()[:20]}' in {time.perf_counter() - started:.1f}s"

    def mail_calendar() -> str:
        services = load_services()
        if services is None:
            return "Optional. Open Connections to set up read-only mail or calendar."
        if not network.is_online():
            return "Configured. Read-only access can be checked when connected."
        unread = services.recent_messages("is:unread newer_than:7d", 1)
        events = services.upcoming_events(days=7, limit=1)
        return (f"Read-only fetch completed. {'Unread mail found' if unread else 'No recent unread mail'}. "
                f"{'Calendar events found' if events else 'No calendar events this week'}.")

    def microphone() -> str:
        import numpy as np
        from yuri.voice.microphone import open_microphone

        mic = open_microphone(settings.microphone_device if settings.speech_engine == "whisper" else "")
        try:
            frames = [mic.read_frame(lambda: False) for _ in range(20)]
        finally:
            mic.close()
        level = float(np.max(np.abs(np.concatenate(frames))))
        return f"{mic.name} returned audio frames at {mic.rate} Hz. Peak level {level:.5f}."

    def speech_pipeline() -> str:
        from yuri.skills import _clean, run_skill
        from yuri.voice.whisper_listener import WhisperSpeech, match_wake

        with tempfile.TemporaryDirectory(prefix="yuri-speech-test-") as directory:
            wav = Path(directory) / "doctor.wav"
            started = time.perf_counter()
            if settings.speech_engine == "windows":
                speech = WindowsSpeech(language=settings.speech_language, timeout_seconds=settings.speech_timeout_seconds)
                make_speech_fixture(wav, settings.wake_phrase, settings)
                heard = speech.recognize_file(wav, wake_phrase=settings.wake_phrase) is not None
                make_speech_fixture(wav, "What time is it?", settings)
                command = speech.recognize_file(wav) or ""
            else:
                import numpy as np

                make_speech_fixture(wav, f"{settings.wake_phrase}, what time is it?", settings)
                with wave.open(str(wav)) as handle:
                    audio = np.frombuffer(handle.readframes(handle.getnframes()), np.int16).astype(np.float32) / 32768
                text = WhisperSpeech(None, settings.whisper_model, wake_phrase=settings.wake_phrase)._whisper(audio)
                heard, command = match_wake(text, settings.wake_phrase)
            took = time.perf_counter() - started
        if not heard:
            raise RuntimeError(f"The test recording did not match the wake phrase '{settings.wake_phrase}'.")
        if _clean(command).casefold() not in {"what time is it", "what is the time", "what's the time"}:
            raise RuntimeError(f"The test recording produced {command!r} instead of the time command.")
        reply = run_skill(command, assistant.store)
        if not reply or not reply.startswith("It's "):
            raise RuntimeError("The recognized command did not return the current time.")
        return f"{settings.speech_engine} recognized the generated audio and ran the time command in {took:.1f}s."

    check("Local AI", local_ai)
    check("Hermes", hermes)
    check("Internet", internet)
    check("Online AI", online_ai)
    check("OpenAI Images", lambda: "Key configured. Image requests may use quota." if image_key()
          else "Optional. Add a key in Images to generate.")
    check("Mail & calendar", mail_calendar)
    check("Microphone", microphone)
    check("Speech recognition and command", speech_pipeline)
    return checks


def format_report(checks: list[Check]) -> str:
    return "\n".join(f"[{'OK' if ok else 'CHECK'}] {name}. {detail}" for name, ok, detail in checks)
