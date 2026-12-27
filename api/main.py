"""Local FastAPI relay between the browser extension and the OpenClaw agent CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import Field

from profile_system import (
    ProfileTaskFields,
    create_profile_router,
    ensure_profile_schema,
)
from cross_convo import create_cross_convo_router, ensure_cross_convo_schema

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent / ".env")

TOKEN = os.getenv("BRIDGE_API_TOKEN", "")
OPENCLAW_COMMAND = os.getenv("OPENCLAW_COMMAND", "openclaw")
OPENCLAW_ENTRYPOINT = os.getenv("OPENCLAW_ENTRYPOINT", "")
OPENCLAW_PROFILE = os.getenv("OPENCLAW_PROFILE", "magnus").strip()
OPENCLAW_AGENT_ID = os.getenv("OPENCLAW_AGENT_ID", "main")
WORKSPACE = Path(os.getenv("OPENCLAW_WORKSPACE", r"C:\Magnus\Code\DSA")).expanduser().resolve()
TIMEOUT = max(10, int(os.getenv("OPENCLAW_TIMEOUT_SECONDS", "300")))
DB_PATH = Path(os.getenv("BRIDGE_DB_PATH", str(BASE_DIR / "bridge.sqlite3"))).resolve()

# Context files live beside api/ at the repository root, not inside the
# browser extension package. The authenticated endpoint exposes only the
# requested profile's plain-text file from this fixed directory.
CONTEXT_DIR = BASE_DIR.parent / "context_injection"
MAX_CONTEXT_BYTES = 64 * 1024

# Keep strong references to in-flight executions until they finish. The event
# loop only keeps weak references to tasks created with asyncio.create_task().
BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


def start_background_task(coroutine: Any) -> asyncio.Task[None]:
    task = asyncio.create_task(coroutine)
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    return task


app = FastAPI(title="OpenClaw ChatGPT Bridge API", version="0.4.0")
logger = logging.getLogger(__name__)


class TaskRequest(ProfileTaskFields):
    """Task text plus optional browser-tab profile metadata."""

    task: str = Field(min_length=1, max_length=12000)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Bound lock waits: request handlers must not stall the API event loop
    # for tens of seconds when another tab temporarily owns SQLite's writer lock.
    # sqlite3's timeout parameter configures SQLite's busy timeout.
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def db_connection() -> Iterator[sqlite3.Connection]:
    db = connect_db()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def insert_task_record(task_id: str, task: str, profile_id: str, profile_name: str, tab_id: int) -> None:
    """Persist a task without performing SQLite work on the event loop."""
    with db_connection() as db:
        ensure_task_schema(db)
        db.execute(
            """INSERT INTO tasks(
                task_id, task, status, created_at, profile_id, profile_name, tab_id
            ) VALUES (?, ?, 'queued', ?, ?, ?, ?)""",
            (task_id, task, utc_now(), profile_id, profile_name, tab_id),
        )


def update_task_record(task_id: str, sql: str, parameters: tuple[Any, ...]) -> None:
    """Run one task-ledger update in a worker thread."""
    with db_connection() as db:
        db.execute(sql, (*parameters, task_id))


async def mark_task_failed(task_id: str, message: str) -> None:
    """Persist a task failure without allowing a secondary DB error to escape."""
    try:
        await asyncio.to_thread(
            update_task_record, task_id,
            "UPDATE tasks SET status='failed', completed_at=?, error=? WHERE task_id=?",
            (utc_now(), message),
        )
    except Exception:
        logger.exception("Could not persist failure state for OpenClaw task %s", task_id)


def ensure_task_schema(db: sqlite3.Connection) -> None:
    """Create the task ledger and delegate profile-column migration."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS tasks (
            task_id TEXT PRIMARY KEY,
            task TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            stdout TEXT,
            stderr TEXT,
            exit_code INTEGER,
            error TEXT
        )"""
    )
    ensure_profile_schema(db)


def require_token(authorization: str | None = Header(default=None)) -> None:
    if not TOKEN or TOKEN.startswith("replace-with-"):
        raise HTTPException(status_code=503, detail="Bridge token is not configured.")
    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(supplied, TOKEN):
        raise HTTPException(status_code=401, detail="Invalid bridge token.")


def task_record(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def extract_agent_output(raw_stdout: str) -> tuple[str, str | None]:
    try:
        payload = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return raw_stdout, None
    if not isinstance(payload, dict):
        return raw_stdout, None

    final_text = payload.get("final")
    if not isinstance(final_text, str):
        parts = payload.get("payloads")
        if isinstance(parts, list):
            texts = [
                item.get("text")
                for item in parts
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            final_text = "\n".join(texts) if texts else raw_stdout
        else:
            final_text = raw_stdout

    error = payload.get("error")
    error_text = None
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            error_text = message
    elif isinstance(error, str) and error:
        error_text = error
    if payload.get("ok") is False and not error_text:
        error_text = "OpenClaw reported an unsuccessful agent run."
    return final_text, error_text


async def run_openclaw(task_id: str, task: str) -> None:
    """Execute one task and persist its result."""
    process: asyncio.subprocess.Process | None = None
    try:
        await asyncio.to_thread(
            update_task_record, task_id,
            "UPDATE tasks SET status='running', started_at=? WHERE task_id=?",
            (utc_now(),),
        )
        # Pass task text as an argument, never through a shell command string.
        command = [OPENCLAW_COMMAND]
        if OPENCLAW_ENTRYPOINT:
            command.append(OPENCLAW_ENTRYPOINT)
        command.extend([
            *(["--profile", OPENCLAW_PROFILE] if OPENCLAW_PROFILE else []),
            "agent", "--agent", OPENCLAW_AGENT_ID, "--message", task,
            "--timeout", str(TIMEOUT), "--json",
        ])
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(WORKSPACE),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=TIMEOUT + 15
        )
        raw_stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        stdout, agent_error = extract_agent_output(raw_stdout)
        success = process.returncode == 0 and agent_error is None
        await asyncio.to_thread(
            update_task_record, task_id,
            """UPDATE tasks
               SET status=?, completed_at=?, stdout=?, stderr=?, exit_code=?, error=?
               WHERE task_id=?""",
            (
                "completed" if success else "failed", utc_now(), stdout,
                stderr, process.returncode, agent_error,
            ),
        )
    except asyncio.TimeoutError:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
        await mark_task_failed(
            task_id, f"OpenClaw did not finish within {TIMEOUT} seconds."
        )
    except Exception as exc:
        logger.exception("OpenClaw task %s failed", task_id)
        await mark_task_failed(task_id, f"{type(exc).__name__}: {exc}")


@app.on_event("startup")
async def startup() -> None:
    with db_connection() as db:
        ensure_task_schema(db)
        ensure_cross_convo_schema(db)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "openclaw-chatgpt-bridge-api"}


@app.get("/v1/context/{profile_name}", dependencies=[Depends(require_token)])
def get_profile_context(profile_name: str) -> dict[str, str]:
    """Return one recipient's optional context file from the repository root."""
    name = profile_name.strip()
    if (
        not name or name in {".", ".."} or "/" in name or chr(92) in name
        or chr(0) in name or len(name) > 80
    ):
        raise HTTPException(status_code=400, detail="Invalid profile name.")

    context_root = CONTEXT_DIR.resolve()
    context_path = (context_root / f"{name}.txt").resolve()
    # Resolve before reading so a crafted name or symlink cannot escape the
    # dedicated context folder. Missing files simply mean no extra context.
    if context_path.parent != context_root:
        raise HTTPException(status_code=400, detail="Invalid context file path.")
    if not context_path.is_file():
        return {"profile_name": name, "context": "", "found": False, "context_length": 0}
    try:
        size = context_path.stat().st_size
        if size > MAX_CONTEXT_BYTES:
            raise HTTPException(status_code=413, detail="Context file exceeds 64 KiB.")
        context = context_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="Context file must be UTF-8 text.") from exc
    normalized_context = context if context.strip() else ""
    return {
        "profile_name": name,
        "context": normalized_context,
        "found": True,
        "context_length": len(normalized_context),
    }


