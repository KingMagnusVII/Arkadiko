# Unit tests for OpenClaw JSON-output parsing and tab-profile persistence.

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from profile_system import (
    ProfileTaskQueueCleanupResponse,
    clear_profile_task_rows,
    create_profile_router,
)

from main import (
    BACKGROUND_TASKS,
    TaskRequest,
    ensure_task_schema,
    extract_agent_output,
    get_profile_context,
    recover_interrupted_tasks,
    stop_background_tasks,
)


class BackgroundTaskShutdownTests(unittest.IsolatedAsyncioTestCase):
    """Verify API shutdown cancels and awaits owned background tasks."""

    async def test_shutdown_cancels_and_awaits_background_tasks(self):
        started = asyncio.Event()
        finished = asyncio.Event()

        async def pending_work():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()

        task = asyncio.create_task(pending_work())
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(BACKGROUND_TASKS.discard)
        await started.wait()

        await stop_background_tasks()

        self.assertTrue(task.cancelled())
        self.assertTrue(finished.is_set())


class AgentOutputTests(unittest.TestCase):
    """Verify that CLI output parsing supports the response shapes we expect."""

    def test_extracts_final_text_from_json_envelope(self):
        text, error = extract_agent_output(
            '{"ok":true,"final":"Hi Bye World","payloads":[{"text":"Hi Bye World"}]}'
        )
        self.assertEqual(text, "Hi Bye World")
        self.assertIsNone(error)

    def test_extracts_payload_text_when_final_is_missing(self):
        text, error = extract_agent_output(
            '{"ok":true,"payloads":[{"text":"first"},{"text":"second"}]}'
        )
        self.assertEqual(text, "first\nsecond")
        self.assertIsNone(error)

    def test_reports_structured_agent_error(self):
        text, error = extract_agent_output(
            '{"ok":false,"final":"Task failed","error":{"message":"Node unavailable"}}'
        )
        self.assertEqual(text, "Task failed")
        self.assertEqual(error, "Node unavailable")

    def test_preserves_non_json_stdout(self):
        text, error = extract_agent_output("plain output")
        self.assertEqual(text, "plain output")
        self.assertIsNone(error)


