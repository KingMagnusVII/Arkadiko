"""Local FastAPI relay between the browser extension and the OpenClaw agent CLI."""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Imports
# ---------------------------------------------------------------------------

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import subprocess
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import Field

from profile_system import (
    ProfileTaskFields,
    create_profile_router,
    ensure_profile_schema,
)
from cross_convo import create_cross_convo_router, ensure_cross_convo_schema
from terminal_exec import create_terminal_exec_router
from process_utils import terminate_process_tree


# ---------------------------------------------------------------------------
# Configuration and shared application state
# ---------------------------------------------------------------------------
# Load API-local settings first, then repository-root settings as a fallback.
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent / ".env")

TOKEN = os.getenv("BRIDGE_API_TOKEN", "")
OPENCLAW_COMMAND = os.getenv("OPENCLAW_COMMAND", "openclaw")
OPENCLAW_ENTRYPOINT = os.getenv("OPENCLAW_ENTRYPOINT", "")
OPENCLAW_PROFILE = os.getenv("OPENCLAW_PROFILE", "magnus").strip()
OPENCLAW_AGENT_ID = os.getenv("OPENCLAW_AGENT_ID", "main")
WORKSPACE = Path(
    os.getenv("OPENCLAW_WORKSPACE", r"C:\Magnus\Code\DSA")
).expanduser().resolve()
TIMEOUT = max(10, int(os.getenv("OPENCLAW_TIMEOUT_SECONDS", "300")))
DB_PATH = Path(
    os.getenv("BRIDGE_DB_PATH", str(BASE_DIR / "bridge.sqlite3"))
).resolve()

# Recipient context files are stored at repository-root/context_injection,
# alongside api/, and are never loaded from a caller-supplied arbitrary path.
CONTEXT_DIR = BASE_DIR.parent / "context_injection"
MAX_CONTEXT_BYTES = 64 * 1024

# Keep references to background tasks until completion so they are not
# garbage-collected while OpenClaw is still executing.
BACKGROUND_TASKS: set[asyncio.Task[None]] = set()

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Background task lifecycle and request models
# ---------------------------------------------------------------------------
def start_background_task(coroutine: Any) -> asyncio.Task[None]:
    """Schedule a task and retain it until its completion callback runs."""
    task = asyncio.create_task(coroutine)
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    return task


class TaskRequest(ProfileTaskFields):
    """Task text plus optional browser-tab profile metadata."""

    task: str = Field(min_length=1, max_length=12000)


# ---------------------------------------------------------------------------
# SQLite connection and schema management
# ---------------------------------------------------------------------------
def utc_now() -> str:
    """Return a timezone-aware UTC timestamp for database records."""
    return datetime.now(timezone.utc).isoformat()


def connect_db() -> sqlite3.Connection:
    """Open a SQLite connection with a bounded lock wait."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # SQLite's timeout sets its busy timeout; this avoids indefinite lock waits.
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def db_connection() -> Iterator[sqlite3.Connection]:
    """Commit successful database work and roll back failed operations."""
    db = connect_db()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def ensure_task_schema(db: sqlite3.Connection) -> None:
    """Create the task ledger and apply profile-column migrations."""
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


def recover_interrupted_tasks(db: sqlite3.Connection) -> list[tuple[str, str]]:
    """Fail ambiguous in-flight runs and return tasks that never started.

    A queued task is safe to resume because no OpenClaw process was launched.
    A running task has an unknown external side-effect outcome after an API
    restart, so it is marked failed for inspection rather than replayed.
    """
    now = utc_now()
    db.execute(
        """UPDATE tasks
           SET status='failed', completed_at=?,
               error='Bridge API restarted while this task was running; its execution outcome is unknown. Verify before resubmitting.'
           WHERE status='running'""",
        (now,),
    )
    rows = db.execute(
        """SELECT task_id, task FROM tasks
           WHERE status='queued' ORDER BY created_at ASC"""
    ).fetchall()
    return [(row["task_id"], row["task"]) for row in rows]


async def stop_background_tasks() -> None:
    """Cancel and await API-owned OpenClaw runs during application shutdown."""
    pending = tuple(BACKGROUND_TASKS)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Initialize persistent schemas once when the API process starts."""
    # FastAPI's lifespan context replaces the deprecated on_event startup hook.
    with db_connection() as db:
        ensure_task_schema(db)
        ensure_cross_convo_schema(db)
        queued_tasks = recover_interrupted_tasks(db)

    # Only tasks that were still queued are safe to resume automatically.
    # Running tasks were marked failed above because replay could duplicate
    # work that OpenClaw completed before the API process stopped.
    for task_id, task_text in queued_tasks:
        start_background_task(run_openclaw(task_id, task_text))
    try:
        yield
    finally:
        # Do not leave CLI processes running after the API has stopped serving.
        await stop_background_tasks()


