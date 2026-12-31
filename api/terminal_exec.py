"""Run tagged commands in a separate local Windows terminal."""
from __future__ import annotations
import os, re, shlex, shutil, subprocess, tempfile, threading, time
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
import uuid

class TerminalExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=1000)

class TerminalProgressRequest(BaseModel):
    execution_id: str = Field(min_length=1, max_length=64)
    stage: str = Field(pattern="^(extension_received|chatgpt_delivered)$")

# Active executions map to their temporary checkpoint directories.
_TERMINAL_PROGRESS: dict[str, Path] = {}
_TERMINAL_PROGRESS_LOCK = threading.Lock()


def _forget_terminal_progress(execution_id: str) -> None:
    """Drop a progress entry once its console can no longer accept checkpoints."""
    with _TERMINAL_PROGRESS_LOCK:
        _TERMINAL_PROGRESS.pop(execution_id, None)

# Explicit command denylist; names are compared case-insensitively.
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


def _build_terminal_script(command: str, stdout_path: Path, stderr_path: Path, exit_path: Path, captured_path: Path, checkpoint_dir: Path | None = None) -> str:
    """Build a BOM-free batch file that prints handoff checkpoints."""
    # Keep the original five-argument helper contract for callers and tests.
    checkpoint_dir = checkpoint_dir or captured_path.parent
    return "\r\n".join([
        "@echo off",
        "chcp 65001 >nul",
        "echo [OpenClaw checkpoint 1/5] Done with this step: Windows terminal launched.",
        f'({command}) 1> "{stdout_path}" 2> "{stderr_path}"',
        'set "OPENCLAW_EXIT=%ERRORLEVEL%"',
        f'echo %OPENCLAW_EXIT%> "{exit_path}"',
        f'type "{stdout_path}"',
        f'if exist "{stderr_path}" (echo. & echo [stderr] & type "{stderr_path}")',
        # The marker follows both stream files and the exit-code file.
        f'echo captured> "{captured_path}"',
        "echo [OpenClaw checkpoint 2/5] Done with this step: stdout, stderr and exit code captured.",
        f'call :wait_for_file "{checkpoint_dir / "checkpoint-api-response.done"}" "[OpenClaw checkpoint 3/5] Done with this step: API response prepared."',
        f'call :wait_for_file "{checkpoint_dir / "checkpoint-extension-received.done"}" "[OpenClaw checkpoint 4/5] Done with this step: extension received the API response."',
        f'call :wait_for_file "{checkpoint_dir / "checkpoint-chatgpt-delivered.done"}" "[OpenClaw checkpoint 5/5] Done with this step: ChatGPT confirmed the report was sent."',
        "echo.",
        "echo Terminal is being kept open. Press any key to close it.",
        "pause >nul",
        "exit /b %OPENCLAW_EXIT%",
        ":wait_for_file",
        "set /a CHECKPOINT_WAIT=0",
        ":wait_for_file_loop",
        'if exist "%~1" (echo %~2& goto :eof)',
        'if %CHECKPOINT_WAIT% GEQ 300 (echo Timed out waiting for checkpoint: %~2& goto :eof)',
        "timeout /t 1 /nobreak >nul",
        "set /a CHECKPOINT_WAIT+=1",
        "goto wait_for_file_loop",
        "exit /b %OPENCLAW_EXIT%",
        "",
    ])


