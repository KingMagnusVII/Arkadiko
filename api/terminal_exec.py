"""Run tagged commands in a separate local Windows terminal."""
from __future__ import annotations
import json, logging, os, re, shlex, shutil, sqlite3, subprocess, tempfile, threading, time
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from process_utils import terminate_process_tree

class TerminalExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=1000)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    tab_id: int = Field(ge=0)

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
# Shell separators inside quoted arguments (for example the semicolon in
# set "PYTHONPATH=one;two") are data, not command boundaries.
def _split_command_segments(command: str) -> list[str]:
    segments: list[str] = []
    start = 0
    index = 0
    in_quotes = False
    while index < len(command):
        char = command[index]
        if char == "^" and index + 1 < len(command):
            # CMD's caret escapes the following character outside quotes.
            index += 2
            continue
        if char == '"':
            in_quotes = not in_quotes
            index += 1
            continue
        if not in_quotes and char in "&|;<>":
            segments.append(command[start:index])
            if char in "&|" and index + 1 < len(command) and command[index + 1] == char:
                index += 2
            else:
                index += 1
            start = index
            continue
        index += 1
    segments.append(command[start:])
    return segments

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
    for segment in _split_command_segments(value):
        name = _command_name(segment)
        if name in DENIED_COMMANDS:
            raise HTTPException(status_code=403, detail=f"{name} is blocked by the terminal denylist.")
    return value, None

logger = logging.getLogger(__name__)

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
    """Build a BOM-free batch file that captures output and exits automatically."""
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
        "exit /b %OPENCLAW_EXIT%",
        "",
    ])

def _cleanup_terminal_directory(process: subprocess.Popen, directory: Path) -> None:
    """Remove capture files after the visible console exits."""
    try:
        process.wait()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def ensure_terminal_ledger(db: sqlite3.Connection) -> None:
    """Create and migrate the execution ledger while the caller holds a write lock."""
    db.execute("""CREATE TABLE IF NOT EXISTS terminal_executions (
        request_id TEXT PRIMARY KEY,
        command TEXT NOT NULL,
        status TEXT NOT NULL,
        result_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        tab_id INTEGER
    )""")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(terminal_executions)")}
    if "tab_id" not in columns:
        db.execute("ALTER TABLE terminal_executions ADD COLUMN tab_id INTEGER")


def store_terminal_result(
    database_path: Path, request_id: str, result: dict[str, object]
) -> bool:
    """Persist a result only while its execution has not been cleared."""
    now = datetime.now().astimezone().isoformat()
    with sqlite3.connect(database_path, timeout=30) as db:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute(
            "UPDATE terminal_executions SET status=?, result_json=?, updated_at=? "
            "WHERE request_id=? AND status='running'",
            (str(result.get("status", "failed")), json.dumps(result), now, request_id),
        )
        return cursor.rowcount == 1


def clear_terminal_output(database_path: Path, tab_id: int) -> int:
    """Clear saved and in-flight output while retaining durable replay guards."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone().isoformat()
    with sqlite3.connect(database_path, timeout=30) as db:
        db.row_factory = sqlite3.Row
        # Lock before schema work so startup and cleanup migrations cannot race.
        db.execute("BEGIN IMMEDIATE")
        ensure_terminal_ledger(db)
        cursor = db.execute(
            "UPDATE terminal_executions SET status='cleared', result_json=NULL, updated_at=? "
            "WHERE tab_id=? AND status!='cleared'",
            (now, tab_id),
        )
        return cursor.rowcount


def create_terminal_exec_router(require_token, workspace: Path) -> APIRouter:
    # Share the bridge's durable SQLite database so idempotency survives worker
    # restarts and browser reloads.
    database_path = Path(os.getenv(
        "BRIDGE_DB_PATH", str(Path(__file__).resolve().parent / "bridge.sqlite3")
    )).resolve()

    def claim_execution(request_id: str, command: str, tab_id: int) -> dict[str, object] | None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(database_path, timeout=30) as db:
            db.row_factory = sqlite3.Row
            # Claim the write lock before schema creation/migration and lookup.
            db.execute("BEGIN IMMEDIATE")
            ensure_terminal_ledger(db)
            row = db.execute(
                "SELECT command, status, result_json, tab_id FROM terminal_executions WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is not None:
                if row["command"] != command:
                    raise HTTPException(status_code=409, detail="Execution ID was already used for a different command.")
                if row["tab_id"] is not None and row["tab_id"] != tab_id:
                    raise HTTPException(status_code=409, detail="Execution ID belongs to a different Bridge tab.")
                if row["result_json"] and row["status"] != "cleared":
                    return json.loads(row["result_json"])
                raise HTTPException(status_code=409, detail="This execution ID is already running, cleared, or has an unknown outcome; it will not be launched again.")
            now = datetime.now().astimezone().isoformat()
            db.execute(
                "INSERT INTO terminal_executions(request_id, command, status, created_at, updated_at, tab_id) VALUES (?, ?, 'running', ?, ?, ?)",
                (request_id, command, now, now, tab_id),
            )
            return None

    def store_execution(request_id: str, result: dict[str, object]) -> bool:
        return store_terminal_result(database_path, request_id, result)
    router = APIRouter(prefix="/v1/terminal", tags=["terminal"])

    @router.post("/execute", dependencies=[Depends(require_token)])
    def execute_terminal_command(body: TerminalExecRequest) -> dict[str, object]:
        command, _ = validate_command(body.command, workspace)
        if os.name != "nt":
            raise HTTPException(status_code=501, detail="Separate Windows terminals are only supported on Windows.")
        cmd = shutil.which("cmd.exe") or shutil.which("cmd")
        if not cmd:
            raise HTTPException(status_code=500, detail="Windows Command Prompt could not be found.")

        # Claim atomically before creating a process. Replays receive the saved
        # result; concurrent or crash-interrupted requests are never relaunched.
        cached = claim_execution(body.request_id, command, body.tab_id)
        if cached is not None:
            return cached

        temp_path: Path | None = None
        process: subprocess.Popen | None = None
        try:
            history_path = Path(__file__).resolve().parent.parent / "history.txt"
            with history_path.open("a", encoding="utf-8", newline="\n") as history:
                timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                history.write(f"{timestamp} | {command}\n")

            # Capture output before the batch file exits and closes its console.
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
                    result = {
                        "status": "timeout", "command": command,
                        "stdout": output, "stderr": error_output,
                        "exit_code": None,
                        "error": "Command exceeded the 300-second limit; its process tree was terminated where possible. Partial output is included where available.",
                    }
                    store_execution(body.request_id, result)
                    return result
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
            result = {
                "status": "failed", "command": command, "stdout": "",
                "stderr": "", "exit_code": None,
                "error": f"Could not open a new terminal: {exc}",
            }
            store_execution(body.request_id, result)
            return result

        result = {
            "status": completed_status,
            "command": command,
            "stdout": output,
            "stderr": error_output,
            "exit_code": exit_code,
        }
        store_execution(body.request_id, result)
        return result

    @router.delete("/queue", dependencies=[Depends(require_token)])
    def clear_terminal_queue(tab_id: int = Query(ge=0)) -> dict[str, int]:
        """Discard saved terminal output for a tab without removing replay guards."""
        try:
            cleared_count = clear_terminal_output(database_path, tab_id)
            return {"tab_id": tab_id, "cleared_count": cleared_count}
        except (sqlite3.Error, OSError) as exc:
            logger.exception("Could not clear terminal output for tab %s", tab_id)
            raise HTTPException(
                status_code=503,
                detail="Terminal output cleanup is temporarily unavailable; retry Bridge close.",
            ) from exc

    return router
