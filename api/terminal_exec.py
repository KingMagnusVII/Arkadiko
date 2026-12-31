"""Run tagged commands in a separate local Windows terminal.

This feature is independent of OpenClaw task execution. The configured command
denylist is a guardrail, not a sandbox.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field


class TerminalExecRequest(BaseModel):
    """A single command requested through the terminal marker."""

    command: str = Field(min_length=1, max_length=1000)


# Explicit command denylist requested for local terminal execution.
# Names are compared case-insensitively, including PowerShell cmdlets.
DENIED_COMMANDS = {
    "mkfs", "format", "mount", "umount", "fdisk", "dd", "parted",
    "diskpart", "sudo", "su", "passwd", "adduser", "useradd", "usermod",
    "groupadd", "chsh", "visudo", "shutdown", "reboot", "halt", "poweroff",
    "init", "iptables", "firewall", "netsh", "sfc", "bcdedit", "reg",
    "net", "sc", "runas", "cipher", "takeown", "remove-item",
    "clear-content", "set-content", "icacls", "diskmgmt.msc", "net1",
    "taskkill", "stop-computer", "restart-computer", "set-executionpolicy",
}

def validate_command(command: str, workspace: Path) -> tuple[list[str], Path | None]:
    """Parse a command, rejecting blocked operations and unsafe shell syntax."""
    value = command.strip()
    if not value or any(ord(char) < 32 for char in value):
        raise HTTPException(status_code=422, detail="Command is blank or contains control characters.")

    # Do not allow command composition or PowerShell expression syntax.
    if re.search(r"[;&|<>\x60$(){}]", value):
        raise HTTPException(status_code=403, detail="Shell operators and expressions are not allowed.")

    try:
        parts = shlex.split(value, posix=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Command quoting is invalid.") from exc
    if not parts:
        raise HTTPException(status_code=422, detail="Command is blank.")

    executable = parts[0].casefold()
    if executable in DENIED_COMMANDS:
        raise HTTPException(status_code=403, detail=f"{parts[0]} is blocked by the terminal denylist.")

    # Resolve an actual executable; built-in navigation commands are handled
    # separately by the fixed PowerShell mappings below.
    builtins = {"pwd", "ls", "dir", "get-location", "get-childitem"}
    if executable not in builtins and not shutil.which(parts[0]) and not shutil.which(parts[0] + ".exe") and not shutil.which(parts[0] + ".cmd"):
        raise HTTPException(status_code=404, detail=f"Command executable '{parts[0]}' was not found on PATH.")
    return parts, None


def _ps_quote(value: str) -> str:
    """Quote one literal PowerShell argument without evaluating its contents."""
    return "'" + value.replace("'", "''") + "'"


def create_terminal_exec_router(require_token, workspace: Path) -> APIRouter:
    router = APIRouter(prefix="/v1/terminal", tags=["terminal"])

    @router.post("/execute", dependencies=[Depends(require_token)], status_code=202)
    def execute_terminal_command(body: TerminalExecRequest) -> dict[str, str]:
        parts, script = validate_command(body.command, workspace)
        if os.name != "nt":
            raise HTTPException(status_code=501, detail="Separate Windows terminals are only supported on Windows.")

        powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not powershell:
            raise HTTPException(status_code=500, detail="PowerShell could not be found.")

        if parts[0].lower() in {"pwd", "ls", "dir", "get-location", "get-childitem"}:
            fixed = {
                "pwd": "Get-Location",
                "ls": "Get-ChildItem",
                "dir": "Get-ChildItem",
                "get-location": "Get-Location",
                "get-childitem": "Get-ChildItem",
            }
            command = fixed[parts[0].lower()]
        else:
            executable = shutil.which(parts[0]) or shutil.which(parts[0] + ".exe") or shutil.which(parts[0] + ".cmd")
            if not executable:
                raise HTTPException(status_code=404, detail=f"{parts[0]} could not be found on PATH.")
            command = "& " + _ps_quote(executable) + " " + " ".join(_ps_quote(arg) for arg in parts[1:])

        try:
            subprocess.Popen(
                [powershell, "-NoLogo", "-NoExit", "-Command", command],
                cwd=str(workspace),
                creationflags=subprocess.CREATE_NEW_CONSOLE,
                close_fds=True,
            )
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not open a new terminal: {exc}") from exc
        return {"status": "started", "command": body.command.strip()}

    return router
