"""Regression checks for journal backfill after a completed analysis."""
import sqlite3
import unittest

from orders_web import ensure_processing_log


class ProcessingLogBackfillTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE orders (url TEXT PRIMARY KEY, title TEXT, description TEXT)")
        self.db.execute("CREATE TABLE profile_analyses (profile_id TEXT, order_url TEXT, analysis_json TEXT, updated_at TEXT)")
        self.db.execute("CREATE TABLE order_documents (order_url TEXT, kind TEXT, extracted_text TEXT)")
        self.db.execute("INSERT INTO orders VALUES ('order-1', 'Title', 'Brief')")
        self.db.execute("INSERT INTO profile_analyses VALUES ('sites', 'order-1', '{\"summary\":\"ok\"}', '2026-12-02 00:00:00')")

    def tearDown(self):
        self.db.close()

    def test_completed_attempt_is_not_backfilled_as_second_result(self):
        ensure_processing_log(self.db)
        self.db.execute("DELETE FROM processing_log")
        self.db.execute("INSERT INTO processing_log(profile_id,order_url,source_text,result_json,status) VALUES ('sites','order-1','Brief','{\"summary\":\"ok\"}','completed')")
        ensure_processing_log(self.db)
        self.assertEqual(self.db.execute("SELECT status FROM processing_log").fetchall(), [('completed',)])

    def test_legacy_result_is_backfilled_once(self):
        ensure_processing_log(self.db)
        ensure_processing_log(self.db)
        self.assertEqual(self.db.execute("SELECT status FROM processing_log").fetchall(), [('saved_result',)])


if __name__ == "__main__":
    unittest.main()
