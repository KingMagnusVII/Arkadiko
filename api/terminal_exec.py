"""Run tagged commands in a separate local Windows terminal."""
from __future__ import annotations
import os, re, shlex, shutil, subprocess, tempfile, threading, time
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from process_utils import terminate_process_tree

class TerminalExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=1000)

# Best-effort guardrail only; this denylist is not a security sandbox.
# Commands still execute with the API user's Windows permissions.
DENIED_COMMANDS = {
    "mkfs", "format", "mount", "umount", "fdisk", "dd", "parted",
    "diskpart", "sudo", "su", "passwd", "adduser", "useradd", "usermod",
    "groupadd", "chsh", "visudo", "shutdown", "reboot", "halt", "poweroff",
    "init", "iptables", "firewall", "netsh", "sfc", "bcdedit", "reg",
    "net", "sc", "runas", "cipher", "takeown", "remove-item",
    "clear-content", "set-content", "icacls", "diskmgmt.msc", "net1",
    "taskkill", "stop-computer", "restart-computer", "set-executionpolicy",
}
# Split for denylist inspection only; preserve the original shell command.
_COMMAND_BOUNDARY = re.compile(r"&&|\|\||[&|;<>]")

def _command_name(segment: str) -> str | None:
    segment = segment.strip()
    if not segment: return None
    try: parts = shlex.split(segment, posix=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Command quoting is invalid.") from exc
    if not parts: return None
    name = parts[0].strip("\"'").casefold().replace("\\", "/")
    return name.rsplit("/", 1)[-1]

def validate_command(command: str, workspace: Path) -> tuple[str, Path | None]:
    """Check command segments against the explicit denylist; allow shell syntax."""
    value = command.strip()
    if not value or any(ord(char) < 32 for char in value):
        raise HTTPException(status_code=422, detail="Command is blank or contains control characters.")
    for segment in _COMMAND_BOUNDARY.split(value):
        name = _command_name(segment)
        if name in DENIED_COMMANDS:
            raise HTTPException(status_code=403, detail=f"{name} is blocked by the terminal denylist.")
    return value, None

MAX_CAPTURE_BYTES = 64 * 1024


def _read_capture(path: Path) -> str:
    """Decode bounded console output and make truncation explicit."""
    if not path.exists():
        return ""
    # Read one byte beyond the limit to detect truncation without loading a
    # potentially huge command output file into API memory.
    with path.open("rb") as capture:
        data = capture.read(MAX_CAPTURE_BYTES + 1)
    truncated = len(data) > MAX_CAPTURE_BYTES
    if truncated:
        data = data[:MAX_CAPTURE_BYTES]
    # chcp 65001 makes cmd redirection UTF-8; tolerate UTF-16 tools too.
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        decoded = data.decode("utf-16", errors="replace")
    else:
        try:
            decoded = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Some legacy console programs still emit the active Windows code page.
            import locale
            decoded = data.decode(locale.getpreferredencoding(False), errors="replace")
    if truncated:
        decoded += "\n[Output truncated after 64 KiB to keep the execution report within extension storage limits.]"
    return decoded


def _build_terminal_script(command: str, stdout_path: Path, stderr_path: Path, exit_path: Path, captured_path: Path) -> str:
    """Build a BOM-free batch file that captures output, then leaves the console open."""
    return "\r\n".join([
        "@echo off",
        "chcp 65001 >nul",
        f'({command}) 1> "{stdout_path}" 2> "{stderr_path}"',
        'set "OPENCLAW_EXIT=%ERRORLEVEL%"',
        f'echo %OPENCLAW_EXIT%> "{exit_path}"',
        f'type "{stdout_path}"',
        f'if exist "{stderr_path}" (echo. & echo [stderr] & type "{stderr_path}")',
        # The marker follows both stream files and the exit-code file.
        f'echo captured> "{captured_path}"',
        "echo.",
        "echo Terminal is being kept open. Press any key to close it.",
        "pause >nul",
        "exit /b %OPENCLAW_EXIT%",
        "",
    ])

def _cleanup_terminal_directory(process: subprocess.Popen, directory: Path) -> None:
    """Remove capture files after the visible console exits."""
    try:
        process.wait()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def create_terminal_exec_router(require_token, workspace: Path) -> APIRouter:
    router = APIRouter(prefix="/v1/terminal", tags=["terminal"])

    @router.post("/execute", dependencies=[Depends(require_token)])
    def execute_terminal_command(body: TerminalExecRequest) -> dict[str, object]:
        command, _ = validate_command(body.command, workspace)
        if os.name != "nt":
            raise HTTPException(status_code=501, detail="Separate Windows terminals are only supported on Windows.")
        cmd = shutil.which("cmd.exe") or shutil.which("cmd")
        if not cmd:
            raise HTTPException(status_code=500, detail="Windows Command Prompt could not be found.")

        temp_path: Path | None = None
        process: subprocess.Popen | None = None
        try:
            history_path = Path(__file__).resolve().parent.parent / "history.txt"
            with history_path.open("a", encoding="utf-8", newline="\n") as history:
                timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                history.write(f"{timestamp} | {command}\n")

            # Capture output before the visible console pauses, so the API can
            # return the report without waiting for the user to close the window.
            temp_path = Path(tempfile.mkdtemp(prefix="openclaw-terminal-"))
            stdout_path = temp_path / "stdout.txt"
            stderr_path = temp_path / "stderr.txt"
            exit_path = temp_path / "exit-code.txt"
            captured_path = temp_path / "capture.done"
            script_path = temp_path / "run-command.cmd"
            script_path.write_text(
                _build_terminal_script(command, stdout_path, stderr_path, exit_path, captured_path),
                encoding="utf-8",
            )
            process = subprocess.Popen(
                [cmd, "/d", "/c", str(script_path)],
                cwd=str(workspace),
                creationflags=subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )

            deadline = time.monotonic() + 300
            while not captured_path.exists() and process.poll() is None:
                if time.monotonic() >= deadline:
                    terminate_process_tree(process.pid)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        # Preserve the API response even if Windows cannot reap
                        # the console process immediately; cleanup waits in background.
                        try:
                            process.kill()
                            process.wait(timeout=5)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    output = _read_capture(stdout_path)
                    error_output = _read_capture(stderr_path)
                    if process.poll() is None:
                        threading.Thread(
                            target=_cleanup_terminal_directory,
                            args=(process, temp_path),
                            daemon=True,
                        ).start()
                    else:
                        shutil.rmtree(temp_path, ignore_errors=True)
                    return {
                        "status": "timeout", "command": command,
                        "stdout": output, "stderr": error_output,
                        "exit_code": None,
                        "error": "Command exceeded the 300-second limit; its process tree was terminated where possible. Partial output is included where available.",
                    }
                time.sleep(0.05)

            output = _read_capture(stdout_path)
            error_output = _read_capture(stderr_path)
            try:
                exit_code = int(exit_path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                exit_code = process.poll()

            if captured_path.exists():
                threading.Thread(
                    target=_cleanup_terminal_directory,
                    args=(process, temp_path),
                    daemon=True,
                ).start()
            else:
                shutil.rmtree(temp_path, ignore_errors=True)
            completed_status = "completed" if exit_code == 0 else "failed"
        except OSError as exc:
            if temp_path is not None:
                if process is None:
                    shutil.rmtree(temp_path, ignore_errors=True)
                else:
                    threading.Thread(
                        target=_cleanup_terminal_directory,
                        args=(process, temp_path),
                        daemon=True,
                    ).start()
            raise HTTPException(status_code=500, detail=f"Could not open a new terminal: {exc}") from exc

        return {
            "status": completed_status,
            "command": command,
            "stdout": output,
            "stderr": error_output,
            "exit_code": exit_code,
        }

    return router
