"""Regression tests for terminal command validation and capture scripts."""
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from pydantic import ValidationError

from terminal_exec import TerminalExecRequest, _build_terminal_script, _read_capture, validate_command


class TerminalExecutionTests(unittest.TestCase):
    def test_execution_requests_require_a_stable_idempotency_key(self):
        with self.assertRaises(ValidationError):
            TerminalExecRequest(command="echo hello")
        with self.assertRaises(ValidationError):
            TerminalExecRequest(command="echo hello", request_id="not-a-stable-id", tab_id=7)
        request = TerminalExecRequest(
            command="echo hello", request_id="0123456789abcdef0123456789abcdef",
            tab_id=7
        )
        self.assertEqual(request.request_id, "0123456789abcdef0123456789abcdef")
        self.assertEqual(request.tab_id, 7)

    def test_capture_script_uses_crlf_and_exits_after_writing_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = _build_terminal_script(
                "echo hello",
                root / "stdout.txt",
                root / "stderr.txt",
                root / "exit-code.txt",
                root / "capture.done",
            )

        self.assertIn("\r\n", script)
        self.assertNotIn("\n", script.replace("\r\n", ""))
        self.assertLess(script.index("exit-code.txt"), script.index("capture.done"))
        self.assertNotIn("pause", script.lower())
        self.assertIn("exit /b %OPENCLAW_EXIT%", script)
        self.assertLess(script.index("capture.done"), script.index("exit /b %OPENCLAW_EXIT%"))
        self.assertTrue(script.endswith("\r\n"))

    def test_capture_reader_handles_missing_and_utf8_files(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.txt"
            self.assertEqual(_read_capture(missing), "")
            output = Path(directory) / "stdout.txt"
            output.write_bytes("hello ✓".encode("utf-8"))
            self.assertEqual(_read_capture(output), "hello ✓")

    def test_capture_reader_handles_utf16_and_truncates_large_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "stdout.txt"
            output.write_bytes("legacy output".encode("utf-16"))
            self.assertEqual(_read_capture(output), "legacy output")
            output.write_bytes(b"x" * (64 * 1024 + 1))
            result = _read_capture(output)
            self.assertTrue(result.startswith("x" * (64 * 1024)))
            self.assertIn("Output truncated after 64 KiB", result)

    def test_denied_direct_command_is_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            validate_command("format C:", Path.cwd())
        self.assertEqual(raised.exception.status_code, 403)

    def test_denied_commands_are_detected_after_shell_operators(self):
        for command in ("git status && shutdown", "echo hello | Remove-Item file.txt", "whoami; format"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command, Path.cwd())

    def test_valid_shell_command_is_preserved(self):
        command = 'cd "C:\\Magnus\\Code\\Agents_Test" && git pull'
        validated, script_path = validate_command(command, Path.cwd())
        self.assertEqual(validated, command)
        self.assertIsNone(script_path)


if __name__ == "__main__":
    unittest.main()
