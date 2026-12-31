"""Run tagged commands in a separate local Windows terminal.

This feature is independent of OpenClaw task execution. Python scripts must be
inside the configured workspace. A denylist is a guardrail, not a sandbox.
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
    """A single command requested through the terminal marker."""

    command: str = Field(min_length=1, max_length=1000)


# Commands that can directly damage the system, destroy data, change security
# settings, or launch another command interpreter are never accepted.
DENIED_EXECUTABLES = {
    "powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe",
    "bash", "sh", "zsh", "wsl", "wsl.exe", "format", "format.com",
    "diskpart", "diskpart.exe", "shutdown", "shutdown.exe", "reboot",
    "reg", "reg.exe", "regedit", "regedit.exe", "bcdedit", "bcdedit.exe",
    "takeown", "icacls", "cipher", "diskshadow", "wbadmin", "vssadmin",
    "schtasks", "sc", "sc.exe", "net", "net.exe", "netsh", "netsh.exe",
    "runas", "runas.exe", "rundll32", "rundll32.exe", "regsvr32",
    "regsvr32.exe", "mshta", "mshta.exe", "wscript", "wscript.exe",
    "cscript", "cscript.exe", "del", "erase", "rmdir", "rd", "remove-item",
    "rm", "mv", "move", "copy", "robocopy", "xcopy", "taskkill",
    "taskkill.exe", "kill", "pkill",
}
DENIED_GIT_SUBCOMMANDS = {
    "push", "reset", "clean", "checkout", "restore", "rebase", "merge",
    "branch", "tag", "config", "remote", "gc", "prune", "filter-branch",
}
DENIED_CODE_FLAGS = {
    "python": {"-c", "-m", "-i"},
    "python.exe": {"-c", "-m", "-i"},
    "python3": {"-c", "-m", "-i"},
    "py": {"-c", "-m", "-i"},
    "node": {"-e", "--eval", "-p", "--print"},
    "node.exe": {"-e", "--eval", "-p", "--print"},
}


def validate_command(command: str, workspace: Path) -> tuple[list[str], Path | None]:
    """Parse a command, rejecting blocked operations and unsafe shell syntax."""
    value = command.strip()
    if not value or any(ord(char) < 32 for char in value):
        raise HTTPException(status_code=422, detail="Command is blank or contains control characters.")

    # Do not allow command composition or PowerShell expression syntax.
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
    if executable in {"python", "python.exe", "python3", "py"} and parts[1:] != ["--version"]:
        raise HTTPException(status_code=403, detail="Python may run only one workspace script or a version check.")
    if executable in DENIED_EXECUTABLES:
        raise HTTPException(status_code=403, detail=f"{executable} is blocked by the terminal denylist.")
    if executable in DENIED_CODE_FLAGS and any(
        arg.lower() in DENIED_CODE_FLAGS[executable] for arg in parts[1:]
    ):
        raise HTTPException(status_code=403, detail="Inline interpreter code execution is blocked.")
    if executable == "git" and len(parts) > 1 and parts[1].lower() in DENIED_GIT_SUBCOMMANDS:
        raise HTTPException(status_code=403, detail=f"git {parts[1]} is blocked by the terminal denylist.")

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

        if script is not None:
            command = "& " + _ps_quote(os.path.abspath(sys.executable)) + " " + _ps_quote(str(script))
        elif parts[0].lower() in {"pwd", "ls", "dir", "get-location", "get-childitem"}:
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
