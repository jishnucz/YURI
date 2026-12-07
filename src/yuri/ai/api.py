"""Chat and model discovery through OpenAI-compatible APIs."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from yuri.ai.ollama import OllamaError

# name: (base URL, default model, where to get a key, backup model when the default is busy)
# Gemini uses "-latest" aliases: dated names get retired (gemini-2.5-flash started returning
# 404 to new keys), and the big flash model often returns 503 "high demand".
PROVIDERS = {
    "Gemini (free tier)": (
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-flash-latest",
        "https://aistudio.google.com/apikey",
        "gemini-flash-lite-latest",
    ),
    "Groq (free tier, fastest)": (
        "https://api.groq.com/openai/v1",
        "llama-3.3-70b-versatile",
        "https://console.groq.com/keys",
        "llama-3.1-8b-instant",
    ),
    "OpenRouter": ("https://openrouter.ai/api/v1", "openrouter/auto", "https://openrouter.ai/keys", ""),
    "OpenAI": ("https://api.openai.com/v1", "gpt-4o-mini", "https://platform.openai.com/api-keys", ""),
}
# Worth retrying on the backup model: retired, rate-limited, overloaded.
_TRY_BACKUP = {404, 429, 500, 502, 503}
_KEYRING_SERVICE = "YURI AI API"
_KEYRING_USERNAME = "config"


class ApiClient:
    """Same interface as OllamaClient; errors raise OllamaError so fallback logic is shared."""

    def __init__(
        self, base_url: str, api_key: str, model: str, timeout_seconds: int = 60, backup_model: str = ""
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.backup_model = backup_model if backup_model != model else ""
        self.provider_name = next((name.split(" (")[0] for name, settings in PROVIDERS.items()
                                   if settings[0] == self.base_url), "AI provider")

    # --- stored configuration (Windows Credential Manager) --------------------

    @classmethod
    def load(cls) -> ApiClient | None:
        from yuri.integrations.google import _secure_keyring

        stored = _secure_keyring().get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        if not stored:
            return None
        data = json.loads(stored)
        backup = next((p[3] for p in PROVIDERS.values() if p[0] == data["base_url"]), "")
        return cls(data["base_url"], data["api_key"], data["model"], backup_model=backup)

    @classmethod
    def save(cls, provider: str, api_key: str, model: str) -> ApiClient:
        """Check the key and model with the provider before storing them."""
        from yuri.integrations.google import _secure_keyring

        if provider not in PROVIDERS:
            raise OllamaError(f"Unknown provider: {provider}")
        base_url, default_model, _, backup = PROVIDERS[provider]
        client = cls(base_url, api_key.strip(), model.strip() or default_model, backup_model=backup)
        if not client.api_key:
            raise OllamaError("Paste an API key first.")
        models = client.list_models()
        if models and not any(m == client.model or m.endswith("/" + client.model) for m in models):
            suggestions = ", ".join(m.removeprefix("models/") for m in models[:6])
            raise OllamaError(f"Model '{client.model}' isn't available. Try one of: {suggestions}")
        # Being listed isn't enough (retired models stay listed): ask it something.
        "".join(client.stream_chat([{"role": "user", "content": "Reply with OK."}]))
        _secure_keyring().set_password(
            _KEYRING_SERVICE,
            _KEYRING_USERNAME,
            json.dumps({"base_url": client.base_url, "api_key": client.api_key, "model": client.model}),
        )
        return client

    @classmethod
    def forget(cls) -> bool:
        import keyring

        from yuri.integrations.google import _secure_keyring

        try:
            _secure_keyring().delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        except keyring.errors.PasswordDeleteError:
            return False
        return True

    # --- API calls -------------------------------------------------------------

    def _open(self, request: Request, *, timeout: int):
        return urlopen(request, timeout=timeout)

    def _request(self, path: str, payload: dict | None = None) -> Request:
        return Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "YURI",
            },
            method="POST" if payload is not None else "GET",
        )

    def list_models(self) -> list[str]:
        try:
            with self._open(self._request("/models"), timeout=self.timeout_seconds) as response:
                data = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise OllamaError(_http_error(exc)) from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise OllamaError("Could not reach the AI provider. Check your connection.") from exc
        return [str(item.get("id", "")) for item in data.get("data", []) if item.get("id")]

    def stream_chat(
        self, messages: Sequence[dict[str, str]], *, on_model: Callable[[str], None] = lambda _model: None,
    ) -> Iterator[str]:
        try:
            on_model(self.model)
            yield from self._stream(self.model, messages)
        except _Retryable as busy:
            if not self.backup_model:
                raise OllamaError(str(busy)) from busy
            try:
                on_model(self.backup_model)
                yield from self._stream(self.backup_model, messages)
            except _Retryable as exc:
                raise OllamaError(str(exc)) from exc

    def _stream(self, model: str, messages: Sequence[dict[str, str]]) -> Iterator[str]:
        payload = {"model": model, "messages": list(messages), "stream": True}
        started = False
        try:
            with self._open(self._request("/chat/completions", payload), timeout=self.timeout_seconds) as response:
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue  # server-sent-event comments / keep-alives
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError as exc:
                        raise OllamaError("The AI provider sent an unreadable response.") from exc
                    if not isinstance(chunk, dict) or chunk.get("error"):
                        raise OllamaError("The AI provider could not finish the reply.")
                    choices = chunk.get("choices", [])
                    if not isinstance(choices, list):
                        raise OllamaError("The AI provider sent an unreadable response.")
                    for choice in choices:
                        if not isinstance(choice, dict):
                            raise OllamaError("The AI provider sent an unreadable response.")
                        if choice.get("finish_reason") == "error":
                            raise OllamaError("The AI provider could not finish the reply.")
                        delta = choice.get("delta")
                        if delta is not None and not isinstance(delta, dict):
                            raise OllamaError("The AI provider sent an unreadable response.")
                        content = (delta or {}).get("content")
                        if content is not None and not isinstance(content, str):
                            raise OllamaError("The AI provider sent an unreadable response.")
                        if content:
                            started = True
                            yield content
        except HTTPError as exc:
            if exc.code in _TRY_BACKUP and not started:
                raise _Retryable(_http_error(exc)) from exc
            raise OllamaError(_http_error(exc)) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise OllamaError("Could not reach the AI provider. Check your connection.") from exc


class _Retryable(OllamaError):
    """The model is retired or busy; the backup model may still answer."""


def _http_error(exc: HTTPError) -> str:
    exc.close()
    if exc.code in (401, 403):
        return "The AI provider rejected the API key."
    if exc.code == 429:
        return "The AI provider's rate limit or free quota is used up for now."
    if exc.code == 503:
        return "The AI provider is overloaded right now."
    if exc.code == 404:
        return "That AI model has been retired by the provider."
    return f"AI provider error (HTTP {exc.code}). Check the provider settings and try again."
