"""Offline acceptance checks for the VPk07.1 course workflow.

All provider and FL.ru calls are replaced with deterministic local fixtures.
SQLite state is created in TemporaryDirectory and removed after each test.
"""
import hashlib
import gc
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import analyze_order
import auth
import fl_category
import order_documents
import orders_web
import storage


@contextmanager
def local_app_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), orders_web.Handler)
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def post_local(port, path, fields, ajax=False):
    body = urlencode(fields)
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if ajax:
        headers["X-Requested-With"] = "XMLHttpRequest"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheader("Location"), response.read()
    finally:
        connection.close()


class SubmissionChecks(unittest.TestCase):
    def valid_result(self):
        return {
            "intent": "new_project", "category": "Сайты", "summary": "Нужен лендинг",
            "priority": "medium", "next_action": "review_order", "confidence": "high",
            "escalate": False,
            "fields": {
                "title": "Лендинг", "goal": "Представить услугу",
                "budget": {"value": None, "note": "Не указано"},
                "deadline": {"value": None, "note": "Не указано"},
                "acceptance_criteria": [], "requirements": [], "clarifications": [],
                "missing_data": [],
            },
        }

    def profiles(self, sources):
        return {"active": "test", "profiles": {"test": {
            "name": "Тестовая рубрика", "category_url": sources[0],
            "category_urls": list(sources), "include_terms": [], "type_rules": {},
            "priorities": {}, "capabilities": [], "archived": False,
        }}}

    def create_order_db(self, db_path, profile_id="test"):
        order_url = "https://www.fl.ru/projects/12345/order-one.html"
        full_text = "Заказ: создать лендинг для презентации услуги. Бюджет не указан."
        digest = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
        db = sqlite3.connect(db_path)
        with db:
            storage.ensure_profile_orders(db)
            order_documents.ensure_documents(db)
            db.execute("INSERT INTO orders(url,title,description,imported_at) VALUES (?,?,?,?)",
                       (order_url, "Нужен лендинг", "Краткий текст", "2026-11-16T00:00:00+00:00"))
            db.execute("INSERT INTO profile_orders(profile_id,url) VALUES (?,?)", (profile_id, order_url))
            db.execute("""INSERT INTO order_documents
                (order_url,kind,filename,sha256,extracted_text,extraction_status)
                VALUES (?,'full_text','Страница заказа',?,?,'ready')""",
                       (order_url, digest, full_text))
            version_digest = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
            db.execute("""INSERT INTO order_text_versions
                (order_url,version,text,sha256,source_url)
                VALUES (?,1,?,?,?)""", (order_url, full_text, version_digest, order_url))
        db.close()
        return order_url, full_text

    def test_t01_valid_structured_result_is_accepted(self):
        result = analyze_order.validate(self.valid_result(), "Нужен лендинг")
        self.assertEqual(result["title"], "Лендинг")

    def test_t02_missing_field_invalid_enum_and_type_are_rejected(self):
        for mutate in (
            lambda d: d.pop("summary"),
            lambda d: d.update(priority="urgent"),
            lambda d: d.update(escalate="false"),
        ):
            data = self.valid_result()
            mutate(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                analyze_order.validate(data, "Нужен лендинг")

    def test_t03_low_confidence_and_missing_data_require_escalation(self):
        for mutate in (
            lambda d: d.update(confidence="low"),
            lambda d: d["fields"].update(missing_data=["Срок"]),
        ):
            data = self.valid_result()
            mutate(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                analyze_order.validate(data, "Нужен лендинг")

    def test_t04_quote_and_clarification_reference_are_checked(self):
        data = self.valid_result()
        data["fields"]["requirements"] = [{"id": "REQ-1", "description": "Нужен CRM",
                                              "status": "required", "evidence": "CRM нужна"}]
        data["fields"]["clarifications"] = [{"requirement_id": "REQ-404", "gap": "CRM",
                                                "question": "Какая CRM?"}]
        with self.assertRaises(ValueError):
            analyze_order.validate(data, "Создать лендинг")

    def test_t05_unavailable_models_return_safe_escalation_without_network(self):
        providers = [
            {"provider": "openai", "model": "test-primary", "role": "primary",
             "api_key": "fake", "base_url": "https://unused.invalid/v1"},
            {"provider": "anthropic", "model": "test-backup", "role": "backup",
             "api_key": "fake", "base_url": "https://unused.invalid"},
        ]
        with patch("auth.provider_profiles", return_value=providers), \
                patch("analyze_order._analyze_with", side_effect=RuntimeError("mocked unavailable")) as call:
            result = analyze_order.analyze_text("Нужен небольшой сайт", category="Сайты")
        self.assertEqual(call.call_count, 2)
        self.assertTrue(result["escalate"])
        self.assertEqual(result["next_action"], "human_review")
        self.assertTrue(result.get("analysis_error"))

    def test_t06_backup_model_is_used_after_primary_failure(self):
        providers = [
            {"provider": "openai", "model": "test-primary", "role": "primary",
             "api_key": "fake", "base_url": "https://unused.invalid/v1"},
            {"provider": "anthropic", "model": "test-backup", "role": "backup",
             "api_key": "fake", "base_url": "https://unused.invalid"},
        ]
        with patch("auth.provider_profiles", return_value=providers), \
                patch("analyze_order._analyze_with",
                      side_effect=[RuntimeError("mocked primary failure"), self.valid_result()]) as call:
            result = analyze_order.analyze_text("Нужен лендинг", category="Сайты")
        self.assertEqual(call.call_count, 2)
        self.assertTrue(result["fallback_used"])
        self.assertEqual(result["model_role"], "backup")
        self.assertEqual(result["model"], "test-backup")

    def test_t07_successful_analysis_writes_result_and_audit_row(self):
        source_url = "https://www.fl.ru/projects/category/saity/"
        with tempfile.TemporaryDirectory(prefix="vpk07-t07-") as tmp:
            db_path = Path(tmp) / "audit.sqlite3"
            order_url, full_text = self.create_order_db(db_path)
            expected = self.valid_result()
            with patch.object(orders_web, "DB", db_path), \
                    patch.object(orders_web, "load_profiles", return_value=self.profiles([source_url])), \
                    patch.object(orders_web, "analyze_text", return_value=expected), \
                    patch.object(orders_web, "fetch_full_page") as fetch_text, \
                    patch("auth.session_valid", return_value=True):
                with local_app_server() as port:
                    status, location, _ = post_local(port, "/analyze", {
                        "url": order_url, "profile_id": "test", "return_to": "/",
                        "source_text_version": "1",
                    })
            self.assertEqual(status, 303)
            self.assertIn("analysis_status=completed", location)
            fetch_text.assert_not_called()
            db = sqlite3.connect(db_path)
            with db:
                row = db.execute("""SELECT source_text,result_json,status,error,source_text_version
                    FROM processing_log WHERE profile_id='test' AND order_url=? ORDER BY id DESC LIMIT 1""", (order_url,)).fetchone()
                saved = db.execute("SELECT analysis_json FROM profile_analyses WHERE profile_id='test' AND order_url=?",
                                   (order_url,)).fetchone()
            db.close()
            self.assertIsNotNone(row)
            self.assertIn(full_text, row[0])
            self.assertEqual(json.loads(row[1])["summary"], "Нужен лендинг")
            self.assertEqual(row[2], "completed")
            self.assertIsNone(row[3])
            self.assertEqual(row[4], 1)
            self.assertEqual(json.loads(saved[0])["summary"], "Нужен лендинг")
            gc.collect()

    def test_t08_incomplete_material_blocks_analysis(self):
        for source, loaded, attachments in (
            ("Описание заказа", False, 0),
            ("Описание проекта...", True, 0),
            ("ТЗ во вложении", True, 0),
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                orders_web.validate_analysis_material(source, loaded, attachments)

    def test_t09_duplicate_links_across_pages_are_collapsed(self):
        one = '<a href="/projects/12345/order-one.html">Первый проект</a>'
        two = ('<a href="/projects/12345/order-one.html">Повтор</a>'
               '<a href="/projects/12346/order-two.html">Второй</a>')
        found = fl_category.parse_category_pages([
            ("https://www.fl.ru/projects/category/saity/", one),
            ("https://www.fl.ru/projects/category/saity/page-2/", two),
        ])
        self.assertEqual(len(found), 2)
        self.assertEqual(found["https://www.fl.ru/projects/12345/order-one.html"], "Первый проект")

    def test_t10_multisource_ingest_deduplicates_and_stops_at_saved_anchors(self):
        sources = [
            "https://www.fl.ru/projects/category/saity/",
            "https://www.fl.ru/projects/category/ai-iskusstvenniy-intellekt/",
        ]
        ids = {name: f"https://www.fl.ru/projects/{number}/{name}.html"
               for number, name in (("12345", "a"), ("12346", "b"), ("12347", "shared"),
                                    ("12348", "c"), ("12349", "d"))}
        scan_number = {source: 0 for source in sources}
        anchor_arguments = []

        def fetch_pages(source, stop_order_urls=None, **_kwargs):
            scan_number[source] += 1
            anchor_arguments.append((source, set(stop_order_urls or ())))
            marker = f"scan-{scan_number[source]}"
            return [(source, marker)], False

        def parse_pages(pages):
            source, marker = pages[0]
            if marker == "scan-1" and source == sources[0]:
                return {ids["a"]: "Первый", ids["shared"]: "Общий"}
            if marker == "scan-1" and source == sources[1]:
                return {ids["b"]: "Второй", ids["shared"]: "Общий"}
            if marker == "scan-2" and source == sources[0]:
                return {ids["c"]: "Новый A", ids["a"]: "Первый"}
            if marker == "scan-2" and source == sources[1]:
                return {ids["d"]: "Новый B", ids["b"]: "Второй"}
            self.fail(f"Unexpected fixture: {source} {marker}")

        with tempfile.TemporaryDirectory(prefix="vpk07-t10-") as tmp:
            db_path = Path(tmp) / "ingest.sqlite3"
            def save_fixture_text(url):
                order_documents.save_full_text(url, "Полный текст тестовой карточки.", db_path)

            with patch.object(orders_web, "DB", db_path), \
                    patch.object(orders_web, "load_profiles", return_value=self.profiles(sources)), \
                    patch.object(orders_web, "fetch_category_pages", side_effect=fetch_pages), \
                    patch.object(orders_web, "parse_category_pages", side_effect=parse_pages), \
                    patch.object(orders_web, "fetch_full_page", side_effect=save_fixture_text), \
                    patch("auth.session_valid", return_value=True):
                with local_app_server() as port:
                    first = post_local(port, "/ingest", {}, ajax=True)
                    second = post_local(port, "/ingest", {}, ajax=True)
            self.assertEqual(first[0], 200)
            self.assertEqual(json.loads(first[2])["added"], 3)
            self.assertEqual(second[0], 200)
            self.assertEqual(json.loads(second[2])["added"], 2)
            self.assertEqual(anchor_arguments[2], (sources[0], {ids["a"]}))
            self.assertEqual(anchor_arguments[3], (sources[1], {ids["b"]}))
            db = sqlite3.connect(db_path)
            with db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 5)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM profile_orders").fetchone()[0], 5)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM order_sources").fetchone()[0], 6)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM source_scan_state WHERE initial_scan_completed=1").fetchone()[0], 2)
                shared_sources = db.execute("SELECT COUNT(*) FROM order_sources WHERE order_url=?",
                                            (ids["shared"],)).fetchone()[0]
                self.assertEqual(shared_sources, 2)
            db.close()
            gc.collect()


if __name__ == "__main__":
    unittest.main(verbosity=2)
