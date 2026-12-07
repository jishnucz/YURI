"""Run an isolated, authenticated local Hermes Agent gateway for YURI."""

from __future__ import annotations

import atexit
from collections.abc import Iterator, Sequence
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import Event, Lock
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from yuri.ai.ollama import OllamaError
from yuri.ai.project_tools import ProjectToolServer, ProjectTools
from yuri.ai.reply import ReplyCancelled, ReplyControl


_MODEL = "hermes-agent"
_CONTEXT_LENGTH = 65536
_STARTUP_TIMEOUT_SECONDS = 360
_TERMINAL = {"completed", "partial", "failed", "cancelled", "interrupted"}
_SYSTEM_ENV = {
    "APPDATA", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATHEXT", "PATH",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE", "SYSTEMROOT",
    "TEMP", "TMP", "USERNAME", "USERPROFILE", "WINDIR",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HermesClient:
    model = _MODEL

    def __init__(
        self, ollama_url: str, ollama_model: str, timeout_seconds: int, data_dir: Path, workspace: Path | None
    ) -> None:
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model
        self.timeout_seconds = timeout_seconds
        self.data_dir = data_dir
        self.tools = ProjectTools(workspace)
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self._launch_lock = Lock()
        self._turn_lock = Lock()
        self._closed = Event()
        self._process: subprocess.Popen | None = None
        self._broker: ProjectToolServer | None = None
        self._profile_lock = None
        self._base_url = ""
        self._api_key = ""
        self._runs_ready = False
        self._atexit_registered = False

    @staticmethod
    def _launcher() -> Path:
        base_dir = os.environ.get("LOCALAPPDATA")
        launcher = Path(base_dir or ".") / "hermes" / "bin" / "hermes.exe"
        if os.name != "nt" or not base_dir or not launcher.is_file():
            raise OllamaError("Install Hermes Agent for Windows to enable Hermes.")
        return launcher

    def _json(self, url: str, payload: dict | None = None, *, key: str = "", timeout: float = 2) -> dict:
        own_headers = {"Accept": "application/json"}
        if key:
            own_headers["Authorization"] = f"Bearer {key}"
        if payload is not None:
            own_headers["Content-Type"] = "application/json"
        req = Request(url, json.dumps(payload).encode() if payload is not None else None, own_headers)
        with self._opener.open(req, timeout=timeout) as response:
            value = json.load(response)
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value

    def _api(self, path: str, payload: dict | None = None, *, timeout: float = 2) -> dict:
        return self._json(self._base_url + "/v1" + path, payload, key=self._api_key, timeout=timeout)

    def is_running(self) -> bool:
        process = self._process
        if process is None or process.poll() is not None:
            return False
        try:
            models = self._api("/models")["data"]
            return any(item.get("id") == _MODEL and item.get("owned_by") == "hermes" for item in models)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def _check_model(self) -> None:
        endpoint = urlsplit(self.ollama_url)
        if endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise OllamaError("Hermes in YURI requires a local Ollama endpoint.")
        if self.ollama_model.casefold().endswith((":cloud", "-cloud")):
            raise OllamaError("Choose a locally installed Hermes model with tool support.")
        try:
            model = self._json(self.ollama_url + "/api/show", {"model": self.ollama_model})
        except HTTPError as exc:
            if exc.code == 404:
                raise OllamaError(f"Install the Ollama model {self.ollama_model} for Hermes.") from exc
            raise OllamaError(f"Ollama could not inspect the Hermes model (HTTP {exc.code}).") from exc
        except (OSError, ValueError) as exc:
            raise OllamaError("Start Ollama before using Hermes.") from exc
        if model.get("remote_host") or model.get("remote_model"):
            raise OllamaError("Hermes in YURI requires a local model.")
        context = model.get("model_info", {})
        capabilities = model.get("capabilities")
        if not isinstance(capabilities, list) or "tools" not in capabilities or not isinstance(context, dict) or not any(
            key.endswith(".context_length") and isinstance(value, int) and value >= _CONTEXT_LENGTH
            for key, value in context.items()
        ):
            raise OllamaError(f"{self.ollama_model} needs tool support and at least 65,536 context tokens.")

    def check_setup(self) -> None:
        self._launcher()
        self._check_model()

    def _check_runs_api(self) -> None:
        try:
            capabilities = self._api("/capabilities")
        except HTTPError as exc:
            exc.close()
            if exc.code == 404:
                raise OllamaError("Update Hermes Agent for Windows. YURI requires the Runs API.") from exc
            raise
        features = capabilities.get("features")
        if not isinstance(features, dict) or not all(
            features.get(name) is True for name in ("run_submission", "run_status", "run_stop")
        ):
            raise OllamaError("Update Hermes Agent for Windows. YURI needs run status and cancellation support.")
        self._runs_ready = True

    def _ensure_running(self, control: ReplyControl) -> None:
        control.check()
        if self._closed.is_set():
            raise OllamaError("YURI's Hermes gateway has been closed.")
        launcher = self._launcher()
        self._check_model()
        if self._runs_ready and self.is_running():
            return
        control.status("Hermes · starting the local gateway · first launch may take a few minutes")
        if not self._stop_gateway():
            raise OllamaError("The previous YURI gateway is still running. Check the Hermes gateway log.")
        with self._launch_lock:
            control.check()
            if self._closed.is_set():
                raise ReplyCancelled()
            self._start(launcher)
            process = self._process
        deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
        while not self._closed.is_set() and time.monotonic() < deadline:
            control.check()
            if self.is_running():
                self._check_runs_api()
                return
            if process is None or process.poll() is not None:
                raise OllamaError(f"Hermes stopped during startup. See {self.data_dir / 'gateway.log'}.")
            control.cancelled.wait(0.3)
        control.check()
        raise OllamaError(f"Hermes took too long to start. See {self.data_dir / 'gateway.log'}.")

    def _start(self, launcher: Path) -> None:
        import msvcrt

        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock = (self.data_dir / "yuri-gateway.lock").open("a+b")
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            lock.close()
            raise OllamaError("Hermes is already in use by another YURI session.") from exc
        self._profile_lock = lock
        config_path = self.data_dir / "config.yaml"
        marker = self.data_dir / "managed-by-yuri"
        if config_path.exists() and not marker.is_file():
            raise OllamaError("The configured Hermes data folder already belongs to another application.")
        marker.touch()
        self._broker = ProjectToolServer(self.tools)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self._base_url = f"http://127.0.0.1:{port}"
        self._api_key = secrets.token_urlsafe(32)
        config = {
            "model": {
                "provider": "custom", "default": self.ollama_model, "base_url": self.ollama_url + "/v1",
                "context_length": _CONTEXT_LENGTH, "ollama_num_ctx": _CONTEXT_LENGTH,
            },
            "agent": {"reasoning_effort": "none", "max_turns": 8},
            "gateway": {"standalone": True},
            "memory": {"memory_enabled": False, "user_profile_enabled": False},
            "telemetry": {"shared_metrics": {"enabled": False, "send": False}},
            "tools": {"tool_search": {"enabled": "off"}},
            "platform_toolsets": {"api_server": ["yuri_project"]},
            "mcp_servers": {
                "yuri_project": {
                    "url": "http://127.0.0.1:${YURI_PROJECT_PORT}/mcp",
                    "headers": {"Authorization": "Bearer ${YURI_PROJECT_TOKEN}"},
                    "timeout": 100,
                },
            },
        }
        # Hermes reads JSON as YAML. Keep the two per-launch credentials in the child environment.
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        env = self._environment()
        env.update({
            "API_SERVER_ENABLED": "true",
            "API_SERVER_HOST": "127.0.0.1",
            "API_SERVER_PORT": str(port),
            "API_SERVER_KEY": self._api_key,
            "API_SERVER_MODEL_NAME": _MODEL,
            "YURI_PROJECT_PORT": str(self._broker.server_port),
            "YURI_PROJECT_TOKEN": self._broker.token,
        })
        with (self.data_dir / "gateway.log").open("ab") as log:
            self._process = subprocess.Popen(
                [str(launcher), "gateway", "run"], cwd=self.data_dir, env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        if not self._atexit_registered:
            atexit.register(self.close)
            self._atexit_registered = True

    def _environment(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if key.upper() in _SYSTEM_ENV}
        env["HERMES_HOME"] = str(self.data_dir.resolve())
        env["HERMES_KANBAN_DISPATCH_IN_GATEWAY"] = "0"
        return env

    def _stop_gateway(self, *, graceful: bool = False) -> bool:
        with self._launch_lock:
            self._runs_ready = False
            if graceful and self.is_running():
                process = self._process
                try:
                    subprocess.run(
                        [str(self._launcher()), "gateway", "stop"], cwd=self.data_dir, env=self._environment(),
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW, timeout=8, check=False,
                    )
                    if process is not None:
                        process.wait(timeout=2)
                except (OSError, OllamaError, subprocess.TimeoutExpired):
                    pass
            process, self._process = self._process, None
            broker, self._broker = self._broker, None
            if process is not None and process.poll() is None:
                try:
                    taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
                    subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=False)
                except OSError:
                    pass
                except subprocess.TimeoutExpired:
                    pass
                if process.poll() is None:
                    try:
                        process.terminate()
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            if broker is not None:
                broker.shutdown()
                broker.server_close()
            if process is not None and process.poll() is None:
                self._process = process
                return False
            if self._profile_lock is not None:
                self._profile_lock.close()
                self._profile_lock = None
            return True

    def close(self) -> None:
        self._closed.set()
        if self.tools.control is not None:
            self.tools.control.cancel()
        stopped = self._stop_gateway(graceful=True)
        if stopped and self._atexit_registered:
            atexit.unregister(self.close)
            self._atexit_registered = False

    def _stop_run(self, path: str) -> str:
        try:
            self._api(path + "/stop", {})
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                status = self._api(path).get("status")
                if status in _TERMINAL:
                    return f"Hermes · run ended ({status})"
                time.sleep(0.25)
        except (OSError, ValueError):
            pass
        if self._stop_gateway():
            return "Hermes · stopped the YURI gateway"
        return "Hermes · could not confirm the gateway stopped"

    def stream_chat(self, messages: Sequence[dict[str, str]], control: ReplyControl | None = None) -> Iterator[str]:
        control = control or ReplyControl()
        with self._turn_lock:
            run_path = ""
            finished = False
            try:
                self.tools.control = control
                self._ensure_running(control)
                control.check()
                control.status("Hermes · connected · working")
                run = self._api("/runs", {
                    "model": self.model, "input": messages[-1]["content"],
                    "instructions": messages[0]["content"], "conversation_history": messages[1:-1],
                }, timeout=8)
                run_id = run["run_id"]
                if not isinstance(run_id, str) or not run_id.startswith("run_") or not run_id[4:].isalnum():
                    raise ValueError("Invalid run ID")
                run_path = f"/runs/{run_id}"
                deadline = time.monotonic() + self.timeout_seconds
                last_contact = time.monotonic()
                while time.monotonic() < deadline:
                    control.check()
                    try:
                        result = self._api(run_path)
                    except (URLError, TimeoutError):
                        if time.monotonic() - last_contact >= 15:
                            raise
                        control.cancelled.wait(0.5)
                        continue
                    last_contact = time.monotonic()
                    status = result.get("status")
                    if status in _TERMINAL:
                        finished = True
                        if status == "completed" and isinstance(result.get("output"), str) and result["output"].strip():
                            control.status("Hermes · connected · task complete")
                            yield result["output"]
                            return
                        raise OllamaError(f"Hermes ended the task ({status}). Check Ollama and the Hermes gateway log.")
                    control.cancelled.wait(0.6)
                raise OllamaError("Hermes timed out. Check Ollama and the Hermes gateway log before retrying.")
            except HTTPError as exc:
                raise OllamaError(f"The local Hermes gateway refused the request (HTTP {exc.code}).") from exc
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise OllamaError(f"YURI lost its Hermes connection. See {self.data_dir / 'gateway.log'}.") from exc
            finally:
                self.tools.control = None
                if not finished:
                    if run_path:
                        control.hermes_stop = self._stop_run(run_path)
                    else:
                        stopped = self._stop_gateway()
                        control.hermes_stop = ("Hermes · gateway stopped" if stopped else
                                               "Hermes · could not confirm the gateway stopped")
