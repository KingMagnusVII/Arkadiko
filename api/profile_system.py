"""Bridge tab-profile models, SQLite migration, and profile-scoped task routes.

This module owns the API-side profile feature. Browser-side profile identity and
report presentation remain in the extension.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Callable, ContextManager

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator


logger = logging.getLogger(__name__)


class ProfileTaskQueueCleanupResponse(BaseModel):
    """Typed result for clearing one profile's queued and completed tasks."""

    profile_id: str
    tab_id: int
    deleted_count: int
    running_count: int


class ProfileTaskFields(BaseModel):
    """Optional profile metadata accepted with task submissions."""

    profile_id: str = Field(default="default", min_length=1, max_length=64)
    profile_name: str = Field(default="Default", min_length=1, max_length=80)
    tab_id: int | None = Field(default=None, ge=0)

    @field_validator("profile_id", "profile_name")
    @classmethod
    def require_nonblank_profile_values(cls, value: str) -> str:
        """Reject whitespace-only identifiers before they reach persistent storage."""
        normalized = value.strip()
        if not normalized:
            raise ValueError("Profile ID and profile name cannot be blank.")
        return normalized

    def profile_metadata(self) -> tuple[str, str, int | None]:
        """Return normalized profile values for the task-ledger insert."""
        return self.profile_id.strip(), self.profile_name.strip(), self.tab_id


def ensure_profile_schema(db: sqlite3.Connection) -> None:
    """Add profile columns to an existing task table without changing old rows."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
    migrations = {
        "profile_id": (
            "ALTER TABLE tasks ADD COLUMN "
            "profile_id TEXT NOT NULL DEFAULT 'default'"
        ),
        "profile_name": (
            "ALTER TABLE tasks ADD COLUMN "
            "profile_name TEXT NOT NULL DEFAULT 'Default'"
        ),
        "tab_id": "ALTER TABLE tasks ADD COLUMN tab_id INTEGER",
    }
    for column, statement in migrations.items():
        if column not in columns:
            db.execute(statement)


def clear_profile_task_rows(
    db: sqlite3.Connection, profile_id: str, tab_id: int
) -> tuple[int, int]:
    """Purge non-running task rows while preserving active work.

    Let the shared database context manage the write transaction. Starting an
    immediate transaction here needlessly takes SQLite’s reserved write lock
    before the cleanup has performed any writes, which can make Bridge shutdown
    fail under otherwise harmless concurrent database activity.
    """
    running = db.execute(
        "SELECT COUNT(*) FROM tasks WHERE profile_id=? AND tab_id=? AND status='running'",
        (profile_id, tab_id),
    ).fetchone()[0]
    cursor = db.execute(
        "DELETE FROM tasks WHERE profile_id=? AND tab_id=? "
        "AND status IN ('queued', 'completed', 'failed')",
        (profile_id, tab_id),
    )
    return cursor.rowcount, running


def create_profile_router(
    db_connection: Callable[[], ContextManager[sqlite3.Connection]],
    task_record: Callable[[sqlite3.Row], dict[str, Any]],
    require_token: Callable[..., None],
) -> APIRouter:
    """Build authenticated task-list routes with optional profile filtering."""
    router = APIRouter()

    @router.get("/v1/tasks", dependencies=[Depends(require_token)])
    def list_tasks(
        profile_id: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        """List recent tasks, optionally restricted to one tab profile."""
        with db_connection() as db:
            if profile_id:
                rows = db.execute(
                    "SELECT * FROM tasks WHERE profile_id=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (profile_id, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [task_record(row) for row in rows]

    @router.get(
        "/v1/profiles/{profile_id}/tasks",
        dependencies=[Depends(require_token)],
    )
    def list_profile_tasks(
        profile_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        """Return only tasks and outputs belonging to the requested profile."""
        with db_connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE profile_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (profile_id, limit),
            ).fetchall()
        return [task_record(row) for row in rows]

    @router.delete(
        "/v1/profiles/{profile_id}/tasks/queue",
        dependencies=[Depends(require_token)],
        response_model=ProfileTaskQueueCleanupResponse,
    )
    def clear_profile_task_queue(
        profile_id: str,
        tab_id: int = Query(ge=0),
    ) -> ProfileTaskQueueCleanupResponse:
        """Remove queued task inputs and finished outputs for one Bridge profile.

        A running OpenClaw process is not force-killed. Its record remains so
        an in-flight external operation is never mistaken for a cancelled one.
        """
        try:
            with db_connection() as db:
                deleted, running = clear_profile_task_rows(db, profile_id, tab_id)
        except sqlite3.OperationalError as exc:
            # SQLite can reject BEGIN IMMEDIATE when another request currently
            # owns the write lock. Return a retryable response instead of an
            # opaque 500; the transaction context rolls back before this runs.
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                logger.warning(
                    "Profile task queue cleanup is temporarily blocked "
                    "(profile=%s, tab=%s): %s",
                    profile_id, tab_id, exc,
                )
                raise HTTPException(
                    status_code=503,
                    detail="The task database is busy. Retry queue cleanup shortly.",
                    headers={"Retry-After": "2"},
                ) from exc
            logger.exception(
                "Profile task queue cleanup failed (profile=%s, tab=%s)",
                profile_id, tab_id,
            )
            raise HTTPException(
                status_code=500,
                detail="Profile task queue cleanup failed. Check the Bridge API log.",
            ) from exc
        except sqlite3.Error as exc:
            logger.exception(
                "Profile task queue database error (profile=%s, tab=%s)",
                profile_id, tab_id,
            )
            raise HTTPException(
                status_code=500,
                detail="Profile task queue database error. Check the Bridge API log.",
            ) from exc
        except Exception as exc:
            # FastAPI otherwise replaces unexpected failures with the opaque
            # "Internal Server Error" response seen by the extension. Keep the
            # traceback in the API log and return a stable diagnostic message.
            logger.exception(
                "Unexpected profile task queue cleanup failure "
                "(profile=%s, tab=%s)",
                profile_id, tab_id,
            )
            raise HTTPException(
                status_code=500,
                detail=(
                    "Unexpected profile task queue cleanup failure "
                    f"({type(exc).__name__}). Check the Bridge API log."
                ),
            ) from exc

        return ProfileTaskQueueCleanupResponse(
            profile_id=profile_id,
            tab_id=tab_id,
            deleted_count=deleted,
            running_count=running,
        )

    return router