def _cleanup_terminal_directory(process: subprocess.Popen, directory: Path, execution_id: str) -> None:
    """Remove capture files and progress state after the console exits."""
    try:
        process.wait()
    finally:
        _forget_terminal_progress(execution_id)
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
            # Keep an append-only history of commands submitted through the Bridge.
            # Commands must be single-line (validated above), so each entry stays readable.
            history_path = Path(__file__).resolve().parent.parent / "history.txt"
            with history_path.open("a", encoding="utf-8", newline="\n") as history:
                timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                history.write(f"{timestamp} | {command}\n")

            # Capture output before the terminal's optional pause. The API must not
            # wait for the user to close the visible console before delivering results.
            temp_path = Path(tempfile.mkdtemp(prefix="openclaw-terminal-"))
            stdout_path = temp_path / "stdout.txt"
            stderr_path = temp_path / "stderr.txt"
            exit_path = temp_path / "exit-code.txt"
            captured_path = temp_path / "capture.done"
            execution_id = uuid.uuid4().hex
            script_path = temp_path / "run-command.cmd"
            script = _build_terminal_script(command, stdout_path, stderr_path, exit_path, captured_path, temp_path)
            # Plain UTF-8 avoids a BOM that cmd.exe would interpret as command text.
            script_path.write_text(script, encoding="utf-8")
            process = subprocess.Popen(
                [cmd, "/d", "/c", str(script_path)],
                cwd=str(workspace),
                creationflags=subprocess.CREATE_NEW_CONSOLE,
                close_fds=True,
            )
            with _TERMINAL_PROGRESS_LOCK:
                _TERMINAL_PROGRESS[execution_id] = temp_path

            # Wait for capture only; the visible terminal may remain paused afterwards.
            deadline = time.monotonic() + 300
            while not captured_path.exists() and process.poll() is None:
                if time.monotonic() >= deadline:
                    process.kill()
                    process.wait()
                    output = _read_capture(stdout_path)
                    error_output = _read_capture(stderr_path)
                    _forget_terminal_progress(execution_id)
                    shutil.rmtree(temp_path, ignore_errors=True)
                    return {
                        "status": "timeout", "command": command, "execution_id": execution_id,
                        "stdout": output, "stderr": error_output,
                        "exit_code": None,
                        "error": "Command exceeded the 300-second limit; partial output is included where available.",
                    }
                time.sleep(0.05)

            output = _read_capture(stdout_path)
            error_output = _read_capture(stderr_path)
            try:
                exit_code = int(exit_path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                exit_code = process.poll()
            if captured_path.exists():
                # Keep the console and its batch file alive, but release temporary
                # capture files once the user eventually dismisses the paused window.
                threading.Thread(
                    target=_cleanup_terminal_directory,
                    args=(process, temp_path, execution_id),
                    daemon=True,
                ).start()
            else:
                _forget_terminal_progress(execution_id)
                shutil.rmtree(temp_path, ignore_errors=True)
            completed_status = "completed" if exit_code == 0 else "failed"
        except OSError as exc:
            # Failures before Popen succeeds have no live console to own cleanup.
            # Once launched, the background waiter owns the directory until the
            # paused terminal exits; never delete files while cmd.exe may use them.
            if temp_path is not None:
                if process is None:
                    if "execution_id" in locals():
                        _forget_terminal_progress(execution_id)
                    shutil.rmtree(temp_path, ignore_errors=True)
                else:
                    # Popen succeeded but a later capture operation failed. Keep
                    # files available to the live console, then clean them on exit.
                    threading.Thread(
                        target=_cleanup_terminal_directory,
                        args=(process, temp_path, execution_id),
                        daemon=True,
                    ).start()
            raise HTTPException(status_code=500, detail=f"Could not open a new terminal: {exc}") from exc

        # Signal stage three only after the capture and response fields are ready.
        (temp_path / "checkpoint-api-response.done").write_text("done", encoding="ascii")
        return {
            "status": completed_status,
            "command": command,
            "execution_id": execution_id,
            "stdout": output,
            "stderr": error_output,
            "exit_code": exit_code,
        }


    @router.post("/progress", dependencies=[Depends(require_token)])
    def report_terminal_progress(body: TerminalProgressRequest) -> dict[str, bool]:
        """Release the matching visible-console checkpoint from the extension."""
        with _TERMINAL_PROGRESS_LOCK:
            directory = _TERMINAL_PROGRESS.get(body.execution_id)
        if directory is None or not directory.exists():
            raise HTTPException(status_code=404, detail="Terminal execution is no longer active.")
        marker = (
            "checkpoint-extension-received.done"
            if body.stage == "extension_received"
            else "checkpoint-chatgpt-delivered.done"
        )
        temporary = directory / (marker + ".tmp")
        temporary.write_text("done", encoding="ascii")
        os.replace(temporary, directory / marker)
        return {"ok": True}

    return router
