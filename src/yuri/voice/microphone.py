"""Use the Windows input's native format and deliver 30 ms frames to voice capture."""

from __future__ import annotations

from collections.abc import Callable
import queue
import time

import numpy as np

from yuri.voice.windows_speech import WindowsSpeechError


FRAME_SECONDS = 0.03


class Microphone:
    def __init__(self, sd, device: int, info: dict) -> None:
        self.name = str(info["name"])
        self.rate = int(info["default_samplerate"])
        self.frame_size = round(self.rate * FRAME_SECONDS)
        self._frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=1024)
        self._pending = np.empty(0, dtype=np.float32)
        self._stream = sd.InputStream(device=device, samplerate=self.rate, channels=1, dtype="float32",
                                      blocksize=0, callback=self._receive)
        try:
            self._stream.start()
        except Exception:
            self._stream.close()
            raise

    def _receive(self, data, _frames, _time, _status) -> None:
        if self._frames.full():
            try:
                self._frames.get_nowait()
            except queue.Empty:
                pass
        self._frames.put_nowait(data[:, 0].copy())

    def read_frame(self, cancelled: Callable[[], bool]) -> np.ndarray | None:
        deadline = time.monotonic() + 2
        while not cancelled():
            if self._pending.size >= self.frame_size:
                frame, self._pending = self._pending[:self.frame_size], self._pending[self.frame_size:]
                return frame
            try:
                block = self._frames.get(timeout=0.1)
            except queue.Empty:
                if time.monotonic() >= deadline:
                    raise WindowsSpeechError("The microphone stopped returning audio.")
                continue
            self._pending = np.concatenate((self._pending, block))
        return None

    def discard(self) -> None:
        self._pending = np.empty(0, dtype=np.float32)
        for _ in range(self._frames.qsize()):
            try:
                self._frames.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        self._stream.close()


def open_microphone(selector: str = "") -> Microphone:
    import sounddevice as sd

    try:
        devices = sd.query_devices()
        if selector:
            query = int(selector) if selector.isdecimal() else selector
            chosen = sd.query_devices(query, kind="input")
            candidates = [chosen]
        else:
            default = sd.query_devices(kind="input")
            default_name = default["name"].casefold()
            hostapis = sd.query_hostapis()
            # The default on Windows is often the truncated MME name. Prefer the
            # WASAPI entry for the same physical input and keep MME as a fallback.
            candidates = [
                info for info in devices
                if info["max_input_channels"] > 0
                and str(hostapis[info["hostapi"]]["name"]).endswith("WASAPI")
                and info["name"].casefold().startswith(default_name)
            ]
            candidates.append(default)
        last_error = None
        for info in candidates:
            try:
                return Microphone(sd, info["index"], info)
            except (ValueError, sd.PortAudioError) as exc:
                last_error = exc
        raise WindowsSpeechError("The selected microphone could not be opened.") from last_error
    except (ValueError, sd.PortAudioError) as exc:
        raise WindowsSpeechError("The microphone is unavailable. Check the Windows input device.") from exc


def resample(audio: np.ndarray, rate: int, target: int) -> np.ndarray:
    if rate == target or not audio.size:
        return audio
    from fractions import Fraction

    # Use the same FFmpeg resampler bundled with faster-whisper's PyAV dependency.
    import av

    original = av.AudioFrame.from_ndarray(audio.reshape(1, -1), format="flt", layout="mono")
    original.sample_rate = rate
    original.time_base = Fraction(1, rate)
    original.pts = 0
    converter = av.AudioResampler(format="flt", layout="mono", rate=target)
    frames = [*converter.resample(original), *converter.resample(None)]
    return np.concatenate([frame.to_ndarray()[0] for frame in frames]) if frames else audio[:0]
