"""Regression tests for terminal command denylist validation."""
import tempfile, unittest
from pathlib import Path
from fastapi import HTTPException
from terminal_exec import validate_command, _read_capture, _build_terminal_script

class TerminalCaptureTests(unittest.TestCase):
    def test_batch_script_uses_crlf_and_signals_capture_before_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = _build_terminal_script(
                "echo hello", root / "stdout.txt", root / "stderr.txt",
                root / "exit-code.txt", root / "capture.done"
            )
            self.assertIn("\r\n", script)
            self.assertNotIn("\n", script.replace("\r\n", ""))
            self.assertLess(script.index("exit-code.txt"), script.index("capture.done"))
            self.assertLess(script.index("capture.done"), script.index("pause >nul"))
            self.assertIn("checkpoint-api-response.done", script)
            self.assertIn("checkpoint-extension-received.done", script)
            self.assertIn("checkpoint-chatgpt-delivered.done", script)
            self.assertTrue(script.endswith("\r\n"))

    def test_missing_capture_file_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(_read_capture(Path(directory) / "missing.txt"), "")

    def test_reads_utf8_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stdout.txt"
            path.write_bytes("hello ✓".encode("utf-8"))
            self.assertEqual(_read_capture(path), "hello ✓")

    def test_reads_utf16_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stdout.txt"
            path.write_bytes("legacy output".encode("utf-16"))
            self.assertEqual(_read_capture(path), "legacy output")

    def test_marks_truncated_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stdout.txt"
            path.write_bytes(b"x" * (64 * 1024 + 1))
            result = _read_capture(path)
            self.assertTrue(result.startswith("x" * (64 * 1024)))
            self.assertIn("Output truncated after 64 KiB", result)


class TerminalCommandValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.workspace=Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()
    def test_rejects_exact_requested_denylist(self):
        blocked=["mkfs","format","mount","umount","fdisk","dd","parted","diskpart","sudo","su","passwd","adduser","useradd","usermod","groupadd","chsh","visudo","shutdown","reboot","halt","poweroff","init","iptables","firewall","netsh","sfc","bcdedit","reg","net","sc","runas","cipher","takeown","Remove-Item","Clear-Content","Set-Content","icacls","diskmgmt.msc","net1","taskkill","Stop-Computer","Restart-Computer","Set-ExecutionPolicy"]
        for command in blocked:
            with self.subTest(command=command), self.assertRaises(HTTPException) as raised:
                validate_command(command,self.workspace)
            self.assertEqual(raised.exception.status_code,403)
    def test_denylist_is_case_insensitive(self):
        for command in ("REMOVE-ITEM","sEt-CoNtEnT","STOP-COMPUTER"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command,self.workspace)
    def test_allows_shell_operators_and_chaining(self):
        commands=('cd "C:\\Magnus\\Code\\Agents_Test" && git pull',"git status; whoami","python hello.py && whoami","git status | more","echo hello > output.txt","git status || echo failed")
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(validate_command(command,self.workspace),(command,None))
    def test_blocks_denylisted_commands_after_operators(self):
        for command in ("git status && shutdown","echo hello | Remove-Item file.txt","whoami; format"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command,self.workspace)

if __name__=="__main__": unittest.main()