class TabProfileTests(unittest.TestCase):
    """Verify task metadata stays scoped to the originating browser tab."""

    def test_task_request_accepts_profile_metadata(self):
        request = TaskRequest(
            task="Run tests",
            profile_id="tab-profile-123",
            profile_name="Work account",
            tab_id=42,
        )
        self.assertEqual(request.profile_id, "tab-profile-123")
        self.assertEqual(request.profile_name, "Work account")
        self.assertEqual(request.tab_id, 42)

    def test_task_request_keeps_backward_compatible_defaults(self):
        request = TaskRequest(task="Run tests")
        self.assertEqual(request.profile_id, "default")
        self.assertEqual(request.profile_name, "Default")
        self.assertIsNone(request.tab_id)

    def test_task_request_rejects_whitespace_only_profile_values(self):
        for field, value in (("profile_id", "   "), ("profile_name", "  ")):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError):
                    TaskRequest(task="Run tests", **{field: value})

    def test_profile_queue_cleanup_returns_retryable_error_when_sqlite_is_locked(self):
        @contextmanager
        def locked_connection():
            raise sqlite3.OperationalError("database is locked")
            yield

        router = create_profile_router(locked_connection, dict, lambda: None)
        endpoint = next(
            route.endpoint
            for route in router.routes
            if getattr(route, "path", None) == "/v1/profiles/{profile_id}/tasks/queue"
        )

        with self.assertRaises(HTTPException) as raised:
            endpoint("profile-a", tab_id=476811993)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "2")
        self.assertIn("database is busy", raised.exception.detail.lower())

    def test_profile_queue_cleanup_reports_unexpected_failures(self):
        @contextmanager
        def broken_connection():
            raise ValueError("unexpected connection failure")
            yield

        router = create_profile_router(broken_connection, dict, lambda: None)
        endpoint = next(
            route.endpoint
            for route in router.routes
            if getattr(route, "path", None) == "/v1/profiles/{profile_id}/tasks/queue"
        )

        with self.assertRaises(HTTPException) as raised:
            endpoint("profile-a", tab_id=476811993)

        self.assertEqual(raised.exception.status_code, 500)
        self.assertIn("ValueError", raised.exception.detail)
        self.assertIn("Bridge API log", raised.exception.detail)

    def test_profile_queue_cleanup_response_accepts_uuid_profile_id(self):
        profile_id = "533ada39-75a5-4896-a0e1-35650be40454"

        @contextmanager
        def empty_connection():
            db = sqlite3.connect(":memory:")
            db.execute(
                "CREATE TABLE tasks (profile_id TEXT, tab_id INTEGER, status TEXT)"
            )
            try:
                yield db
            finally:
                db.close()

        router = create_profile_router(empty_connection, dict, lambda: None)
        route = next(
            route
            for route in router.routes
            if getattr(route, "path", None) == "/v1/profiles/{profile_id}/tasks/queue"
        )

        response = route.endpoint(profile_id, tab_id=476811993)

        self.assertIs(route.response_model, ProfileTaskQueueCleanupResponse)
        validated = ProfileTaskQueueCleanupResponse.model_validate(response)
        self.assertEqual(validated.profile_id, profile_id)
        self.assertEqual(validated.tab_id, 476811993)
        self.assertEqual(validated.deleted_count, 0)
        self.assertEqual(validated.running_count, 0)

    def test_profile_queue_cleanup_preserves_running_and_other_tabs(self):
        db = sqlite3.connect(":memory:")
        db.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, profile_id TEXT, tab_id INTEGER, status TEXT)"
        )
        db.executemany(
            "INSERT INTO tasks VALUES (?, ?, ?, ?)",
            [
                ("queued", "profile-a", 7, "queued"),
                ("completed", "profile-a", 7, "completed"),
                ("running", "profile-a", 7, "running"),
                ("other-tab", "profile-a", 8, "queued"),
            ],
        )
        db.commit()

        deleted, running = clear_profile_task_rows(db, "profile-a", 7)

        self.assertEqual((deleted, running), (2, 1))
        remaining = db.execute(
            "SELECT task_id, status FROM tasks ORDER BY task_id"
        ).fetchall()
        self.assertEqual(remaining, [("other-tab", "queued"), ("running", "running")])
        db.close()

    def test_schema_migrates_existing_task_table(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute(
            """CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, task TEXT NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                stdout TEXT, stderr TEXT, exit_code INTEGER, error TEXT
            )"""
        )
        db.execute(
            "INSERT INTO tasks(task_id, task, status, created_at) VALUES ('old', 'legacy', 'completed', 'now')"
        )

        ensure_task_schema(db)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
        row = db.execute("SELECT profile_id, profile_name, tab_id FROM tasks WHERE task_id='old'").fetchone()

        self.assertTrue({"profile_id", "profile_name", "tab_id"}.issubset(columns))
        self.assertEqual(row["profile_id"], "default")
        self.assertEqual(row["profile_name"], "Default")
        self.assertIsNone(row["tab_id"])
        db.close()

    def test_schema_creation_is_idempotent(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        ensure_task_schema(db)
        ensure_task_schema(db)
        columns = [row["name"] for row in db.execute("PRAGMA table_info(tasks)")]
        self.assertEqual(columns.count("profile_id"), 1)
        db.close()

    def test_startup_requeues_never_started_tasks_and_fails_ambiguous_runs(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        ensure_task_schema(db)
        db.executemany(
            """INSERT INTO tasks(task_id, task, status, created_at)
               VALUES (?, ?, ?, ?)""",
            [
                ("queued-1", "echo queued", "queued", "2026-12-30T00:00:00+00:00"),
                ("running-1", "do something", "running", "2026-12-30T00:01:00+00:00"),
                ("done-1", "already done", "completed", "2026-12-30T00:02:00+00:00"),
            ],
        )

        pending = recover_interrupted_tasks(db)

        self.assertEqual(pending, [("queued-1", "echo queued")])
        running = db.execute(
            "SELECT status, completed_at, error FROM tasks WHERE task_id='running-1'"
        ).fetchone()
        self.assertEqual(running["status"], "failed")
        self.assertIsNotNone(running["completed_at"])
        self.assertIn("outcome is unknown", running["error"])
        completed = db.execute(
            "SELECT status FROM tasks WHERE task_id='done-1'"
        ).fetchone()
        self.assertEqual(completed["status"], "completed")
        db.close()



class ContextInjectionTests(unittest.TestCase):
    """Verify root-level recipient context lookup and path validation."""

    def test_loads_the_matching_recipient_file(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "Magnus.txt").write_text("Follow the Magnus context.", encoding="utf-8")
            with patch("main.CONTEXT_DIR", Path(directory)):
                result = get_profile_context("Magnus")

        self.assertEqual(result, {
            "profile_name": "Magnus",
            "context": "Follow the Magnus context.",
            "found": True,
            "context_length": len("Follow the Magnus context."),
        })

    def test_missing_context_file_returns_empty_context(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("main.CONTEXT_DIR", Path(directory)):
                result = get_profile_context("Orchestrator")

        self.assertEqual(result, {
            "profile_name": "Orchestrator",
            "context": "",
            "found": False,
            "context_length": 0,
        })

    def test_existing_empty_file_is_reported_as_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "Magnus.txt").write_text("  \n", encoding="utf-8")
            with patch("main.CONTEXT_DIR", Path(directory)):
                result = get_profile_context("Magnus")

        self.assertEqual(result, {
            "profile_name": "Magnus",
            "context": "",
            "found": True,
            "context_length": 0,
        })

    def test_rejects_path_traversal_and_path_separators(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("main.CONTEXT_DIR", Path(directory)):
                for profile_name in ("../.env", "folder\\Magnus", "folder/Magnus"):
                    with self.subTest(profile_name=profile_name):
                        with self.assertRaises(HTTPException) as raised:
                            get_profile_context(profile_name)
                        self.assertEqual(raised.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