app = FastAPI(
    title="OpenClaw ChatGPT Bridge API",
    version="0.4.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Task persistence helpers
# ---------------------------------------------------------------------------
def insert_task_record(
    task_id: str,
    task: str,
    profile_id: str,
    profile_name: str,
    tab_id: int,
) -> None:
    """Persist a task without blocking the event loop with SQLite work."""
    with db_connection() as db:
        ensure_task_schema(db)
        db.execute(
            """INSERT INTO tasks(
                task_id, task, status, created_at, profile_id, profile_name, tab_id
            ) VALUES (?, ?, 'queued', ?, ?, ?, ?)""",
            (task_id, task, utc_now(), profile_id, profile_name, tab_id),
        )


def update_task_record(
    task_id: str,
    sql: str,
    parameters: tuple[Any, ...],
) -> None:
    """Run one task-ledger update in a worker thread."""
    with db_connection() as db:
        db.execute(sql, (*parameters, task_id))


async def mark_task_failed(task_id: str, message: str) -> None:
    """Persist a task failure without masking it with a secondary DB error."""
    try:
        await asyncio.to_thread(
            update_task_record,
            task_id,
            "UPDATE tasks SET status='failed', completed_at=?, error=? WHERE task_id=?",
            (utc_now(), message),
        )
    except Exception:
        logger.exception(
            "Could not persist failure state for OpenClaw task %s", task_id
        )


# ---------------------------------------------------------------------------
# Authentication and stored-result serialization
# ---------------------------------------------------------------------------
def require_token(authorization: str | None = Header(default=None)) -> None:
    """Require a configured bearer token for protected API endpoints."""
    if not TOKEN or TOKEN.startswith("replace-with-"):
        raise HTTPException(
            status_code=503, detail="Bridge token is not configured."
        )

    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(supplied, TOKEN):
        raise HTTPException(status_code=401, detail="Invalid bridge token.")


def task_record(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a SQLite row into a JSON-serializable dictionary."""
    return dict(row)


# ---------------------------------------------------------------------------
# OpenClaw output parsing and process execution
# ---------------------------------------------------------------------------
def extract_agent_output(raw_stdout: str) -> tuple[str, str | None]:
    """Extract the final text and any reported error from OpenClaw JSON output."""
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
    """Execute one OpenClaw task and persist its terminal result."""
    process: asyncio.subprocess.Process | None = None
    try:
        await asyncio.to_thread(
            update_task_record,
            task_id,
            "UPDATE tasks SET status='running', started_at=? WHERE task_id=?",
            (utc_now(),),
        )

        # Pass task text as a separate process argument rather than through a
        # shell command, avoiding shell parsing and injection issues.
        command = [OPENCLAW_COMMAND]
        if OPENCLAW_ENTRYPOINT:
            command.append(OPENCLAW_ENTRYPOINT)
        command.extend(
            [
                *(["--profile", OPENCLAW_PROFILE] if OPENCLAW_PROFILE else []),
                "agent",
                "--agent",
                OPENCLAW_AGENT_ID,
                "--message",
                task,
                "--timeout",
                str(TIMEOUT),
                "--json",
            ]
        )

        process_options: dict[str, Any] = {}
        if os.name == "nt":
            process_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            process_options["start_new_session"] = True
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(WORKSPACE),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **process_options,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=TIMEOUT + 15
        )

        raw_stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        stdout, agent_error = extract_agent_output(raw_stdout)
        success = process.returncode == 0 and agent_error is None

        await asyncio.to_thread(
            update_task_record,
            task_id,
            """UPDATE tasks
               SET status=?, completed_at=?, stdout=?, stderr=?, exit_code=?, error=?
               WHERE task_id=?""",
            (
                "completed" if success else "failed",
                utc_now(),
                stdout,
                stderr,
                process.returncode,
                agent_error,
            ),
        )
    except asyncio.CancelledError:
        if process is not None:
            # API shutdown can cancel communicate() while descendants still
            # hold its pipes. Terminate the process group before returning.
            await asyncio.to_thread(terminate_process_tree, process.pid)
            try:
                await asyncio.wait_for(process.communicate(), timeout=5)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.communicate(), timeout=5)
                except asyncio.TimeoutError:
                    logger.error("Timed out waiting for OpenClaw process %s to exit during API shutdown", process.pid)
        await mark_task_failed(
            task_id,
            "Bridge API shut down while this task was running; its execution outcome is unknown. Verify before resubmitting.",
        )
        raise
    except asyncio.TimeoutError:
        if process is not None:
            # The CLI parent may already have exited while a descendant still
            # holds an output pipe open, so terminate the process group even
            # when process.returncode is no longer None.
            await asyncio.to_thread(terminate_process_tree, process.pid)
            try:
                await asyncio.wait_for(process.communicate(), timeout=5)
            except asyncio.TimeoutError:
                # Fall back to the direct child if tree termination itself failed.
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.communicate(), timeout=5)
                except asyncio.TimeoutError:
                    logger.error("Timed out waiting for OpenClaw process %s to exit after tree termination", process.pid)

        await mark_task_failed(
            task_id, f"OpenClaw did not finish within {TIMEOUT} seconds."
        )
    except Exception as exc:
        logger.exception("OpenClaw task %s failed", task_id)
        await mark_task_failed(task_id, f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# HTTP endpoints: health and recipient context
# ---------------------------------------------------------------------------
@app.get("/health")
async def health() -> dict[str, str]:
    """Expose a lightweight liveness check for the local bridge."""
    return {"status": "ok", "service": "openclaw-chatgpt-bridge-api"}


@app.get("/v1/context/{profile_name}", dependencies=[Depends(require_token)])
def get_profile_context(profile_name: str) -> dict[str, Any]:
    """Read only the requested recipient's optional root context file."""
    name = profile_name.strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or chr(92) in name
        or chr(0) in name
        or len(name) > 80
    ):
        raise HTTPException(status_code=400, detail="Invalid profile name.")

    context_root = CONTEXT_DIR.resolve()
    context_path = (context_root / f"{name}.txt").resolve()

    # Resolve the path before reading it to prevent traversal or symlink escape.
    if context_path.parent != context_root:
        raise HTTPException(status_code=400, detail="Invalid context file path.")

    # A missing or blank file is reported explicitly to the extension.
    if not context_path.is_file():
        return {
            "profile_name": name,
            "context": "",
            "found": False,
            "context_length": 0,
        }

    try:
        if context_path.stat().st_size > MAX_CONTEXT_BYTES:
            raise HTTPException(
                status_code=413, detail="Context file exceeds 64 KiB."
            )
        # This is the actual file read: context_injection/<profile_name>.txt.
        context = context_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=422, detail="Context file must be UTF-8 text."
        ) from exc

    normalized_context = context if context.strip() else ""
    return {
        "profile_name": name,
        "context": normalized_context,
        "found": True,
        "context_length": len(normalized_context),
    }


