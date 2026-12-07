"""Environment-backed configuration for YURI."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


def _default_database_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "Yuri" / "yuri.sqlite3"
    home = os.environ.get("USERPROFILE")
    if home:
        return Path(home) / ".local" / "share" / "yuri" / "yuri.sqlite3"
    return Path.cwd() / "data" / "yuri.sqlite3"


@dataclass(frozen=True)
class Settings:
    ollama_base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3.5:4b"
    # Optional Ollama cloud model; "auto" picks an installed *:cloud model.
    cloud_model: str = ""
    database_path: Path = _default_database_path()
    context_messages: int = 20
    timeout_seconds: int = 180
    speech_language: str = "en-US"
    wake_phrase: str = "Hey Yuri"
    speech_voice: str = "Microsoft Zira Desktop"
    speech_rate: int = 0
    speech_timeout_seconds: int = 8
    microphone_device: str = ""
    start_listening: bool = True
    # "whisper" (accurate, offline after a one-time download) or "windows" (old built-in).
    speech_engine: str = "whisper"
    # Model layers to put on the GPU. Ollama's own pick on this 4 GB RTX 3050 was 15/33
    # (8 tokens/s); 28 measured 19.5 tokens/s with 1.2 GB VRAM spare. 0 = let Ollama pick.
    gpu_layers: int = 28
    whisper_model: str = "base.en"  # "small.en" is more accurate for strong accents, ~3x slower
    google_client_file: Path | None = None
    hermes_model: str = "qwen3.5-4b-hermes"
    image_model: str = "gpt-image-2.6-sunburst"
    image_directory: Path | None = None

    def image_gallery(self) -> Path:
        preference = self.database_path.with_suffix(".image-folder")
        try:
            folder = preference.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            folder = ""
        if folder:
            return Path(folder)
        return self.image_directory or self.database_path.parent / "Images"

    def set_image_gallery(self, path: Path) -> None:
        preference = self.database_path.with_suffix(".image-folder")
        temporary = preference.with_suffix(".image-folder.tmp")
        temporary.write_text(str(path.resolve()), encoding="utf-8")
        temporary.replace(preference)

    def hermes_enabled(self) -> bool:
        return self.database_path.with_suffix(".hermes-enabled").is_file()

    def set_hermes_enabled(self, enabled: bool) -> None:
        preference = self.database_path.with_suffix(".hermes-enabled")
        if enabled:
            preference.parent.mkdir(parents=True, exist_ok=True)
            preference.touch()
        else:
            preference.unlink(missing_ok=True)

    @classmethod
    def from_env(cls) -> Settings:
        base_url = os.environ.get("OLLAMA_BASE_URL", cls.ollama_base_url).rstrip("/")
        parsed_url = urlparse(base_url)
        if (
            parsed_url.scheme != "http"
            or parsed_url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed_url.username is not None
            or parsed_url.password is not None
            or parsed_url.path not in {"", "/"}
            or parsed_url.query
            or parsed_url.fragment
        ):
            raise ValueError(
                "OLLAMA_BASE_URL must be a local HTTP URL (localhost, 127.0.0.1, or ::1)."
            )

        model = os.environ.get("YURI_MODEL", cls.model).strip()
        cloud_model = os.environ.get("YURI_CLOUD_MODEL", cls.cloud_model).strip()
        if cloud_model.casefold() in {"off", "none", "false", "0"}:
            cloud_model = ""
        if not model:
            raise ValueError("YURI_MODEL cannot be empty.")

        try:
            context_messages = int(os.environ.get("YURI_CONTEXT_MESSAGES", "20"))
            timeout_seconds = int(os.environ.get("YURI_TIMEOUT_SECONDS", "180"))
        except ValueError as exc:
            raise ValueError("Context length and timeout settings must be integers.") from exc

        if context_messages < 0:
            raise ValueError("YURI_CONTEXT_MESSAGES cannot be negative.")
        if timeout_seconds < 1:
            raise ValueError("YURI_TIMEOUT_SECONDS must be at least 1.")

        speech_language = os.environ.get("YURI_SPEECH_LANGUAGE", "en-US").strip()
        wake_phrase = os.environ.get("YURI_WAKE_PHRASE", "Hey Yuri").strip()
        speech_voice = os.environ.get(
            "YURI_SPEECH_VOICE", cls.speech_voice
        ).strip()
        if not speech_language:
            raise ValueError("YURI_SPEECH_LANGUAGE cannot be empty.")
        if not wake_phrase:
            raise ValueError("YURI_WAKE_PHRASE cannot be empty.")
        try:
            speech_rate = int(os.environ.get("YURI_SPEECH_RATE", "0"))
            speech_timeout_seconds = int(os.environ.get("YURI_SPEECH_TIMEOUT_SECONDS", "8"))
        except ValueError as exc:
            raise ValueError("Speech rate and timeout settings must be integers.") from exc
        if not -10 <= speech_rate <= 10:
            raise ValueError("YURI_SPEECH_RATE must be between -10 and 10.")
        if speech_timeout_seconds < 1:
            raise ValueError("YURI_SPEECH_TIMEOUT_SECONDS must be at least 1.")

        configured_database_path = os.environ.get("YURI_DB_PATH")
        database_path = (
            Path(configured_database_path).expanduser()
            if configured_database_path
            else _default_database_path()
        )
        configured_google_client_file = os.environ.get("YURI_GOOGLE_CLIENT_FILE")
        google_client_file = (
            Path(configured_google_client_file).expanduser()
            if configured_google_client_file
            else None
        )
        return cls(
            ollama_base_url=base_url,
            model=model,
            cloud_model=cloud_model,
            database_path=database_path,
            context_messages=context_messages,
            timeout_seconds=timeout_seconds,
            speech_language=speech_language,
            wake_phrase=wake_phrase,
            speech_voice=speech_voice,
            speech_rate=speech_rate,
            speech_timeout_seconds=speech_timeout_seconds,
            microphone_device=os.environ.get("YURI_MIC_DEVICE", "").strip(),
            start_listening=os.environ.get("YURI_START_LISTENING", "true").strip().casefold()
            not in {"off", "0", "false", "no"},
            speech_engine=os.environ.get("YURI_SPEECH_ENGINE", cls.speech_engine).strip().lower(),
            whisper_model=os.environ.get("YURI_WHISPER_MODEL", cls.whisper_model).strip(),
            gpu_layers=int(os.environ.get("YURI_GPU_LAYERS", cls.gpu_layers)),
            google_client_file=google_client_file,
            hermes_model=os.environ.get("YURI_HERMES_MODEL", cls.hermes_model).strip() or cls.hermes_model,
            image_model=os.environ.get("YURI_IMAGE_MODEL", cls.image_model).strip() or cls.image_model,
            image_directory=Path(folder).expanduser() if (folder := os.environ.get("YURI_IMAGE_DIR")) else None,
        )
