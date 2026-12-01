"""HTTP account-isolation checks. Only temporary user data; no external API calls."""
import hashlib
import gc
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

import auth
import fl_category
import order_documents
import orders_web
import profiles
import storage
import tenancy


class QuietHandler(orders_web.Handler):
    def log_message(self, *args):
        pass


class AccountsChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vpk07-accounts-")
        self.env = patch.dict(os.environ, {"VPK07_DATA_DIR": self.temp.name})
        self.env.start()
        tenancy.select("legacy")
        auth.unlock_clear()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        auth.unlock_clear()
        tenancy.select("legacy")
        self.env.stop()
        gc.collect()
        self.temp.cleanup()

    def request(self, path, cookie="", fields=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Cookie": cookie}
        body = None
        if fields is not None:
            body = urlencode(fields)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            connection.request("POST" if fields is not None else "GET", path, body, headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode("utf-8", errors="replace")
        finally:
            connection.close()

    def register(self, name):
        status, headers, _ = self.request("/setup", fields={
            "username": name, "password": "test-password-123", "password_confirm": "test-password-123"})
        self.assertEqual(status, 303)
        return headers["Set-Cookie"].split(";", 1)[0]

    def seed(self, cookie, label):
        self.assertTrue(auth.session_valid(cookie))
        storage.initialize()
        config = profiles.load_profiles()
        config["profiles"]["landing"]["name"] = label
        profiles.save_profiles(config)
        url = "https://www.fl.ru/projects/12345/shared-url.html"
        fl_category.import_projects({url: label}, profile_id="landing")
        order_documents.save_full_text(url, label)
        order_documents.add_attachment(url, "brief.txt", label.encode())
        with sqlite3.connect(storage.DB) as db:
            db.execute("UPDATE orders SET description=? WHERE url=?", (label, url))
            orders_web.ensure_processing_log(db)
            db.execute("INSERT INTO processing_log(profile_id,order_url,source_text,result_json,status) VALUES (?,?,?,?,?)",
                       ("landing", url, label, json.dumps({"summary": label}), "completed"))
            db.execute("INSERT INTO profile_analyses(profile_id,order_url,analysis_json) VALUES (?,?,?)",
                       ("landing", url, json.dumps({"summary": label})))
        form = {}
        for role in ("primary", "backup"):
            form.update({f"{role}_provider": "openai", f"{role}_model": label,
                         f"{role}_base_url": "https://example.com/v1", f"{role}_api_key": label})
        auth.save_provider_settings(form)
        return Path(storage.DB)

    def test_registration_available_and_duplicate_login_rejected(self):
        cookie = self.register("alice")
        self.assertIn("Зарегистрироваться", self.request("/")[2])
        self.assertEqual(self.request("/register")[0], 200)
        self.assertIn("Зарегистрироваться", self.request("/login")[2])
        self.assertEqual(self.request("/", cookie)[0], 200)
        status, _, _ = self.request("/setup", fields={"username": "ALICE", "password": "another-password", "password_confirm": "another-password"})
        self.assertEqual(status, 400)
        self.assertTrue(auth.session_valid(cookie))
        self.assertEqual(auth.username(), "alice")

    def test_concurrent_users_keep_orders_profiles_attachments_and_keys_separate(self):
        alice, bob = self.register("alice"), self.register("bob")
        alice_db = self.seed(alice, "AlicePrivateMarker")
        bob_db = self.seed(bob, "BobPrivateMarker")
        self.assertNotEqual(alice_db, bob_db)
        def check(args):
            cookie, own, other = args
            for _ in range(4):
                status, _, body = self.request("/?landing=0", cookie)
                self.assertEqual(status, 200)
                self.assertIn(own, body)
                self.assertNotIn(other, body)
                status, headers, body = self.request("/results", cookie)
                self.assertEqual(status, 200)
                self.assertIn("no-store", headers["Cache-Control"])
                self.assertIn(own, body)
                self.assertNotIn(other, body)
                status, _, body = self.request("/settings/api", cookie)
                self.assertEqual(status, 200)
                self.assertIn(own, body)
                self.assertNotIn(other, body)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(check, [(alice, "AlicePrivateMarker", "BobPrivateMarker"), (bob, "BobPrivateMarker", "AlicePrivateMarker")]))
        for cookie, label, path in [(alice, "AlicePrivateMarker", alice_db), (bob, "BobPrivateMarker", bob_db)]:
            self.assertTrue(auth.session_valid(cookie))
            self.assertEqual(auth.provider_profiles()[0]["api_key"], label)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT description FROM orders").fetchone()[0], label)
                self.assertIn(label, db.execute("SELECT analysis_json FROM profile_analyses").fetchone()[0])
                digest = db.execute("SELECT sha256 FROM order_documents WHERE kind='attachment'").fetchone()[0]
                self.assertEqual((tenancy.data_dir() / "attachments" / digest[:2] / digest / "brief.txt").read_text(), label)
        self.assertEqual(self.request("/favorite-toggle", alice, {
            "url": "https://www.fl.ru/projects/12345/shared-url.html", "profile_id": "landing", "return_to": "/"})[0], 303)
        with sqlite3.connect(alice_db) as db:
            self.assertEqual(db.execute("SELECT is_favorite FROM profile_orders").fetchone()[0], 1)
        with sqlite3.connect(bob_db) as db:
            self.assertEqual(db.execute("SELECT is_favorite FROM profile_orders").fetchone()[0], 0)

    def test_foreign_order_and_forged_cookie_are_blocked(self):
        alice, bob = self.register("alice"), self.register("bob")
        self.seed(alice, "AliceSecret")
        self.assertEqual(self.request("/order/12345?profile_id=landing", bob)[0], 404)
        self.assertEqual(self.request("/results/export?period=all")[0], 303)
        token = alice.split("=", 1)[1]
        encoded, signature = token.split(".")
        payload = json.loads(auth._unb64(encoded))
        payload["uid"] = hashlib.sha256(b"bob").hexdigest()
        forged = auth._b64(json.dumps(payload).encode()).rstrip("=") + "." + signature
        self.assertFalse(auth.session_valid(auth.SESSION_COOKIE + "=" + forged))
        payload["uid"] = "../../other"
        forged = auth._b64(json.dumps(payload).encode()).rstrip("=") + "." + signature
        self.assertFalse(auth.session_valid(auth.SESSION_COOKIE + "=" + forged))

    def test_logout_and_wrong_password_do_not_affect_other_user(self):
        alice, bob = self.register("alice"), self.register("bob")
        self.assertEqual(self.request("/login", fields={"username": "alice", "password": "wrong"})[0], 400)
        self.assertTrue(auth.session_valid(bob))
        self.assertEqual(self.request("/logout", alice, {})[0], 303)
        self.assertFalse(auth.session_valid(alice))
        self.assertTrue(auth.session_valid(bob))
        status, headers, _ = self.request("/login", fields={"username": "alice", "password": "test-password-123"})
        self.assertEqual(status, 303)
        self.assertTrue(auth.session_valid(headers["Set-Cookie"].split(";", 1)[0]))

    def test_existing_account_keeps_legacy_database_and_credentials(self):
        cookie = self.register("original")
        self.seed(cookie, "OriginalPrivate")
        source = tenancy.data_dir()
        legacy = Path(self.temp.name)
        # Simulate the exact pre-upgrade layout without changing any real user file.
        import shutil
        for name in ("auth.json", "profiles.json", "orders.sqlite3"):
            shutil.copy2(source / name, legacy / name)
        (source / "auth.json").unlink()
        before = (legacy / "orders.sqlite3").read_bytes()
        self.register("new-user")
        status, headers, _ = self.request("/login", fields={"username": "original", "password": "test-password-123"})
        self.assertEqual(status, 303)
        self.assertTrue(auth.session_valid(headers["Set-Cookie"].split(";", 1)[0]))
        self.assertEqual(tenancy.account_id(), "legacy")
        self.assertEqual(auth.provider_profiles()[0]["api_key"], "OriginalPrivate")
        self.assertEqual(before, (legacy / "orders.sqlite3").read_bytes())


if __name__ == "__main__":
    unittest.main()
