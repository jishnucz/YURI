"""The only file tools available to YURI's Hermes gateway."""

from __future__ import annotations

from difflib import unified_diff
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ntpath
import os
from pathlib import Path, PureWindowsPath
import secrets
import stat
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from typing import Any

from yuri.ai.reply import ReplyCancelled, ReplyControl


_TEXT_LIMIT = 64 * 1024
_SOURCE_SUFFIXES = {
    ".cfg", ".css", ".html", ".ini", ".js", ".jsx", ".json", ".md", ".ps1",
    ".py", ".rst", ".toml", ".ts", ".tsx", ".txt", ".yaml", ".yml",
}
_PRIVATE_NAMES = {"credentials", "secrets", "token", "tokens", "passwords", "node_modules", "venv", "__pycache__"}
_PRIVATE_PREFIXES = ("credentials", "client_secret", "google-oauth")
_is_reserved = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())


def _tool(name: str, description: str, **arguments: str) -> dict:
    return {
        "name": name, "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {key: {"type": "string", "description": value} for key, value in arguments.items()},
            "required": list(arguments),
            "additionalProperties": False,
        },
    }


_TOOLS = [
    _tool("list_files", "List source files in a project directory.",
          path="Project-relative directory, or . for the root."),
    _tool("read_file", "Read a UTF-8 project source file.", path="Project-relative file path."),
    _tool("edit_file", "Replace one exact text match in an existing project file after user approval.",
          path="Project-relative file path.", before="Exact non-empty text that occurs once.",
          after="Replacement text."),
]


class ProjectTools:
    def __init__(self, workspace: Path | None) -> None:
        self.workspace = workspace.resolve() if workspace is not None else None
        self.control: ReplyControl | None = None
        self._edit_lock = Lock()

    def _path(self, value: str) -> Path:
        if self.workspace is None:
            raise ValueError("YURI was installed without its project checkout.")
        relative = Path(value)
        if relative.anchor or any(
            part in {".."} or part.startswith(".") or ":" in part or part != part.rstrip(" .")
            or part.casefold() in _PRIVATE_NAMES or Path(part).stem.casefold() in _PRIVATE_NAMES
            or part.casefold().startswith(_PRIVATE_PREFIXES)
            or _is_reserved(part)
            for part in relative.parts
        ):
            raise ValueError("Choose a visible, project-relative source path.")
        path = self.workspace
        for part in relative.parts:
            path /= part
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("Linked files and directories are outside the project tools' scope.")
        return path

    def _source(self, value: str) -> Path:
        path = self._path(value)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.suffix.lower() not in _SOURCE_SUFFIXES:
            raise ValueError("Choose a project text or source file.")
        return path

    def _read(self, path: Path) -> bytes:
        with path.open("rb") as file:
            content = file.read(_TEXT_LIMIT + 1)
        if len(content) > _TEXT_LIMIT:
            raise ValueError("This file exceeds the 64 KiB project tool limit.")
        return content

    def call(self, name: str, arguments: dict) -> str:
        control = self.control
        if control is None:
            raise ValueError("No active YURI turn.")
        control.check()
        control.project_used.set()
        value = arguments["path"]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("A project-relative path is required.")
        if name == "list_files":
            directory = self._path(value)
            label = directory.relative_to(self.workspace).as_posix()
            control.activity(f"Listing {label}")
            entries = []
            for child in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
                relative = child.relative_to(self.workspace).as_posix()
                try:
                    path = self._path(relative)
                    if not path.is_dir():
                        self._source(relative)
                except (OSError, ValueError):
                    continue
                entries.append(relative + ("/" if path.is_dir() else ""))
            control.activity(f"Listed {label}")
            return "\n".join(entries[:200]) or "No project source files found here."
        path = self._source(value)
        label = path.relative_to(self.workspace).as_posix()
        if name == "read_file":
            control.activity(f"Reading {label}")
            content = self._read(path).decode("utf-8")
            control.activity(f"Read {label}")
            return content
        if name != "edit_file":
            raise ValueError("Unknown project tool.")
        with self._edit_lock:
            return self._edit(control, label, arguments["before"], arguments["after"])

    def _edit(self, control: ReplyControl, label: str, before: str, after: str) -> str:
        control.check()
        path = self._source(label)
        control.activity(f"Reading {label} for a proposed edit")
        original = self._read(path)
        old_text = original.decode("utf-8")
        normalized = old_text.replace("\r\n", "\n")
        if not isinstance(before, str) or not isinstance(after, str) or not before:
            raise ValueError("Provide the exact original and replacement text.")
        before, after = before.replace("\r\n", "\n"), after.replace("\r\n", "\n")
        if normalized.count(before) != 1 or before == after:
            raise ValueError("The original text must match exactly once and the replacement must differ.")
        changed = normalized.replace(before, after, 1)
        if b"\r\n" in original:
            # Preserve the existing line endings, including mixed files outside the edit.
            start = normalized.index(before)
            end = start + len(before)
            start = _original_index(old_text, start)
            end = _original_index(old_text, end)
            changed = old_text[:start] + after.replace("\n", "\r\n") + old_text[end:]
        updated = changed.encode("utf-8")
        if len(updated) > _TEXT_LIMIT or not changed.strip():
            raise ValueError("The result must be a non-empty file under 64 KiB.")
        lines = unified_diff(old_text.splitlines(keepends=True), changed.splitlines(keepends=True),
                             fromfile=label, tofile=label)
        diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                       for line in lines)
        control.activity(f"Waiting for approval to edit {label}")
        if not control.approve(label, diff):
            control.activity(f"Edit declined for {label}")
            return "Edit declined or approval unavailable. The file was left unchanged."
        control.check()
        control.activity(f"Changing {label}")
        with NamedTemporaryFile(dir=path.parent, prefix=".yuri-", delete=False) as file:
            temporary = Path(file.name)
            file.write(updated)
        try:
            def replace() -> None:
                if self._read(self._source(label)) != original:
                    raise ValueError("The file changed during review. Request a new approval.")
                os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
                os.replace(temporary, path)
                control.changed_files.append(label)

            control.commit(replace)
        finally:
            temporary.unlink(missing_ok=True)
        control.activity(f"Changed {label}")
        return f"Updated {label} with the user's approval."


