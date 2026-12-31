"""Regression tests for terminal command denylist validation."""
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from terminal_exec import validate_command


class TerminalCommandValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)
        (self.workspace / "hello.py").write_text("print('hello')", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_accepts_python_script_inside_workspace(self):
        parts, script = validate_command("python hello.py", self.workspace)
        self.assertEqual(parts, ["python-script"])
        self.assertEqual(script, (self.workspace / "hello.py").resolve())

    def test_accepts_quoted_script_path_with_spaces(self):
        script_path = self.workspace / "folder with spaces"
        script_path.mkdir()
        (script_path / "run me.py").write_text("print('ok')", encoding="utf-8")
        parts, script = validate_command('python "folder with spaces/run me.py"', self.workspace)
        self.assertEqual(parts, ["python-script"])
        self.assertEqual(script, (script_path / "run me.py").resolve())

    def test_rejects_python_path_outside_workspace(self):
        with tempfile.TemporaryDirectory() as other:
            outside = Path(other) / "outside.py"
            outside.write_text("print('no')", encoding="utf-8")
            with self.assertRaises(HTTPException) as raised:
                validate_command(f"python {outside}", self.workspace)
        self.assertEqual(raised.exception.status_code, 403)

    def test_rejects_missing_python_script(self):
        with self.assertRaises(HTTPException) as raised:
            validate_command("python missing.py", self.workspace)
        self.assertEqual(raised.exception.status_code, 404)

    def test_rejects_shell_operators(self):
        for command in ("git status; whoami", "python hello.py && whoami", "git status | more"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command, self.workspace)

    def test_allows_commands_outside_a_fixed_allowlist(self):
        # git pull was the motivating example; executable must exist on PATH.
        import shutil
        if shutil.which("git"):
            self.assertEqual(validate_command("git pull", self.workspace), (["git", "pull"], None))

    def test_blocks_dangerous_commands_and_subcommands(self):
        for command in (
            "format C:", "shutdown /s", "powershell -Command whoami",
            "cmd /c whoami", "git reset --hard", "git clean -fd",
            "python -c print(1)", "node -e console.log(1)",
        ):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command, self.workspace)

    def test_blocks_python_paths_outside_workspace_and_extra_arguments(self):
        for command in ("python hello.py --dangerous", "python -c print(1)"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command, self.workspace)


if __name__ == "__main__":
    unittest.main()
