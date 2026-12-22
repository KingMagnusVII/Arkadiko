"""Regression tests for cross-chat ping reservation and recovery."""

import sqlite3
import threading
import unittest
import tempfile
import os
from datetime import datetime, timedelta, timezone

from cross_convo import ensure_cross_convo_schema, utc_now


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
               SET status='queued', reserved_at=NULL
               WHERE target_tab_id=2 AND status='reserved'
                 AND reserved_at IS NOT NULL AND reserved_at < ?""",
            (cutoff,),
        )
        self.db.commit()
        row = self.db.execute(
            "SELECT status FROM cross_convo_messages WHERE message_id='ping-1'"
        ).fetchone()
        self.assertEqual(row["status"], "reserved")

    def test_stale_reservation_is_requeued_but_sending_is_not(self):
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
               SET status='queued', reserved_at=NULL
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
        self.assertEqual(statuses["ping-1"], "queued")
        self.assertEqual(statuses["ping-2"], "sending")

    def test_schema_migrates_reserved_at_column(self):
        columns = {
            row["name"]
            for row in self.db.execute("PRAGMA table_info(cross_convo_messages)")
        }
        self.assertIn("reserved_at", columns)


if __name__ == "__main__":
    unittest.main()
