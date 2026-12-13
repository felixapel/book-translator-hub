"""Regression tests for per-paragraph translation feedback.

Covers storage upsert/summary and tenant/book isolation, input validation,
and the /feedback + /feedback/summary HTTP endpoints.
"""

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("BT_AUTH_MODE", "disabled")
os.environ.setdefault("BT_ALLOW_INSECURE_AUTH", "true")

from cache import CacheStore
import feedback
import server


def _temp_db():
    tmp = tempfile.TemporaryDirectory()
    patcher = mock.patch.dict(
        os.environ, {"DB_PATH": os.path.join(tmp.name, "feedback-test.db")}
    )
    patcher.start()
    return tmp, patcher


class FeedbackStorageTests(unittest.TestCase):
    def setUp(self):
        self._tmp, self._env = _temp_db()

    def test_warm_reads_use_one_connection_and_reopen_replaced_database(self):
        feedback.get_summary("tenant", "book")
        with mock.patch.object(feedback, "_connect", wraps=feedback._connect) as connect:
            feedback.get_summary("tenant", "book")
            self.assertEqual(connect.call_count, 1)
        os.replace(os.environ["DB_PATH"], os.environ["DB_PATH"] + ".bak")
        feedback.get_summary("tenant", "book")

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_legacy_and_new_keys_converge_without_raw_text(self):
        path = os.environ["DB_PATH"]
        raw = "synthetic paragraph"
        digest = "\x1fbtf1:16a5a50b711061286b156137c329f83de93ff3ce00daebe766a864848fbec7a5"
        feedback.record_feedback("tenant", "book", raw, 1)
        feedback.record_feedback("other", "book", raw, 1)
        with sqlite3.connect(path) as db:
            keys = {row[0] for row in db.execute("SELECT para_key FROM feedback_v1")}
            self.assertIn(digest, keys)
            self.assertNotIn(raw, keys)
            self.assertEqual(len(keys), 2)
            db.execute("UPDATE feedback_v1 SET para_key=?", (raw,))
        for _ in range(2):
            store = CacheStore(path, ttl_days=3, max_entries=100)
            store.init()
            store.close()
        with sqlite3.connect(path) as db:
            self.assertEqual(keys, {row[0] for row in db.execute("SELECT para_key FROM feedback_v1")})
        with mock.patch.object(feedback, "FEEDBACK_MAX_ENTRIES", 1):
            feedback.record_feedback("tenant", "book", raw, -1)
        self.assertEqual(feedback.get_summary("tenant", "book")["score"], -1)
        self.assertEqual(feedback.get_summary("other", "book")["score"], 1)

    def test_reopening_after_legacy_writer_keeps_latest_vote(self):
        path = os.environ["DB_PATH"]
        feedback.record_feedback("tenant", "book", "sample", 1)
        with sqlite3.connect(path) as db:
            db.execute("""INSERT INTO feedback_v1 SELECT tenant_hash, book_hash,
                          'sample', -1, created_at, '2999-01-01' FROM feedback_v1""")
        store = CacheStore(path, ttl_days=3, max_entries=100)
        store.init()
        store.close()
        self.assertEqual(feedback.get_summary("tenant", "book")["score"], -1)
        self.assertEqual(feedback.get_summary("tenant", "book")["total"], 1)

    def test_record_and_summary_roundtrip(self):
        self.assertEqual(
            feedback.record_feedback("t", "b", "para-1", 1),
            {"para_key": "para-1", "rating": 1},
        )
        feedback.record_feedback("t", "b", "para-2", -1)
        self.assertEqual(
            feedback.get_summary("t", "b"),
            {"up": 1, "down": 1, "total": 2, "score": 0},
        )

    def test_rating_strings_accepted(self):
        feedback.record_feedback("t", "b", "p1", "up")
        feedback.record_feedback("t", "b", "p2", "down")
        self.assertEqual(feedback.get_summary("t", "b")["total"], 2)

    def test_revote_replaces_rating(self):
        feedback.record_feedback("t", "b", "p", 1)
        feedback.record_feedback("t", "b", "p", -1)
        self.assertEqual(
            feedback.get_summary("t", "b"),
            {"up": 0, "down": 1, "total": 1, "score": -1},
        )

    def test_empty_summary_is_zeroed(self):
        self.assertEqual(
            feedback.get_summary("t", "unrated"),
            {"up": 0, "down": 0, "total": 0, "score": 0},
        )

    def test_entries_are_scoped_per_book_and_tenant(self):
        feedback.record_feedback("t1", "book-1", "p", 1)
        self.assertEqual(
            feedback.get_summary("t1", "book-2")["total"], 0)
        self.assertEqual(
            feedback.get_summary("t2", "book-1")["total"], 0)

    def test_raw_identifiers_are_not_stored(self):
        feedback.record_feedback("tenant-secret", "book-secret", "p", 1)
        with open(os.environ["DB_PATH"], "rb") as handle:
            blob = handle.read()
        self.assertNotIn(b"tenant-secret", blob)
        self.assertNotIn(b"book-secret", blob)

    def test_reader_cannot_spread_ratings_over_unlimited_books(self):
        with mock.patch.object(feedback, "FEEDBACK_MAX_TENANT_ENTRIES", 2):
            feedback.record_feedback("t", "book-1", "p1", 1)
            feedback.record_feedback("t", "book-2", "p1", 1)
            with self.assertRaises(ValueError):
                feedback.record_feedback("t", "book-3", "p1", 1)
            # Re-voting and other readers stay allowed.
            feedback.record_feedback("t", "book-2", "p1", -1)
            feedback.record_feedback("other", "book-3", "p1", 1)
        self.assertEqual(feedback.get_summary("t", "book-3")["total"], 0)

    def test_validation_rejects_bad_input(self):
        for key, rating in [
            ("", 1),
            ("   ", 1),
            ("k" * 129, 1),
            ("has\x00control", 1),
            (123, 1),
            ("ok", 0),
            ("ok", 2),
            ("ok", "maybe"),
            ("ok", None),
        ]:
            with self.assertRaises(ValueError, msg=f"{key!r}/{rating!r}"):
                feedback.record_feedback("t", "b", key, rating)


class FeedbackEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp, self._env = _temp_db()
        self.app = server.app.test_client()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_record_and_summary_roundtrip(self):
        scope = {"book_id": "book-f", "chapter_id": "ch-1"}
        posted = self.app.post(
            "/feedback",
            json={"para_key": "abc123", "rating": 1, **scope},
        )
        self.assertEqual(posted.status_code, 200)
        self.assertEqual(
            posted.get_json()["feedback"],
            {"para_key": "abc123", "rating": 1},
        )
        summary = self.app.get(
            "/feedback/summary", query_string={"book_id": "book-f"}
        )
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(
            summary.get_json()["summary"],
            {"up": 1, "down": 0, "total": 1, "score": 1},
        )

    def test_revote_updates_summary(self):
        scope = {"book_id": "book-r", "chapter_id": "ch-1"}
        self.app.post(
            "/feedback", json={"para_key": "p", "rating": "up", **scope})
        self.app.post(
            "/feedback", json={"para_key": "p", "rating": "down", **scope})
        summary = self.app.get(
            "/feedback/summary", query_string={"book_id": "book-r"})
        self.assertEqual(
            summary.get_json()["summary"],
            {"up": 0, "down": 1, "total": 1, "score": -1},
        )

    def test_validation_errors_are_400(self):
        scope = {"book_id": "b", "chapter_id": "c"}
        cases = [
            {"rating": 1, **scope},  # missing para_key
            {"para_key": "p", **scope},  # missing rating
            {"para_key": "p", "rating": 0, **scope},
            {"para_key": "", "rating": 1, **scope},
            "not-a-dict",
        ]
        for body in cases:
            resp = self.app.post("/feedback", json=body)
            self.assertEqual(resp.status_code, 400, msg=f"{body!r}")

    def test_summary_scoped_per_book(self):
        self.app.post("/feedback", json={
            "para_key": "p", "rating": 1,
            "book_id": "book-a", "chapter_id": "c"})
        other = self.app.get(
            "/feedback/summary", query_string={"book_id": "book-b"})
        self.assertEqual(other.get_json()["summary"]["total"], 0)


if __name__ == "__main__":
    unittest.main()
