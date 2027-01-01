"""Regression tests for cross-chat ping reservation and recovery."""

import sqlite3
import threading
import unittest
import tempfile
import os
from contextlib import contextmanager

from fastapi import HTTPException
from pydantic import ValidationError

from datetime import datetime, timedelta, timezone

from cross_convo import AcknowledgeRequest, PingRequest, create_cross_convo_router, ensure_cross_convo_schema, utc_now


class CrossConvoReservationTests(unittest.TestCase):
    def setUp(self):
        handle, self.db_path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(handle)
        self.db = sqlite3.connect(self.db_path)
        self.db.row_factory = sqlite3.Row
        ensure_cross_convo_schema(self.db)
        self.db.execute(
            """INSERT INTO cross_convo_messages(
                message_id, source_tab_id, target_tab_id, target_profile_name,
                message, status, created_at
            ) VALUES ('ping-1', 1, 2, 'Main', 'hello', 'queued', ?)""",
            (utc_now(),),
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        os.unlink(self.db_path)

    def test_only_one_concurrent_claim_succeeds(self):
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def claim():
            connection = sqlite3.connect(self.db_path, timeout=5)
            try:
                barrier.wait()
                cursor = connection.execute(
                    """UPDATE cross_convo_messages
                       SET status='reserved', reserved_at=?
                       WHERE message_id='ping-1' AND target_tab_id=2 AND status='queued'""",
                    (utc_now(),),
                )
                connection.commit()
                with lock:
                    outcomes.append(cursor.rowcount)
            finally:
                connection.close()

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(outcomes), [0, 1])
        row = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone()
        self.assertEqual(row["status"], "reserved")

    def test_inbox_poll_does_not_reset_fresh_reservation(self):
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='reserved', reserved_at=? WHERE message_id='ping-1'""",
            (utc_now(),),
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='uncertain'
               WHERE target_tab_id=2 AND status='reserved'
                 AND reserved_at IS NOT NULL AND reserved_at < ?""",
            (cutoff,),
        )
        self.db.commit()
        row = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone()
        self.assertEqual(row["status"], "reserved")

    def test_stale_reservation_becomes_uncertain_but_sending_is_not(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='reserved', reserved_at=? WHERE message_id='ping-1'""",
            (old,),
        )
        self.db.execute(
            """INSERT INTO cross_convo_messages(
                message_id, source_tab_id, target_tab_id, target_profile_name,
                message, status, created_at, started_at
            ) VALUES ('ping-2', 1, 2, 'Main', 'world', 'sending', ?, ?)""",
            (old, old),
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='uncertain'
               WHERE target_tab_id=2 AND status='reserved'
                 AND reserved_at IS NOT NULL AND reserved_at < ?""",
            (cutoff,),
        )
        self.db.commit()
        statuses = {
            row["message_id"]: row["status"]
            for row in self.db.execute(
                "SELECT message_id, status FROM cross_convo_messages"
            )
        }
        self.assertEqual(statuses["ping-1"], "uncertain")
        self.assertEqual(statuses["ping-2"], "sending")


    def _endpoint(self, path, connection_factory=None):
        @contextmanager
        def db_connection():
            connection = sqlite3.connect(self.db_path, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

        router = create_cross_convo_router(connection_factory or db_connection, lambda: None)
        return next(route.endpoint for route in router.routes if route.path == path)

    def test_inbox_endpoint_moves_stale_reservation_to_uncertain(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='reserved', reserved_at=? WHERE message_id='ping-1'""",
            (old,),
        )
        self.db.commit()

        response = self._endpoint("/v1/cross-convo/inbox")(tab_id=2, limit=10)

        self.assertEqual(response, [])
        status = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone()["status"]
        self.assertEqual(status, "uncertain")

    def test_completion_loses_race_to_stale_recovery_and_retry(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='sending', started_at=? WHERE message_id='ping-1'""",
            (old,),
        )
        self.db.commit()

        class RacingConnection:
            def __init__(self, connection):
                self.connection = connection
                self.raced = False

            def execute(self, sql, parameters=()):
                # The completion DELETE is conditional on status='sending'.
                # Simulate recovery and a retry immediately before that write.
                if (not self.raced and
                        sql.lstrip().startswith("DELETE FROM cross_convo_messages")):
                    self.raced = True
                    self.connection.execute(
                        """UPDATE cross_convo_messages SET status='uncertain'
                           WHERE message_id='ping-1' AND status='sending'"""
                    )
                    self.connection.execute(
                        """UPDATE cross_convo_messages SET status='queued'
                           WHERE message_id='ping-1' AND status='uncertain'"""
                    )
                    # Commit the competing request independently so the
                    # completion handler cannot roll it back.
                    self.connection.commit()
                return self.connection.execute(sql, parameters)

        @contextmanager
        def racing_db_connection():
            connection = sqlite3.connect(self.db_path, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                yield RacingConnection(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

        complete = self._endpoint(
            "/v1/cross-convo/messages/{message_id}/complete", racing_db_connection
        )
        with self.assertRaises(HTTPException) as raised:
            complete("ping-1", AcknowledgeRequest(tab_id=2))

        self.assertEqual(raised.exception.status_code, 409)
        status = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone()["status"]
        self.assertEqual(status, "queued")

    def test_completion_deletes_queue_row_but_preserves_dedup_history(self):
        self.db.execute(
            """INSERT INTO cross_convo_dedup(
                message_id, source_tab_id, target_tab_id, message, created_at
            ) VALUES ('ping-1', 1, 2, 'hello', ?)""",
            (utc_now(),),
        )
        self.db.execute(
            "UPDATE cross_convo_messages SET status='sending' WHERE message_id='ping-1'"
        )
        self.db.commit()
        complete = self._endpoint("/v1/cross-convo/messages/{message_id}/complete")
        result = complete("ping-1", AcknowledgeRequest(tab_id=2))
        self.assertEqual(result["status"], "delivered")
        self.assertIs(result["deleted"], True)

        # Direct endpoint calls bypass FastAPI response validation. Validate
        # against the generated response field to catch annotation mismatches.
        route = next(
            route for route in create_cross_convo_router(
                lambda: None, lambda: None
            ).routes
            if route.path == "/v1/cross-convo/messages/{message_id}/complete"
        )
        validated, errors = route.response_field.validate(result, {}, loc=("response",))
        self.assertFalse(errors)
        self.assertEqual(validated, result)
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone())
        # A completed ID remains as a tombstone so a retried POST cannot
        # recreate the ping after the sender loses its original response.
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM cross_convo_dedup WHERE message_id='ping-1'"
        ).fetchone())

        send = self._endpoint("/v1/cross-convo/messages")
        replay = send(PingRequest(
            source_tab_id=1,
            target_tab_id=2,
            source_profile_name="Main",
            target_profile_name="Magnus",
            message="hello",
            message_id="ping-1",
        ))
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["status"], "already_processed_or_cancelled")
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone())

    def test_queue_cleanup_preserves_sending_ping_as_uncertain(self):
        self.db.execute(
            """UPDATE cross_convo_messages
               SET status='sending', started_at=? WHERE message_id='ping-1'""",
            (utc_now(),),
        )
        self.db.execute(
            """INSERT INTO cross_convo_dedup(
                message_id, source_tab_id, target_tab_id, message, created_at
            ) VALUES ('ping-1', 1, 2, 'hello', ?)""",
            (utc_now(),),
        )
        self.db.execute(
            """INSERT INTO cross_convo_messages(
                message_id, source_tab_id, target_tab_id, target_profile_name,
                message, status, created_at, reserved_at
            ) VALUES ('ping-reserved', 3, 2, 'Main', 'reserved body', 'reserved', ?, ?)""",
            (utc_now(), utc_now()),
        )
        self.db.commit()

        clear_queue = self._endpoint("/v1/cross-convo/queue")
        result = clear_queue(tab_id=2)

        self.assertEqual(result["deleted_count"], 1)
        sending = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone()
        self.assertEqual(sending["status"], "uncertain")
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM cross_convo_dedup WHERE message_id='ping-1'"
        ).fetchone())
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='ping-reserved'"
        ).fetchone())

    def test_bridge_close_purges_inbound_and_outbound_pings_in_all_states(self):
        self.db.execute(
            """INSERT INTO cross_convo_messages(
                message_id, source_tab_id, target_tab_id, source_profile_name,
                target_profile_name, source_profile_id, target_profile_id,
                message, status, created_at
            ) VALUES ('outbound-ping', 2, 3, 'Main', 'Other', 'closing-profile',
                      'other-profile', 'outbound', 'sending', ?)""",
            (utc_now(),),
        )
        self.db.execute(
            """INSERT INTO cross_convo_dedup(
                message_id, source_tab_id, target_tab_id, source_profile_name,
                target_profile_name, source_profile_id, target_profile_id,
                message, created_at
            ) VALUES ('outbound-ping', 2, 3, 'Main', 'Other', 'closing-profile',
                      'other-profile', 'outbound', ?)""",
            (utc_now(),),
        )
        self.db.commit()

        clear_queue = self._endpoint("/v1/cross-convo/queue")
        result = clear_queue(
            tab_id=1, profile_id="closing-profile", both_directions=True
        )

        self.assertEqual(result["deleted_count"], 2)
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone())
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='outbound-ping'"
        ).fetchone())
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM cross_convo_dedup WHERE message_id='outbound-ping'"
        ).fetchone())

    def test_profile_close_preserves_completed_dedup_tombstones_after_tab_id_changes(self):
        # A completed ping has no queue row, only its dedup tombstone. The
        # browser tab ID may have changed, so cleanup must also match profile.
        self.db.execute(
            """INSERT INTO cross_convo_dedup(
                message_id, source_tab_id, target_tab_id,
                source_profile_name, target_profile_name, message, created_at
            ) VALUES ('completed-old-tab', 11, 22, 'Main', 'Magnus', 'hello', ?)""",
            (utc_now(),),
        )
        self.db.commit()

        clear_queue = self._endpoint("/v1/cross-convo/queue")
        result = clear_queue(tab_id=99, profile_name="Magnus")

        self.assertEqual(result["deleted_count"], 0)
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM cross_convo_dedup WHERE message_id='completed-old-tab'"
        ).fetchone())

        # A stale sender retry after recipient cleanup must not recreate the
        # old ping, even when the browser tab ID has changed.
        send = self._endpoint("/v1/cross-convo/messages")
        replay = send(PingRequest(
            source_tab_id=11,
            target_tab_id=22,
            source_profile_name="Main",
            target_profile_name="Magnus",
            message="hello",
            message_id="completed-old-tab",
        ))
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["status"], "already_processed_or_cancelled")
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='completed-old-tab'"
        ).fetchone())

    def test_legacy_ping_retry_backfills_stable_profile_ids(self):
        send = self._endpoint("/v1/cross-convo/messages")
        first = PingRequest(
            source_tab_id=1, target_tab_id=2,
            source_profile_name="Main", target_profile_name="Magnus",
            message="legacy retry", message_id="legacy-upgrade",
        )
        send(first)
        replay = send(PingRequest(
            source_tab_id=1, target_tab_id=2,
            source_profile_name="Main", target_profile_name="Magnus",
            source_profile_id="source-uuid", target_profile_id="target-uuid",
            message="legacy retry", message_id="legacy-upgrade",
        ))
        self.assertTrue(replay["duplicate"])
        row = self.db.execute(
            "SELECT source_profile_id, target_profile_id FROM cross_convo_dedup WHERE message_id='legacy-upgrade'"
        ).fetchone()
        self.assertEqual(row["source_profile_id"], "source-uuid")
        self.assertEqual(row["target_profile_id"], "target-uuid")

    def test_cleanup_by_profile_id_does_not_delete_same_name_profile(self):
        # Two distinct tabs may legitimately share a display name. Cleaning
        # one stable profile must not remove the other profile's queued ping.
        self.db.execute(
            """INSERT INTO cross_convo_messages(
                message_id, source_tab_id, target_tab_id, source_profile_name,
                target_profile_name, source_profile_id, target_profile_id,
                message, status, created_at
            ) VALUES ('profile-a', 11, 22, 'Main', 'ChatGPT', 'sender-a',
                      'profile-a', 'one', 'queued', ?)""",
            (utc_now(),),
        )
        self.db.execute(
            """INSERT INTO cross_convo_messages(
                message_id, source_tab_id, target_tab_id, source_profile_name,
                target_profile_name, source_profile_id, target_profile_id,
                message, status, created_at
            ) VALUES ('profile-b', 33, 44, 'Main', 'ChatGPT', 'sender-b',
                      'profile-b', 'two', 'queued', ?)""",
            (utc_now(),),
        )
        self.db.commit()

        clear_queue = self._endpoint("/v1/cross-convo/queue")
        result = clear_queue(tab_id=99, profile_name="ChatGPT", profile_id="profile-a")

        self.assertEqual(result["deleted_count"], 1)
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='profile-a'"
        ).fetchone())
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM cross_convo_messages WHERE message_id='profile-b'"
        ).fetchone())

    def test_schema_migrates_legacy_dedup_profile_columns(self):
        legacy = sqlite3.connect(":memory:")
        legacy.row_factory = sqlite3.Row
        legacy.execute(
            """CREATE TABLE cross_convo_dedup (
                message_id TEXT PRIMARY KEY,
                source_tab_id INTEGER NOT NULL,
                target_tab_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        ensure_cross_convo_schema(legacy)
        columns = {
            row["name"] for row in legacy.execute("PRAGMA table_info(cross_convo_dedup)")
        }
        self.assertTrue({
            "source_profile_name", "target_profile_name",
            "source_profile_id", "target_profile_id"
        }.issubset(columns))
        legacy.close()

    def test_schema_migrates_reserved_at_column(self):
        columns = {
            row["name"]
            for row in self.db.execute("PRAGMA table_info(cross_convo_messages)")
        }
        self.assertIn("reserved_at", columns)

    def test_sender_profile_name_is_required(self):
        with self.assertRaises(ValidationError):
            PingRequest(
                source_tab_id=1,
                target_tab_id=3,
                target_profile_name="Magnus",
                message="hello",
                message_id="missing-sender-name",
            )

    def test_sender_and_recipient_names_are_returned_in_inbox(self):
        send = self._endpoint("/v1/cross-convo/messages")
        send(
            PingRequest(
                source_tab_id=1,
                target_tab_id=3,
                source_profile_name="Main",
                target_profile_name="Magnus",
                message="hello",
                message_id="ping-with-names",
            )
        )
        inbox = self._endpoint("/v1/cross-convo/inbox")(tab_id=3, limit=10)
        item = next(row for row in inbox if row["message_id"] == "ping-with-names")
        self.assertEqual(item["source_profile_name"], "Main")
        self.assertEqual(item["target_profile_name"], "Magnus")
        self.assertEqual(item["message"], "hello")
        self.assertEqual(item["formatted_message"], "To: Magnus\nFrom: Main\n\nhello")


    def test_many_pings_are_drained_in_bounded_batches(self):
        self.db.commit()
        send = self._endpoint("/v1/cross-convo/messages")
        acknowledge = self._endpoint("/v1/cross-convo/messages/{message_id}/ack")
        inbox = self._endpoint("/v1/cross-convo/inbox")

        for index in range(12):
            send(PingRequest(
                source_tab_id=1,
                target_tab_id=2,
                source_profile_name="Main",
                target_profile_name="Magnus",
                message=f"batch message {index}",
                message_id=f"batch-{index}",
            ))

        first_batch = inbox(tab_id=2, limit=10)
        self.assertEqual(len(first_batch), 10)
        for item in first_batch:
            acknowledge(item["message_id"], AcknowledgeRequest(tab_id=2))

        second_batch = inbox(tab_id=2, limit=10)
        self.assertEqual(len(second_batch), 3)
        self.assertEqual(
            len({item["message_id"] for item in first_batch + second_batch}),
            13,
        )

    def test_concurrent_retries_with_same_id_create_only_one_ping(self):
        self.db.commit()
        send = self._endpoint("/v1/cross-convo/messages")
        request = PingRequest(
            source_tab_id=1,
            target_tab_id=2,
            source_profile_name="Main",
            target_profile_name="Magnus",
            message="same request",
            message_id="concurrent-retry",
        )
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []
        lock = threading.Lock()

        def submit():
            try:
                barrier.wait()
                result = send(request)
                with lock:
                    outcomes.append(result)
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=submit) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sum(1 for item in outcomes if item["duplicate"]), 1)
        count = self.db.execute(
            "SELECT COUNT(*) FROM cross_convo_messages WHERE message_id='concurrent-retry'"
        ).fetchone()[0]
        self.assertEqual(count, 1)


    def test_closing_sender_preserves_outbound_ping_for_recipient(self):
        send = self._endpoint("/v1/cross-convo/messages")
        send(PingRequest(
            source_tab_id=1, target_tab_id=2,
            source_profile_name="Main", target_profile_name="Magnus",
            source_profile_id="sender-profile", target_profile_id="recipient-profile",
            message="deliver after sender closes", message_id="sender-close",
        ))

        clear_queue = self._endpoint("/v1/cross-convo/queue")
        result = clear_queue(
            tab_id=1, profile_name="Main", profile_id="sender-profile"
        )

        self.assertEqual(result["deleted_count"], 0)
        row = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='sender-close'"
        ).fetchone()
        self.assertEqual(row["status"], "queued")
        inbox = self._endpoint("/v1/cross-convo/inbox")(tab_id=2, limit=10)
        self.assertIn("sender-close", {item["message_id"] for item in inbox})

    def test_reserved_ping_can_be_released_back_to_inbox(self):
        send = self._endpoint("/v1/cross-convo/messages")
        send(PingRequest(
            source_tab_id=10, target_tab_id=2,
            source_profile_name="Main", target_profile_name="Magnus",
            message="release me", message_id="release-ping",
        ))
        acknowledge = self._endpoint("/v1/cross-convo/messages/{message_id}/ack")
        acknowledge("release-ping", AcknowledgeRequest(tab_id=2))
        release = self._endpoint("/v1/cross-convo/messages/{message_id}/release")

        result = release("release-ping", AcknowledgeRequest(tab_id=2))

        self.assertEqual(result["status"], "queued")
        row = self.db.execute(
            "SELECT status, reserved_at FROM cross_convo_messages WHERE message_id='release-ping'"
        ).fetchone()
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["reserved_at"])
        inbox = self._endpoint("/v1/cross-convo/inbox")(tab_id=2, limit=10)
        self.assertIn("release-ping", {item["message_id"] for item in inbox})

    def test_sending_ping_cannot_be_released(self):
        self.db.execute(
            "UPDATE cross_convo_messages SET status='sending' WHERE message_id='ping-1'"
        )
        self.db.commit()
        release = self._endpoint("/v1/cross-convo/messages/{message_id}/release")
        with self.assertRaises(HTTPException) as raised:
            release("ping-1", AcknowledgeRequest(tab_id=2))
        self.assertEqual(raised.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