# ---------------------------------------------------------------------------
# HTTP endpoints: task submission and feature routers
# ---------------------------------------------------------------------------
@app.post("/v1/tasks", dependencies=[Depends(require_token)], status_code=202)
async def submit_task(body: TaskRequest) -> dict[str, str]:
    """Queue a task and start its OpenClaw process in the background."""
    task = body.task.strip()
    if not task:
        raise HTTPException(status_code=422, detail="Task cannot be blank.")

    task_id = str(uuid.uuid4())
    profile_id, profile_name, tab_id = body.profile_metadata()

    # SQLite is synchronous, so run persistence in a worker thread.
    await asyncio.to_thread(
        insert_task_record, task_id, task, profile_id, profile_name, tab_id
    )
    start_background_task(run_openclaw(task_id, task))
    return {"task_id": task_id, "status": "queued", "profile_id": profile_id}


# Feature routers share the same DB connection factory and authentication check.
app.include_router(create_profile_router(db_connection, task_record, require_token))
app.include_router(create_cross_convo_router(db_connection, require_token))
app.include_router(create_terminal_exec_router(require_token, WORKSPACE))


# ---------------------------------------------------------------------------
# HTTP endpoints: task inspection and cleanup
# ---------------------------------------------------------------------------
@app.get("/v1/tasks/{task_id}", dependencies=[Depends(require_token)])
def get_task(task_id: str) -> dict[str, Any]:
    """Return the current persisted state and output for one task."""
    with db_connection() as db:
        row = db.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()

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
