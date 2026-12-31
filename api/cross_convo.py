"""Cross-conversation message queue for named ChatGPT tab profiles.

Messages are persisted in SQLite until the receiving tab confirms that ChatGPT
accepted the message. A busy tab simply leaves its inbox item queued.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ContextManager

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_cross_convo_schema(db: sqlite3.Connection) -> None:
    """Create the durable, per-tab message queue."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS cross_convo_messages (
            message_id TEXT PRIMARY KEY,
            source_tab_id INTEGER NOT NULL,
            target_tab_id INTEGER NOT NULL,
            source_profile_name TEXT NOT NULL DEFAULT 'ChatGPT',
            target_profile_name TEXT NOT NULL,
            source_profile_id TEXT NOT NULL DEFAULT '',
            target_profile_id TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            created_at TEXT NOT NULL,
            delivered_at TEXT,
            started_at TEXT
        )"""
    )
    # Existing installations need this additive migration.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(cross_convo_messages)")}
    if "source_profile_name" not in columns:
        db.execute("ALTER TABLE cross_convo_messages ADD COLUMN source_profile_name TEXT NOT NULL DEFAULT 'ChatGPT'")
    if "source_profile_id" not in columns:
        db.execute("ALTER TABLE cross_convo_messages ADD COLUMN source_profile_id TEXT NOT NULL DEFAULT ''")
    if "target_profile_id" not in columns:
        db.execute("ALTER TABLE cross_convo_messages ADD COLUMN target_profile_id TEXT NOT NULL DEFAULT ''")
    if "started_at" not in columns:
        db.execute("ALTER TABLE cross_convo_messages ADD COLUMN started_at TEXT")
    if "reserved_at" not in columns:
        db.execute("ALTER TABLE cross_convo_messages ADD COLUMN reserved_at TEXT")
    db.execute(
        """UPDATE cross_convo_messages SET started_at=created_at
           WHERE status='sending' AND started_at IS NULL"""
    )
    db.execute(
        """UPDATE cross_convo_messages SET reserved_at=created_at
           WHERE status='reserved' AND reserved_at IS NULL"""
    )
    # Keep one idempotency record for each accepted request. Completed
    # deliveries retain this row as a tombstone until the associated Bridge
    # queue is cleared, preventing a delayed sender retry from recreating it.
    db.execute(
        """CREATE TABLE IF NOT EXISTS cross_convo_dedup (
            message_id TEXT PRIMARY KEY,
            source_tab_id INTEGER NOT NULL,
            target_tab_id INTEGER NOT NULL,
            source_profile_name TEXT NOT NULL DEFAULT 'ChatGPT',
            target_profile_name TEXT NOT NULL DEFAULT '',
            source_profile_id TEXT NOT NULL DEFAULT '',
            target_profile_id TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )
    # Completed queue rows are deleted, so tombstones also need stable profile
    # IDs to be cleaned when a browser tab is recreated with a new tab ID.
    dedup_columns = {row["name"] for row in db.execute("PRAGMA table_info(cross_convo_dedup)")}
    if "source_profile_name" not in dedup_columns:
        db.execute("ALTER TABLE cross_convo_dedup ADD COLUMN source_profile_name TEXT NOT NULL DEFAULT 'ChatGPT'")
    if "target_profile_name" not in dedup_columns:
        db.execute("ALTER TABLE cross_convo_dedup ADD COLUMN target_profile_name TEXT NOT NULL DEFAULT ''")
    if "source_profile_id" not in dedup_columns:
        db.execute("ALTER TABLE cross_convo_dedup ADD COLUMN source_profile_id TEXT NOT NULL DEFAULT ''")
    if "target_profile_id" not in dedup_columns:
        db.execute("ALTER TABLE cross_convo_dedup ADD COLUMN target_profile_id TEXT NOT NULL DEFAULT ''")
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_cross_convo_inbox
           ON cross_convo_messages(target_tab_id, status, created_at)"""
    )


class PingRequest(BaseModel):
    source_tab_id: int = Field(ge=0)
    target_tab_id: int = Field(ge=0)
    # Require the sender identity so missing extension profile data cannot
    # silently turn every outgoing ping into "From: ChatGPT".
    source_profile_name: str = Field(min_length=1, max_length=80)
    target_profile_name: str = Field(min_length=1, max_length=80)
    # Stable extension profile IDs prevent same-name tabs from sharing cleanup scope.
    source_profile_id: str | None = Field(default=None, min_length=1, max_length=80)
    target_profile_id: str | None = Field(default=None, min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=12000)
    message_id: str | None = Field(default=None, min_length=1, max_length=80)


class AcknowledgeRequest(BaseModel):
    tab_id: int = Field(ge=0)


def create_cross_convo_router(
    db_connection: Callable[[], ContextManager[sqlite3.Connection]],
    require_token: Callable[..., None],
) -> APIRouter:
    """Build authenticated send, inbox, and acknowledgement routes."""
    router = APIRouter()

    @router.post("/v1/cross-convo/messages", status_code=202,
                 dependencies=[Depends(require_token)])
    def send_message(body: PingRequest) -> dict[str, Any]:
        message = body.message.strip()
        source_profile_name = body.source_profile_name.strip()
        profile_name = body.target_profile_name.strip()
        source_profile_id = (body.source_profile_id or "").strip()
        target_profile_id = (body.target_profile_id or "").strip()
        if not message or not source_profile_name or not profile_name:
            raise HTTPException(status_code=422, detail="Sender, target, and message cannot be blank.")
        if body.source_tab_id == body.target_tab_id:
            raise HTTPException(status_code=422, detail="A tab cannot ping itself.")
        message_id = body.message_id or str(uuid.uuid4())
        created_at = utc_now()
        with db_connection() as db:
            cursor = db.execute(
                """INSERT OR IGNORE INTO cross_convo_dedup(
                    message_id, source_tab_id, target_tab_id, source_profile_name,
                    target_profile_name, source_profile_id, target_profile_id,
                    message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (message_id, body.source_tab_id, body.target_tab_id,
                 source_profile_name, profile_name, source_profile_id,
                 target_profile_id, message, created_at),
            )
            dedup = db.execute(
                """SELECT source_tab_id, target_tab_id, source_profile_id,
                          target_profile_id, message, created_at
                   FROM cross_convo_dedup WHERE message_id=?""", (message_id,),
            ).fetchone()
            if (dedup is None or dedup["source_tab_id"] != body.source_tab_id or
                    dedup["target_tab_id"] != body.target_tab_id or dedup["message"] != message or
                    dedup["source_profile_id"] not in ("", source_profile_id) or
                    dedup["target_profile_id"] not in ("", target_profile_id)):
                raise HTTPException(status_code=409, detail="Ping ID conflicts with an existing message.")
            # A retry from a newer extension may carry stable IDs for a request
            # first accepted by an older version. Backfill only empty legacy IDs.
            if cursor.rowcount == 0 and (source_profile_id or target_profile_id):
                db.execute(
                    """UPDATE cross_convo_dedup
                       SET source_profile_id=CASE WHEN source_profile_id='' THEN ? ELSE source_profile_id END,
                           target_profile_id=CASE WHEN target_profile_id='' THEN ? ELSE target_profile_id END
                       WHERE message_id=?""",
                    (source_profile_id, target_profile_id, message_id),
                )
                db.execute(
                    """UPDATE cross_convo_messages
                       SET source_profile_id=CASE WHEN source_profile_id='' THEN ? ELSE source_profile_id END,
                           target_profile_id=CASE WHEN target_profile_id='' THEN ? ELSE target_profile_id END
                       WHERE message_id=?""",
                    (source_profile_id, target_profile_id, message_id),
                )
            if cursor.rowcount == 1:
                db.execute(
                    """INSERT INTO cross_convo_messages(
                        message_id, source_tab_id, target_tab_id, source_profile_name,
                        target_profile_name, source_profile_id, target_profile_id,
                        message, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)""",
                    (message_id, body.source_tab_id, body.target_tab_id,
                     source_profile_name, profile_name, source_profile_id,
                     target_profile_id, message, created_at),
                )
                status = "queued"
            else:
                existing = db.execute(
                    "SELECT status FROM cross_convo_messages WHERE message_id=?", (message_id,),
                ).fetchone()
                status = existing["status"] if existing else "already_processed_or_cancelled"
        return {
            "message_id": message_id, "status": status,
            "created_at": dedup["created_at"], "duplicate": cursor.rowcount == 0
        }


    @router.delete("/v1/cross-convo/queue", dependencies=[Depends(require_token)])
    def clear_tab_queue(
        tab_id: int = Query(ge=0),
        profile_name: str | None = Query(default=None, min_length=1, max_length=80),
        profile_id: str | None = Query(default=None, min_length=1, max_length=80),
    ) -> dict[str, int]:
        """Clear not-yet-submitted pings tied to this tab or stable profile ID.

        Queued/reserved rows are safe to remove. A row already in 'sending'
        has an unknown ChatGPT submission outcome, so preserve it as 'uncertain'
        for explicit review rather than silently losing a possibly delivered ping.
        Profile-name matching is retained only for legacy rows.
        """
        name = profile_name.strip() if profile_name else None
        stable_id = profile_id.strip() if profile_id else None
        with db_connection() as db:
            legacy_name_match = """(
                ? IS NOT NULL AND source_profile_id='' AND target_profile_id=''
                AND (lower(source_profile_name)=lower(?) OR
                     lower(target_profile_name)=lower(?))
            )"""
            where = """source_tab_id=? OR target_tab_id=?
                OR (? IS NOT NULL AND (source_profile_id=? OR target_profile_id=?))
                OR """ + legacy_name_match
            parameters = (
                tab_id, tab_id, stable_id, stable_id, stable_id,
                name, name, name,
            )
            # An in-flight submission has an ambiguous outcome. Preserve it
            # for review; deleting it here could lose a ping ChatGPT accepted.
            db.execute(
                "UPDATE cross_convo_messages SET status='uncertain' WHERE " +
                where + " AND status='sending'",
                parameters,
            )
            safe_to_delete = where + " AND status IN ('queued', 'reserved')"
            matching_ids = db.execute(
                "SELECT message_id FROM cross_convo_messages WHERE " + safe_to_delete,
                parameters,
            ).fetchall()
            message_ids = [row["message_id"] for row in matching_ids]
            cursor = db.execute(
                "DELETE FROM cross_convo_messages WHERE " + safe_to_delete,
                parameters,
            )
            deleted_count = cursor.rowcount
            # Only tombstones for safely cancelled, not-yet-submitted rows are
            # removed. Uncertain rows retain their idempotency history.
            if message_ids:
                placeholders = ",".join("?" for _ in message_ids)
                db.execute(
                    f"DELETE FROM cross_convo_dedup WHERE message_id IN ({placeholders})",
                    message_ids,
                )
            # Also remove completed tombstones for this profile, but retain
            # dedup records attached to in-flight/uncertain rows for review.
            matching_dedup = db.execute(
                "SELECT message_id FROM cross_convo_dedup WHERE " + where,
                parameters,
            ).fetchall()
            for item in matching_dedup:
                still_queued = db.execute(
                    "SELECT 1 FROM cross_convo_messages WHERE message_id=?",
                    (item["message_id"],),
                ).fetchone()
                if not still_queued:
                    db.execute(
                        "DELETE FROM cross_convo_dedup WHERE message_id=?",
                        (item["message_id"],),
                    )
        return {"tab_id": tab_id, "deleted_count": deleted_count}

    @router.get("/v1/cross-convo/inbox", dependencies=[Depends(require_token)])
    def get_inbox(
        tab_id: int = Query(ge=0),
        limit: int = Query(default=10, ge=1, le=50),
    ) -> list[dict[str, Any]]:
        """Return pending messages without removing them from the queue."""
        with db_connection() as db:
            # A stale reservation has an unknown owner/outcome. Do not
            # automatically requeue it: the original sender may still resume.
            # Move it to the explicit-review queue instead.
            stale_cutoff = (
                datetime.now(timezone.utc) - timedelta(minutes=2)
            ).isoformat()
            # Inbox polling is frequent. Avoid taking SQLite's writer lock
            # unless there is actually a stale reservation or send to update.
            stale_reserved = db.execute(
                """SELECT 1 FROM cross_convo_messages
                   WHERE target_tab_id=? AND status='reserved'
                     AND reserved_at IS NOT NULL AND reserved_at < ? LIMIT 1""",
                (tab_id, stale_cutoff),
            ).fetchone()
            if stale_reserved:
                db.execute(
                    """UPDATE cross_convo_messages SET status='uncertain'
                       WHERE target_tab_id=? AND status='reserved'
                         AND reserved_at IS NOT NULL AND reserved_at < ?""",
                    (tab_id, stale_cutoff),
                )
            # A send that remains in progress beyond the safety window has an
            # unknown outcome. Mark it uncertain rather than silently retrying
            # it and risking duplicate delivery.
            stale_sending = db.execute(
                """SELECT 1 FROM cross_convo_messages
                   WHERE target_tab_id=? AND status='sending'
                     AND started_at IS NOT NULL AND started_at < ? LIMIT 1""",
                (tab_id, stale_cutoff),
            ).fetchone()
            if stale_sending:
                db.execute(
                    """UPDATE cross_convo_messages SET status='uncertain'
                       WHERE target_tab_id=? AND status='sending'
                         AND started_at IS NOT NULL AND started_at < ?""",
                    (tab_id, stale_cutoff),
                )
            rows = db.execute(
                """SELECT message_id, source_tab_id, target_tab_id,
                          source_profile_name, target_profile_name, message, created_at
                   FROM cross_convo_messages
                   WHERE target_tab_id=? AND status='queued'
                   ORDER BY created_at ASC LIMIT ?""",
                (tab_id, limit),
            ).fetchall()
        messages = [dict(row) for row in rows]
        # Keep routing-header formatting canonical for every extension client.
        for item in messages:
            item["formatted_message"] = (
                f"To: {item['target_profile_name']}\n"
                f"From: {item['source_profile_name']}\n\n"
                f"{item['message']}"
            )
        return messages

    @router.post("/v1/cross-convo/messages/{message_id}/ack",
                 dependencies=[Depends(require_token)])
    def acknowledge_message(
        message_id: str, body: AcknowledgeRequest
    ) -> dict[str, str]:
        """Atomically claim a queued ping for exactly one recipient poller."""
        with db_connection() as db:
            row = db.execute(
                "SELECT target_tab_id, status FROM cross_convo_messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Ping message not found.")
            if row["target_tab_id"] != body.tab_id:
                raise HTTPException(status_code=403, detail="Only the recipient tab can acknowledge this message.")
            # The conditional UPDATE is the claim: SQLite serializes writers,
            # so only one concurrent poller can change queued -> reserved.
            cursor = db.execute(
                """UPDATE cross_convo_messages
                   SET status='reserved', reserved_at=?
                   WHERE message_id=? AND target_tab_id=? AND status='queued'""",
                (utc_now(), message_id, body.tab_id),
            )
            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Ping has already been claimed or is no longer available.",
                )
        return {"message_id": message_id, "status": "reserved"}

    @router.post("/v1/cross-convo/messages/{message_id}/start",
                 dependencies=[Depends(require_token)])
    def start_message(
        message_id: str, body: AcknowledgeRequest
    ) -> dict[str, str]:
        """Move a claimed ping into the submission window exactly once."""
        with db_connection() as db:
            row = db.execute(
                "SELECT target_tab_id, status FROM cross_convo_messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Ping message not found.")
            if row["target_tab_id"] != body.tab_id:
                raise HTTPException(status_code=403, detail="Only the recipient tab can start this message.")
            cursor = db.execute(
                """UPDATE cross_convo_messages
                   SET status='sending', started_at=?
                   WHERE message_id=? AND target_tab_id=? AND status='reserved'""",
                (utc_now(), message_id, body.tab_id),
            )
            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Ping is not reserved for delivery or has already started.",
                )
        return {"message_id": message_id, "status": "sending"}

    @router.get("/v1/cross-convo/uncertain", dependencies=[Depends(require_token)])
    def get_uncertain_messages(tab_id: int = Query(ge=0)) -> list[dict[str, Any]]:
        """List pings whose submission outcome could not be confirmed safely."""
        with db_connection() as db:
            rows = db.execute(
                """SELECT message_id, source_tab_id, target_tab_id, message, started_at
                   FROM cross_convo_messages WHERE target_tab_id=? AND status='uncertain'
                   ORDER BY started_at ASC""", (tab_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    @router.post("/v1/cross-convo/messages/{message_id}/resolve",
                 dependencies=[Depends(require_token)])
    def resolve_uncertain_message(
        message_id: str, body: AcknowledgeRequest, retry: bool = Query(default=False)
    ) -> dict[str, str]:
        """Explicitly discard or requeue an uncertain ping after human review."""
        with db_connection() as db:
            row = db.execute(
                "SELECT target_tab_id, status FROM cross_convo_messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Ping message not found.")
            if row["target_tab_id"] != body.tab_id:
                raise HTTPException(status_code=403, detail="Only the recipient tab can resolve this ping.")
            if row["status"] != "uncertain":
                raise HTTPException(status_code=409, detail="Only an uncertain ping can be resolved.")
            # Resolve with a conditional write as well as the read above.
            # Two popup actions can race; only one may change an uncertain ping.
            if retry:
                cursor = db.execute(
                    """UPDATE cross_convo_messages SET status='queued', started_at=NULL
                       WHERE message_id=? AND target_tab_id=? AND status='uncertain'""",
                    (message_id, body.tab_id),
                )
            else:
                cursor = db.execute(
                    """DELETE FROM cross_convo_messages
                       WHERE message_id=? AND target_tab_id=? AND status='uncertain'""",
                    (message_id, body.tab_id),
                )
            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="This uncertain ping was already resolved by another request.",
                )
            if not retry:
                # Discarding consumes the idempotency key too; a deliberate new
                # ping must not be blocked by a record for a discarded message.
                db.execute(
                    "DELETE FROM cross_convo_dedup WHERE message_id=?",
                    (message_id,),
                )
        return {"message_id": message_id, "status": "queued" if retry else "discarded"}

    @router.post("/v1/cross-convo/messages/{message_id}/complete",
                 dependencies=[Depends(require_token)])
    def complete_message(
        message_id: str, body: AcknowledgeRequest
    ) -> dict[str, Any]:
        """Remove a ping after the recipient confirms ChatGPT accepted it."""
        with db_connection() as db:
            # Remove the delivery row, but retain its idempotency key. A sender
            # may retry after losing the original HTTP response; the tombstone
            # prevents that retry from recreating an already-delivered ping.
            cursor = db.execute(
                """DELETE FROM cross_convo_messages
                   WHERE message_id=? AND target_tab_id=? AND status='sending'""",
                (message_id, body.tab_id),
            )
            if cursor.rowcount != 1:
                row = db.execute(
                    "SELECT target_tab_id, status FROM cross_convo_messages WHERE message_id=?",
                    (message_id,),
                ).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Ping was cancelled or already removed from the queue.")
                if row["target_tab_id"] != body.tab_id:
                    raise HTTPException(status_code=403, detail="Only the recipient tab can complete this message.")
                raise HTTPException(
                    status_code=409,
                    detail="Ping is no longer in the sending state and was not deleted.",
                )
        return {"message_id": message_id, "status": "delivered", "deleted": True}

    return router