def _original_index(text: str, normalized_index: int) -> int:
    # Each CRLF occupies one position in the model's normalized view.
    index = 0
    for _ in range(normalized_index):
        index += 2 if text.startswith("\r\n", index) else 1
    return index


class ProjectToolServer(ThreadingHTTPServer):
    """Stateless JSON MCP transport on loopback, authenticated per gateway launch."""

    def __init__(self, tools: ProjectTools) -> None:
        self.tools = tools
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", 0), _McpHandler)
        Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()


class _McpHandler(BaseHTTPRequestHandler):
    server: ProjectToolServer

    def log_message(self, _format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        self.send_error(405)

    def do_POST(self) -> None:
        if self.path != "/mcp" or not secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), f"Bearer {self.server.token}".encode()
        ):
            self.send_error(403)
            return
        self.connection.settimeout(5)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= _TEXT_LIMIT * 8:
                raise ValueError()
            request = json.loads(self.rfile.read(size))
            method = request["method"]
            params = request.get("params", {})
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if "id" not in request:
            self.send_response(202)
            self.end_headers()
            return
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "serverInfo": {"name": "YURI project tools", "version": "1.0"},
                "capabilities": {"tools": {}},
            }
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/list":
            response["result"] = {"tools": _TOOLS}
        elif method == "tools/call":
            try:
                result = self.server.tools.call(params["name"], params.get("arguments", {}))
            except (OSError, KeyError, ValueError, TypeError, ReplyCancelled) as exc:
                control = self.server.tools.control
                if control is not None and not control.cancelled.is_set():
                    control.activity("A Hermes project tool could not finish. Check the requested path or edit.")
                result = str(exc) if isinstance(exc, ValueError) else "The project tool could not finish."
                response["result"] = {"isError": True, "content": [{"type": "text", "text": result}]}
            else:
                response["result"] = {"content": [{"type": "text", "text": result}]}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
