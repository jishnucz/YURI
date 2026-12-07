"""Streaming client for a local Ollama server."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


KEEP_ALIVE = "60m"


def model_installed(model: str, installed: Sequence[str]) -> bool:
    def tagged(name: str) -> str:
        return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"

    return any(tagged(model) == tagged(name) for name in installed)


class OllamaError(RuntimeError):
    """Raised when the local Ollama server cannot complete a request."""


class OllamaClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        timeout_seconds: int = 180,
        gpu_layers: int = 0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.gpu_layers = gpu_layers

    def _options(self) -> dict[str, dict[str, int]]:
        # The layer count is part of the load: requests must all send the same value,
        # or Ollama reloads the model (~15 s).
        return {"options": {"num_gpu": self.gpu_layers}} if self.gpu_layers else {}

    def warm(self) -> int:
        """Load the model now so the first question is fast. Returns bytes held on the GPU."""
        body = json.dumps({"model": self.model, "keep_alive": KEEP_ALIVE, **self._options()}).encode("utf-8")
        try:
            with urlopen(Request(f"{self.base_url}/api/generate", data=body, method="POST",
                                 headers={"Content-Type": "application/json"}),
                         timeout=self.timeout_seconds) as response:
                response.read()
            with urlopen(f"{self.base_url}/api/ps", timeout=10) as response:
                loaded = json.loads(response.read().decode("utf-8")).get("models", [])
        except HTTPError as exc:
            if self.gpu_layers:
                # A smaller GPU can't hold that many layers: let Ollama choose instead.
                self.gpu_layers = 0
                return self.warm()
            raise OllamaError(f"Could not load {self.model}: {exc}") from exc
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise OllamaError(f"Could not load {self.model}: {exc}") from exc
        return sum(int(m.get("size_vram", 0)) for m in loaded if m.get("name") == self.model)

    def list_models(self) -> list[str]:
        request = Request(f"{self.base_url}/api/tags", method="GET")
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise OllamaError(
                "Could not reach the local Ollama service. Start Ollama and try again."
            ) from exc
        return [model["name"] for model in payload.get("models", []) if "name" in model]

    def stream_chat(
        self, messages: Sequence[dict[str, str]]
    ) -> Iterator[str]:
        payload = json.dumps(
            {
                "model": self.model,
                "messages": list(messages),
                "stream": True,
                "think": False,
                # Default is 5 min; reloading then costs ~16 s on the next question.
                "keep_alive": KEEP_ALIVE,
                **self._options(),
            }
        ).encode("utf-8")
        request = Request(
            f"{self.base_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                for raw_line in response:
                    if not raw_line.strip():
                        continue
                    try:
                        chunk = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise OllamaError("Ollama returned an invalid response chunk.") from exc
                    if "error" in chunk:
                        raise OllamaError(f"Ollama error: {chunk['error']}")
                    content = chunk.get("message", {}).get("content", "")
                    if content:
                        yield content
                    if chunk.get("done"):
                        return
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise OllamaError(
                f"Ollama request failed ({exc.code}): {detail or exc.reason}"
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise OllamaError(
                "Could not complete the request with local Ollama. "
                "Check that Ollama is running and the model is available."
            ) from exc
