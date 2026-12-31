"""Run tagged commands in a separate local Windows terminal."""
from __future__ import annotations
import os, re, shlex, shutil, subprocess, tempfile
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

class TerminalExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=1000)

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

        try:
            # Keep an append-only history of commands submitted through the Bridge.
            # Commands must be single-line (validated above), so each entry stays readable.
            history_path = Path(__file__).resolve().parent.parent / "history.txt"
            with history_path.open("a", encoding="utf-8", newline="\\n") as history:
                timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                history.write(f"{timestamp} | {command}\\n")

            # A short batch wrapper captures the command output, then displays
            # that captured output in the visible console before it closes.
            with tempfile.TemporaryDirectory(prefix="openclaw-terminal-") as temp_dir:
                output_path = Path(temp_dir) / "output.txt"
                script_path = Path(temp_dir) / "run-command.cmd"
                script = "\r\n".join([
                    "@echo off",
                    "chcp 65001 >nul",
                    f'({command}) > "{output_path}" 2>&1',
                    'set "OPENCLAW_EXIT=%ERRORLEVEL%"',
                    f'type "{output_path}"',
                    "timeout /t 2 >nul",
                    "exit /b %OPENCLAW_EXIT%",
                    "",
                ])
                script_path.write_text(script, encoding="utf-8-sig")
                completed = subprocess.run(
                    [cmd, "/d", "/c", str(script_path)],
                    cwd=str(workspace),
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                    timeout=300,
                    close_fds=True,
                )
                output = output_path.read_text(encoding="utf-8", errors="replace") if output_path.exists() else ""
        except subprocess.TimeoutExpired:
            output = ""
            try:
                if output_path.exists():
                    output = output_path.read_text(encoding="utf-8", errors="replace")
            except (OSError, UnboundLocalError):
                pass
            return {"status": "timeout", "command": command, "stdout": output,
                    "exit_code": None, "error": "Command exceeded the 300-second limit."}
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not open a new terminal: {exc}") from exc

        return {
            "status": "completed" if completed.returncode == 0 else "failed",
            "command": command,
            "stdout": output,
            "exit_code": completed.returncode,
        }


    return router
