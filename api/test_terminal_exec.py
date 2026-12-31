"""Regression tests for terminal command denylist validation."""
import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from terminal_exec import validate_command


class TerminalCommandValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_rejects_exact_requested_denylist(self):
        blocked = [
            "mkfs", "format", "mount", "umount", "fdisk", "dd", "parted",
            "diskpart", "sudo", "su", "passwd", "adduser", "useradd", "usermod",
            "groupadd", "chsh", "visudo", "shutdown", "reboot", "halt", "poweroff",
            "init", "iptables", "firewall", "netsh", "sfc", "bcdedit", "reg",
            "net", "sc", "runas", "cipher", "takeown", "Remove-Item",
            "Clear-Content", "Set-Content", "icacls", "diskmgmt.msc", "net1",
            "taskkill", "Stop-Computer", "Restart-Computer", "Set-ExecutionPolicy",
        ]
        for command in blocked:
            with self.subTest(command=command), self.assertRaises(HTTPException) as raised:
                validate_command(command, self.workspace)
            self.assertEqual(raised.exception.status_code, 403)

    def test_denylist_is_case_insensitive(self):
        for command in ("REMOVE-ITEM", "sEt-CoNtEnT", "STOP-COMPUTER"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command, self.workspace)

    def test_allows_commands_not_in_the_denylist(self):
        # Interpreters and Python inline execution are intentionally not blocked.
        for executable in ("python", "cmd", "powershell", "bash"):
            if shutil.which(executable):
                parts, script = validate_command(executable + " --help", self.workspace)
                self.assertEqual(parts, [executable, "--help"])
                self.assertIsNone(script)

    def test_allows_git_pull_when_git_is_available(self):
        if shutil.which("git"):
            self.assertEqual(validate_command("git pull", self.workspace), (["git", "pull"], None))

    def test_rejects_shell_operators(self):
        for command in ("git status; whoami", "python hello.py && whoami", "git status | more"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command, self.workspace)


if __name__ == "__main__":
    unittest.main()