@app.post("/v1/tasks", dependencies=[Depends(require_token)], status_code=202)
async def submit_task(body: TaskRequest) -> dict[str, str]:
    """Persist a task and start its OpenClaw process in the background."""
    task = body.task.strip()
    if not task:
        raise HTTPException(status_code=422, detail="Task cannot be blank.")

    task_id = str(uuid.uuid4())
    profile_id, profile_name, tab_id = body.profile_metadata()
    await asyncio.to_thread(
        insert_task_record, task_id, task, profile_id, profile_name, tab_id
    )
    start_background_task(run_openclaw(task_id, task))
    return {"task_id": task_id, "status": "queued", "profile_id": profile_id}


app.include_router(create_profile_router(db_connection, task_record, require_token))
app.include_router(create_cross_convo_router(db_connection, require_token))


@app.get("/v1/tasks/{task_id}", dependencies=[Depends(require_token)])
def get_task(task_id: str) -> dict[str, Any]:
    """Return the persisted state and output for one task."""
    with db_connection() as db:
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found.")
    return task_record(row)


@app.delete("/v1/tasks/{task_id}", dependencies=[Depends(require_token)])
def delete_task(task_id: str) -> dict[str, str]:
    """Delete a task only after execution reaches a terminal state."""
    with db_connection() as db:
        row = db.execute(
            "SELECT status FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Task not found.")
        if row["status"] not in ("completed", "failed"):
            raise HTTPException(
                status_code=409,
                detail="A task can only be deleted after it has finished.",
            )
        db.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
    return {"status": "deleted", "task_id": task_id}
