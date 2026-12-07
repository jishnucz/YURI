"""Opt-in Windows sign-in startup registration for YURI."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "YURI"


def _windows_registry() -> ModuleType:
    if sys.platform != "win32":
        raise RuntimeError("YURI sign-in startup is only supported on Windows.")
    import winreg

    return winreg


def install_startup() -> str:
    winreg = _windows_registry()
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise RuntimeError(f"Windowed Python executable was not found: {pythonw}")
    command = subprocess.list2cmdline([str(pythonw), "-m", "yuri.gui", "--background"])
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        _RUN_KEY,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, command)
    return command


def install_desktop_shortcut() -> Path:
    """Create Desktop\\YURI.lnk that runs the venv's pythonw (no console, right packages)."""
    _windows_registry()  # Windows-only guard
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise RuntimeError(f"Windowed Python executable was not found: {pythonw}")
    # Paths go in through the environment so quoting can't break the script.
    script = (
        "$desktop = [Environment]::GetFolderPath('Desktop'); "
        "$link = Join-Path $desktop 'YURI.lnk'; "
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link); "
        "$s.TargetPath = $env:YURI_PYTHONW; $s.Arguments = '-m yuri.gui'; "
        "$s.WorkingDirectory = $env:YURI_HOME; $s.Description = 'YURI personal assistant'; "
        "$s.IconLocation = \"$env:SystemRoot\\System32\\shell32.dll,277\"; "
        "$s.Save(); Write-Output $link"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        env={**os.environ, "YURI_PYTHONW": str(pythonw), "YURI_HOME": str(Path.home())},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
        timeout=30,
    )
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(result.stderr.strip() or "PowerShell could not create the shortcut.")
    return Path(result.stdout.strip())


def remove_startup() -> bool:
    winreg = _windows_registry()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            _RUN_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.DeleteValue(key, _VALUE_NAME)
    except FileNotFoundError:
        return False
    return True


def get_startup_command() -> str | None:
    winreg = _windows_registry()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            _RUN_KEY,
            0,
            winreg.KEY_READ,
        ) as key:
            command, _value_type = winreg.QueryValueEx(key, _VALUE_NAME)
    except FileNotFoundError:
        return None
    return str(command)
