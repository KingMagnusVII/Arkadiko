"""Explicitly approved commands in a separate local Windows terminal.

This feature is independent of OpenClaw task execution. Python scripts must be
inside the configured workspace and are launched without passing through a shell.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field


class TerminalExecRequest(BaseModel):
    """A single command explicitly approved by the browser user."""

    command: str = Field(min_length=1, max_length=1000)


def validate_command(command: str, workspace: Path) -> tuple[list[str], Path | None]:
    """Validate a command and return parsed arguments plus an optional script path."""
    value = command.strip()
    if not value or any(ord(char) < 32 for char in value):
        raise HTTPException(status_code=422, detail="Command is blank or contains control characters.")

    # Never accept shell syntax. Every accepted argument is quoted before it is
    # placed into the fixed PowerShell command used to keep the window open.
    if re.search(r"[;&|<>\x60$(){}]", value):
        raise HTTPException(status_code=403, detail="Shell operators and expressions are not allowed.")

    script_match = re.fullmatch(r"(?:python|py)\s+(.+?\.py)", value, flags=re.IGNORECASE)
    if script_match:
        raw_path = script_match.group(1).strip()
        if len(raw_path) >= 2 and raw_path[0] == raw_path[-1] and raw_path[0] in {"'", '"'}:
            raw_path = raw_path[1:-1]
        if not raw_path or any(char in raw_path for char in ("'", '"')):
            raise HTTPException(status_code=403, detail="Provide one Python script path without extra arguments.")

        root = workspace.expanduser().resolve()
        script = Path(raw_path).expanduser()
        if not script.is_absolute():
            script = root / script
        script = script.resolve()
        if not script.is_relative_to(root):
            raise HTTPException(status_code=403, detail="Python scripts must be inside the configured workspace.")
        if script.suffix.lower() != ".py" or not script.is_file():
            raise HTTPException(status_code=404, detail="The Python script was not found inside the configured workspace.")
        return ["python-script"], script

    try:
        parts = shlex.split(value, posix=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Command quoting is invalid.") from exc
    if not parts:
        raise HTTPException(status_code=422, detail="Command is blank.")

    executable = parts[0].lower()
    allowed = {"pwd", "ls", "dir", "get-location", "get-childitem", "python", "py", "node", "npm", "git"}
    if executable not in allowed:
        raise HTTPException(status_code=403, detail="This command is not in the terminal allowlist.")

    if executable in {"python", "py", "node", "npm"} and parts[1:] != ["--version"]:
        raise HTTPException(status_code=403, detail="Only version checks are allowed for this executable.")
    if executable == "git" and (len(parts) < 2 or parts[1].lower() not in {"status", "log", "diff", "show"}):
        raise HTTPException(status_code=403, detail="Only read-only git status, log, diff and show commands are allowed.")
    if executable in {"pwd", "ls", "dir", "get-location", "get-childitem"} and len(parts) != 1:
        raise HTTPException(status_code=403, detail="This read-only command does not accept arguments.")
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

        if script is not None:
            python = os.path.abspath(sys.executable)
            command = "& " + _ps_quote(python) + " " + _ps_quote(str(script))
        elif parts[0].lower() in {"pwd", "ls", "dir", "get-location", "get-childitem"}:
            fixed = {
                "pwd": "Get-Location",
                "ls": "Get-ChildItem",
                "dir": "Get-ChildItem",
                "get-location": "Get-Location",
                "get-childitem": "Get-ChildItem",
            }
            command = fixed[parts[0].lower()]
        elif parts[0].lower() in {"python", "py"}:
            command = "& " + _ps_quote(sys.executable) + " --version"
        elif parts[0].lower() in {"node", "npm", "git"}:
            executable = shutil.which(parts[0]) or shutil.which(parts[0] + ".cmd")
            if not executable:
                raise HTTPException(status_code=500, detail=f"{parts[0]} could not be found on PATH.")
            command = "& " + _ps_quote(executable) + " " + " ".join(_ps_quote(arg) for arg in parts[1:])
        else:
            raise HTTPException(status_code=403, detail="This command is not supported.")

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
