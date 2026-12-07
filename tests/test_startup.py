import sys
from unittest import mock
import unittest

from yuri import startup


class StartupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.winreg = mock.Mock()
        self.winreg.HKEY_CURRENT_USER = object()
        self.winreg.KEY_SET_VALUE = 2
        self.winreg.KEY_READ = 1
        self.winreg.REG_SZ = 1

    def _use_windows_registry(self):
        return (
            mock.patch("yuri.startup.sys.platform", "win32"),
            mock.patch.dict(sys.modules, {"winreg": self.winreg}),
        )

    def test_install_registers_windowed_desktop_launch_for_current_user(self) -> None:
        key = mock.MagicMock()
        self.winreg.CreateKeyEx.return_value = key
        platform_patch, registry_patch = self._use_windows_registry()
        with platform_patch, registry_patch:
            with mock.patch(
                "yuri.startup.sys.executable",
                r"C:\YURI Assistant\python.exe",
            ), mock.patch("yuri.startup.Path.is_file", return_value=True):
                command = startup.install_startup()

        self.assertEqual(
            command, r'"C:\YURI Assistant\pythonw.exe" -m yuri.gui --background'
        )
        self.winreg.SetValueEx.assert_called_once_with(
            key.__enter__.return_value,
            "YURI",
            0,
            self.winreg.REG_SZ,
            command,
        )

    def test_install_startup_fails_when_windowed_python_is_missing(self) -> None:
        platform_patch, registry_patch = self._use_windows_registry()
        with platform_patch, registry_patch:
            with mock.patch(
                "yuri.startup.sys.executable",
                r"C:\YURI Assistant\python.exe",
            ), mock.patch("yuri.startup.Path.is_file", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "pythonw.exe"):
                    startup.install_startup()

    def test_startup_status_returns_registered_command(self) -> None:
        key = mock.MagicMock()
        self.winreg.OpenKey.return_value = key
        self.winreg.QueryValueEx.return_value = (
            r'"pythonw.exe" -m yuri.gui',
            1,
        )

        platform_patch, registry_patch = self._use_windows_registry()
        with platform_patch, registry_patch:
            command = startup.get_startup_command()

        self.assertEqual(command, r'"pythonw.exe" -m yuri.gui')

    def test_remove_returns_false_when_startup_entry_is_absent(self) -> None:
        self.winreg.OpenKey.side_effect = FileNotFoundError

        platform_patch, registry_patch = self._use_windows_registry()
        with platform_patch, registry_patch:
            removed = startup.remove_startup()

        self.assertFalse(removed)

    def test_startup_registration_is_windows_only(self) -> None:
        with mock.patch("yuri.startup.sys.platform", "linux"):
            with self.assertRaisesRegex(RuntimeError, "only supported on Windows"):
                startup.get_startup_command()


if __name__ == "__main__":
    unittest.main()
