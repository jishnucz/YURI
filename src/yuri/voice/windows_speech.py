"""Offline speech recognition and synthesis through Windows System.Speech."""

from __future__ import annotations

import json
import os
import shutil
import logging
import queue
import subprocess
import threading
from pathlib import Path

from yuri.voice.recognition import WakePreview


_POWERSHELL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    Add-Type -AssemblyName System.Speech
    $request = $env:YURI_SAPI_REQUEST | ConvertFrom-Json

    if ($request.action -eq 'speak') {
        $synthesizer = [System.Speech.Synthesis.SpeechSynthesizer]::new()
        $interruptRecognizer = $null
        try {
            $synthesizer.Rate = [int]$request.rate
            if (-not [string]::IsNullOrWhiteSpace([string]$request.voice)) {
                $synthesizer.SelectVoice([string]$request.voice)
            }
            $culture = [System.Globalization.CultureInfo]::GetCultureInfo(
                [string]$request.language
            )
            $prompt = [System.Speech.Synthesis.PromptBuilder]::new($culture)
            $hasText = $false
            foreach ($paragraph in ([string]$request.text -split '\r?\n+')) {
                $trimmedParagraph = $paragraph.Trim()
                if (-not [string]::IsNullOrWhiteSpace($trimmedParagraph)) {
                    if ($hasText) {
                        $prompt.AppendBreak(
                            [System.TimeSpan]::FromMilliseconds(180)
                        )
                    }
                    $prompt.AppendText($trimmedParagraph)
                    $hasText = $true
                }
            }
            if ($request.interruptible) {
                $recognizers = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
                $recognizerInfo = $recognizers | Where-Object {
                    $_.Culture.Name -eq [string]$request.language
                } | Select-Object -First 1
                if ($null -eq $recognizerInfo) {
                    throw "No offline speech recognizer for '$($request.language)' is installed."
                }

                $interruptRecognizer = [System.Speech.Recognition.SpeechRecognitionEngine]::new($recognizerInfo)
                $interruptRecognizer.SetInputToDefaultAudioDevice()
                $choices = [System.Speech.Recognition.Choices]::new()
                $choices.Add("stop speaking")
                $choices.Add("Yuri stop")
                $choices.Add("be quiet")
                $builder = [System.Speech.Recognition.GrammarBuilder]::new($choices)
                $builder.Culture = $recognizerInfo.Culture
                $grammar = [System.Speech.Recognition.Grammar]::new($builder)
                $interruptRecognizer.LoadGrammar($grammar)
                $script:yuriInterrupted = $false
                $null = $interruptRecognizer.add_SpeechRecognized({
                    param($sender, $eventArgs)
                    if ($eventArgs.Result.Confidence -ge 0.65) {
                        $script:yuriInterrupted = $true
                    }
                })
                $interruptRecognizer.RecognizeAsync(
                    [System.Speech.Recognition.RecognizeMode]::Multiple
                )
                $null = $synthesizer.SpeakAsync($prompt)
                while (
                    $synthesizer.State -ne [System.Speech.Synthesis.SynthesizerState]::Ready `
                        -and -not $script:yuriInterrupted
                ) {
                    Start-Sleep -Milliseconds 100
                }
                if ($script:yuriInterrupted) {
                    $synthesizer.SpeakAsyncCancelAll()
                }
                $interruptRecognizer.RecognizeAsyncCancel()
            } else {
                $synthesizer.Speak($prompt)
            }
        } finally {
            if ($null -ne $interruptRecognizer) {
                $interruptRecognizer.Dispose()
            }
            $synthesizer.Dispose()
        }
        exit 0
    }

    $recognizers = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
    $recognizerInfo = $recognizers | Where-Object {
        $_.Culture.Name -eq [string]$request.language
    } | Select-Object -First 1
    if ($null -eq $recognizerInfo) {
        $installed = ($recognizers | ForEach-Object { $_.Culture.Name }) -join ', '
        throw "No offline speech recognizer for '$($request.language)' is installed. Installed languages: $installed"
    }

    $recognizer = [System.Speech.Recognition.SpeechRecognitionEngine]::new($recognizerInfo)
    try {
        if ($request.wave_file) {
            $recognizer.SetInputToWaveFile([string]$request.wave_file)
        } else {
            $recognizer.SetInputToDefaultAudioDevice()
        }
        if ($request.action -eq 'wake') {
            $choices = [System.Speech.Recognition.Choices]::new()
            $choices.Add([string]$request.wake_phrase)
            $builder = [System.Speech.Recognition.GrammarBuilder]::new($choices)
            $builder.Culture = $recognizerInfo.Culture
            $grammar = [System.Speech.Recognition.Grammar]::new($builder)
        } else {
            $grammar = [System.Speech.Recognition.DictationGrammar]::new()
        }
        $recognizer.LoadGrammar($grammar)
        $recognized = $recognizer.Recognize(
            [System.TimeSpan]::FromSeconds([double]$request.timeout_seconds)
        )
        $text = $null
        if ($null -ne $recognized) {
            $text = $recognized.Text
        }
        @{ text = $text } | ConvertTo-Json -Compress
    } finally {
        $recognizer.Dispose()
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""


class WindowsSpeechError(RuntimeError):
    """Raised when Windows speech recognition or synthesis is unavailable."""


class _SapiSpeaker:
    """One long-lived SAPI voice on its own thread.

    Launching PowerShell per sentence cost ~3 s before any sound (measured 5.4 s for
    "Hi."); synthesis itself takes 10 ms. COM objects must stay on the thread that
    made them, so every call is queued to this thread.
    """

    def __init__(self) -> None:
        self._jobs: queue.Queue[
            tuple[str, str, int, threading.Event | None, threading.Event, list[BaseException]]
        ] = queue.Queue()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        threading.Thread(target=self._run, name="yuri-voice", daemon=True).start()
        self._ready.wait(15)
        if self._error is not None:
            raise WindowsSpeechError(f"Windows voice unavailable: {self._error}")

    def speak(self, text: str, voice: str, rate: int, cancel: threading.Event | None) -> None:
        self._stop.clear()
        done = threading.Event()
        errors: list[BaseException] = []
        self._jobs.put((text, voice, rate, cancel, done, errors))
        done.wait()
        if errors:
            raise WindowsSpeechError(f"Windows voice failed: {errors[0]}")

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            engine = comtypes.client.CreateObject("SAPI.SpVoice")
            audio_format = comtypes.client.CreateObject("SAPI.SpAudioFormat")
            audio_format.Type = 22  # SAFT22kHz16BitMono
        except Exception as exc:  # comtypes missing or SAPI broken: caller falls back
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        voices = engine.GetVoices()
        output = None
        while True:
            try:
                text, voice, rate, cancel, done, errors = self._jobs.get(timeout=30)
            except queue.Empty:
                # An open audio stream keeps Windows awake, so release it when idle.
                output = _close(output)
                continue
            try:
                if cancel is not None and cancel.is_set():
                    continue
                if voice:
                    for index in range(voices.Count):
                        if voice.casefold() in voices.Item(index).GetDescription().casefold():
                            engine.Voice = voices.Item(index)
                            break
                engine.Rate = max(-10, min(10, rate))
                # Render to memory (~10 ms) and play on a warm stream: SAPI's own output
                # reopened the device per sentence and padded ~0.8 s of silence.
                stream = comtypes.client.CreateObject("SAPI.SpMemoryStream")
                stream.Format = audio_format
                engine.AudioOutputStream = stream
                engine.Speak(text, 0)
                audio = _trim(bytes(stream.GetData()))
                if output is None:
                    output = _open_output()
                for start in range(0, len(audio), 1024):
                    if self._stop.is_set() or (cancel is not None and cancel.is_set()):
                        break
                    output.write(audio[start:start + 1024])
            except Exception as exc:  # COM / PortAudio errors come in several types
                output = _close(output)  # e.g. headphones unplugged: reopen next time
                errors.append(exc)
            finally:
                done.set()


def _open_output():
    import numpy as np
    import sounddevice as sd

    output = sd.OutputStream(samplerate=22050, channels=1, dtype="int16", latency="low")
    output.start()
    output.write(np.zeros(2205, np.int16))  # 0.1 s primer so the first word isn't clipped
    return output


def _close(output):
    if output is not None:
        try:
            output.close()
        except Exception:  # PortAudio errors on close are harmless
            pass
    return None


def _trim(raw: bytes):
    """Drop SAPI's leading/trailing silence; keep a short tail so words don't clip."""
    import numpy as np

    audio = np.frombuffer(raw, np.int16)
    loud = np.flatnonzero(np.abs(audio) > 300)
    if not len(loud):
        return audio[:0]
    return audio[max(0, loud[0] - 500): loud[-1] + 2000]


_speaker: _SapiSpeaker | None = None
_speaker_lock = threading.Lock()


def _shared_speaker() -> _SapiSpeaker | None:
    global _speaker
    with _speaker_lock:
        if _speaker is None:
            try:
                _speaker = _SapiSpeaker()
            except WindowsSpeechError as exc:
                logging.warning("%s; using PowerShell for speech.", exc)
                return None
        return _speaker


class WindowsSpeech:
    def __init__(
        self,
        language: str = "en-US",
        voice: str = "",
        rate: int = 0,
        timeout_seconds: int = 8,
        powershell: str | None = None,
        in_process: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> None:
        executable = powershell or shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not executable:
            raise WindowsSpeechError(
                "PowerShell was not found. Windows offline speech requires PowerShell."
            )
        self.executable = executable
        self.language = language
        self.voice = voice
        self.rate = rate
        self.timeout_seconds = timeout_seconds
        self._process: subprocess.Popen[str] | None = None
        self._stopped = False
        self.in_process = in_process
        self.cancel_event = cancel_event

    def stop(self) -> None:
        """Cut off whatever is being spoken or listened to right now (safe from any thread)."""
        if self.in_process and _speaker is not None:
            _speaker.stop()
        process = self._process
        if process is not None and process.poll() is None:
            self._stopped = True
            process.kill()

    def wait_for_wake_phrase(self, phrase: str, timeout_seconds: int = 5) -> bool:
        return self.check_wake_phrase(phrase, timeout_seconds).matched

    def check_wake_phrase(self, phrase: str, timeout_seconds: int = 5) -> WakePreview:
        result = self._run(
            {
                "action": "wake",
                "language": self.language,
                "wake_phrase": phrase,
                "timeout_seconds": timeout_seconds,
            },
            timeout_seconds + 15,
        )
        text = result.get("text")
        transcript = text if isinstance(text, str) else ""
        return WakePreview(bool(transcript and transcript.casefold() == phrase.casefold()), transcript)

    def listen(self) -> str | None:
        result = self._run(
            {
                "action": "listen",
                "language": self.language,
                "timeout_seconds": self.timeout_seconds,
            },
            self.timeout_seconds + 15,
        )
        text = result.get("text")
        return text.strip() if isinstance(text, str) and text.strip() else None

    def recognize_file(self, path: Path, *, wake_phrase: str | None = None) -> str | None:
        result = self._run({
            "action": "wake" if wake_phrase else "listen", "wake_phrase": wake_phrase or "",
            "language": self.language, "timeout_seconds": self.timeout_seconds, "wave_file": str(path),
        }, self.timeout_seconds + 15)
        text = result.get("text")
        return text.strip() if isinstance(text, str) and text.strip() else None

    def speak(self, text: str) -> None:
        if not text.strip() or (self.cancel_event is not None and self.cancel_event.is_set()):
            return
        speaker = _shared_speaker() if self.in_process else None
        if speaker is not None:
            speaker.speak(text, self.voice, self.rate, self.cancel_event)
            return
        self._run(
            {
                "action": "speak",
                "text": text,
                "voice": self.voice,
                "rate": self.rate,
                "language": self.language,
                "interruptible": True,
            },
            max(30, len(text) // 5 + 15),
            expect_json=False,
        )

    def _run(
        self,
        request: dict[str, str | int],
        timeout: int,
        *,
        expect_json: bool = True,
    ) -> dict[str, object]:
        if self.cancel_event is not None and self.cancel_event.is_set():
            return {}
        environment = dict(os.environ)
        environment["YURI_SAPI_REQUEST"] = json.dumps(request, ensure_ascii=True)
        self._stopped = False
        try:
            process = subprocess.Popen(
                [
                    self.executable,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    _POWERSHELL_SCRIPT,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                # Without this, every listen/speak flashes a console window under pythonw.
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._process = process
            try:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    self.stop()
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.communicate()
                raise WindowsSpeechError(f"Windows speech operation timed out: {exc}") from exc
            finally:
                self._process = None
        except OSError as exc:
            raise WindowsSpeechError(f"Windows speech operation failed: {exc}") from exc

        if self._stopped:
            return {}  # cut off on purpose by stop(): not an error
        if process.returncode:
            detail = stderr.strip() or "Windows Speech reported an unknown error."
            raise WindowsSpeechError(detail)
        if not expect_json:
            return {}
        try:
            result = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise WindowsSpeechError("Windows speech returned an invalid response.") from exc
        if not isinstance(result, dict):
            raise WindowsSpeechError("Windows speech returned an unexpected response.")
        return result
