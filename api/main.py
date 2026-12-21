""""Local FastAPI relay between the browser extension and the OpenClaw agent CLI.

The module owns task validation, bearer-token authentication, SQLite persistence,
task forwarding, subprocess execution, timeout handling, and result retrieval.
It deliberately does not alter OpenClaw pairing or execution-approval settings.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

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

app = FastAPI(title="OpenClaw ChatGPT Bridge API", version="0.3.0")


class TaskRequest(BaseModel):
    """Task text plus the browser-tab profile that owns the task and its output."""

    task: str = Field(min_length=1, max_length=12000)
    profile_id: str = Field(default="default", min_length=1, max_length=64)
    profile_name: str = Field(default="Default", min_length=1, max_length=80)
    tab_id: int | None = Field(default=None, ge=0)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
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


def ensure_task_schema(db: sqlite3.Connection) -> None:
    """Create the task ledger and add profile columns to existing installations."""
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
            error TEXT,
            profile_id TEXT NOT NULL DEFAULT 'default',
            profile_name TEXT NOT NULL DEFAULT 'Default',
            tab_id INTEGER
        )"""
    )
    columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
    migrations = {
        "profile_id": "ALTER TABLE tasks ADD COLUMN profile_id TEXT NOT NULL DEFAULT 'default'",
        "profile_name": "ALTER TABLE tasks ADD COLUMN profile_name TEXT NOT NULL DEFAULT 'Default'",
        "tab_id": "ALTER TABLE tasks ADD COLUMN tab_id INTEGER",
    }
    for column, statement in migrations.items():
        if column not in columns:
            db.execute(statement)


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
    """Execute one task; its ChatGPT tab profile remains attached in the ledger."""
    process: asyncio.subprocess.Process | None = None
    with db_connection() as db:
        db.execute(
            "UPDATE tasks SET status='running', started_at=? WHERE task_id=?",
            (utc_now(), task_id),
        )

    try:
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
        with db_connection() as db:
            db.execute(
                """UPDATE tasks
                   SET status=?, completed_at=?, stdout=?, stderr=?, exit_code=?, error=?
                   WHERE task_id=?""",
                (
                    "completed" if success else "failed", utc_now(), stdout,
                    stderr, process.returncode, agent_error, task_id,
                ),
            )
    except asyncio.TimeoutError:
        if process is not None and process.returncode is None:
            process.kill()
            await process.communicate()
        with db_connection() as db:
            db.execute(
                "UPDATE tasks SET status='failed', completed_at=?, error=? WHERE task_id=?",
                (utc_now(), f"OpenClaw did not finish within {TIMEOUT} seconds.", task_id),
            )
    except Exception as exc:
        with db_connection() as db:
            db.execute(
                "UPDATE tasks SET status='failed', completed_at=?, error=? WHERE task_id=?",
                (utc_now(), f"{type(exc).__name__}: {exc}", task_id),
            )


@app.on_event("startup")
async def startup() -> None:
    """Create or migrate the SQLite ledger before accepting requests."""
    with db_connection() as db:
        ensure_task_schema(db)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "openclaw-chatgpt-bridge-api"}


@app.post("/v1/tasks", dependencies=[Depends(require_token)], status_code=202)
async def submit_task(body: TaskRequest) -> dict[str, str]:
    task = body.task.strip()
    if not task:
        raise HTTPException(status_code=422, detail="Task cannot be blank.")

    task_id = str(uuid.uuid4())
    with db_connection() as db:
        ensure_task_schema(db)
        db.execute(
            """INSERT INTO tasks(
                task_id, task, status, created_at, profile_id, profile_name, tab_id
            ) VALUES (?, ?, 'queued', ?, ?, ?, ?)""",
            (
                task_id, task, utc_now(), body.profile_id,
                body.profile_name.strip(), body.tab_id,
            ),
        )
    asyncio.create_task(run_openclaw(task_id, task))
    return {"task_id": task_id, "status": "queued", "profile_id": body.profile_id}


@app.get("/v1/tasks", dependencies=[Depends(require_token)])
async def list_tasks(
    profile_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """List recent tasks, optionally restricted to one browser-tab profile."""
    with db_connection() as db:
        if profile_id:
            rows = db.execute(
                "SELECT * FROM tasks WHERE profile_id=? ORDER BY created_at DESC LIMIT ?",
                (profile_id, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
    return [task_record(row) for row in rows]


@app.get("/v1/profiles/{profile_id}/tasks", dependencies=[Depends(require_token)])
async def list_profile_tasks(
    profile_id: str,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """Return only tasks and outputs belonging to the requested tab profile."""
    with db_connection() as db:
        rows = db.execute(
            "SELECT * FROM tasks WHERE profile_id=? ORDER BY created_at DESC LIMIT ?",
            (profile_id, limit),
        ).fetchall()
    return [task_record(row) for row in rows]


@app.get("/v1/tasks/{task_id}", dependencies=[Depends(require_token)])
async def get_task(task_id: str) -> dict[str, Any]:
    with db_connection() as db:
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found.")
    return task_record(row)


@app.delete("/v1/tasks/{task_id}", dependencies=[Depends(require_token)])
async def delete_task(task_id: str) -> dict[str, str]:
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
