import json
import inspect
import io
import logging
from unittest.mock import patch
import sqlite3
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path

from starlette.requests import Request

from agent_budget_guard.hosted_db import migrate
from agent_budget_guard.web import create_app


def call(app, path, method="GET", payload=None, cookies=None, csrf=None, origin="https://test"):
    route = next(r for r in app.routes if getattr(r, "path", None) == path and method in getattr(r, "methods", set()))
    body = json.dumps(payload or {}).encode()
    headers = [(b"content-type", b"application/json"), (b"host", b"test")]
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    if csrf:
        headers.append((b"x-csrf-token", csrf.encode()))
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    scope = {"type": "http", "method": method, "path": path, "headers": headers,
             "query_string": b"", "server": ("test", 80), "client": ("127.0.0.1", 1234),
             "scheme": "https", "root_path": "", "http_version": "1.1"}
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    if "request" in inspect.signature(route.endpoint).parameters:
        return route.endpoint(Request(scope, receive))
    return route.endpoint()


async def async_call(*args, **kwargs):
    result = call(*args, **kwargs)
    if hasattr(result, "__await__"):
        return await result
    return result


def response_cookies(response):
    cookies = SimpleCookie()
    for value in response.raw_headers:
        if value[0].lower() == b"set-cookie":
            cookies.load(value[1].decode())
    return {key: morsel.value for key, morsel in cookies.items()}


def response_cookie(response, name):
    cookies = SimpleCookie()
    for key, value in response.raw_headers:
        if key.lower() == b"set-cookie":
            cookies.load(value.decode())
    return cookies[name]


class HostedAuthTests(unittest.TestCase):
    def test_migrations_are_versioned_idempotent_and_leave_other_database_files_alone(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            personal = Path(temp) / "personal.sqlite"
            with sqlite3.connect(personal) as conn:
                conn.execute("CREATE TABLE usage (model TEXT)")
                conn.execute("INSERT INTO usage VALUES ('local-only')")
            migrate(db)
            migrate(db)
            with sqlite3.connect(db) as conn:
                versions = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
                usage_info = conn.execute("PRAGMA table_info(usage)").fetchall()
                unique_indexes = conn.execute("PRAGMA index_list(usage)").fetchall()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
            with sqlite3.connect(personal) as conn:
                self.assertEqual(conn.execute("SELECT model FROM usage").fetchone()[0], "local-only")
            self.assertEqual([r[0] for r in versions], list(range(1, 7)))
            self.assertIn("user_id", [row[1] for row in usage_info])
            self.assertTrue(unique_indexes)

    def test_failed_migration_rolls_back_and_preserves_legacy_local_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "legacy.sqlite"
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE usage (model TEXT, input_tokens INTEGER)")
                conn.execute("INSERT INTO usage VALUES ('local-only', 123)")
                journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            with self.assertRaises(RuntimeError):
                migrate(db)
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute("SELECT * FROM usage").fetchone(), ("local-only", 123))
                self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='users'").fetchone())
                self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='schema_migrations'").fetchone())
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], journal_mode)

    def test_signup_session_csrf_logout_and_login(self):
        import asyncio
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            app = create_app(hosted_mode=True, hosted_database=db)
            csrf_response = call(app, "/auth/csrf")
            csrf_cookie = response_cookies(csrf_response)["abg_csrf"]
            self.assertTrue(response_cookie(csrf_response, "abg_csrf")["secure"])
            self.assertFalse(response_cookie(csrf_response, "abg_csrf")["httponly"])
            no_origin = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "a@example.com", "password": "long-enough-pass"}, {"abg_csrf": csrf_cookie}, csrf_cookie, origin=None))
            cross_origin = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "a@example.com", "password": "long-enough-pass"}, {"abg_csrf": csrf_cookie}, csrf_cookie, origin="https://attacker.test"))
            malformed_origin = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "a@example.com", "password": "long-enough-pass"}, {"abg_csrf": csrf_cookie}, csrf_cookie, origin="https://test/path"))
            invalid_csrf = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "a@example.com", "password": "long-enough-pass"}, {"abg_csrf": csrf_cookie}, "wrong-token"))
            self.assertEqual((no_origin.status_code, cross_origin.status_code, malformed_origin.status_code, invalid_csrf.status_code), (403, 403, 403, 403))

            signup = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "A@example.com", "password": "long-enough-pass"}, {"abg_csrf": csrf_cookie}, csrf_cookie))
            self.assertEqual(signup.status_code, 201, signup.body)
            cookies = response_cookies(signup)
            self.assertIn("abg_session", cookies)
            self.assertIn("abg_csrf", cookies)
            self.assertNotEqual(cookies["abg_csrf"], csrf_cookie)
            session_cookie = response_cookie(signup, "abg_session")
            self.assertTrue(session_cookie["httponly"])
            self.assertTrue(session_cookie["secure"])
            self.assertEqual(session_cookie["samesite"], "lax")
            self.assertEqual(session_cookie["max-age"], str(12 * 60 * 60))
            self.assertTrue(session_cookie["expires"])
            csrf_session_cookie = response_cookie(signup, "abg_csrf")
            self.assertFalse(csrf_session_cookie["httponly"])
            self.assertEqual(csrf_session_cookie["samesite"], "lax")
            self.assertEqual(csrf_session_cookie["max-age"], str(12 * 60 * 60))
            with sqlite3.connect(db) as conn:
                stored_hash = conn.execute("SELECT password_hash FROM users").fetchone()[0]
                stored_session = conn.execute("SELECT token_hash FROM sessions").fetchone()[0]
            self.assertTrue(stored_hash.startswith("$argon2id$"))
            self.assertNotEqual(stored_session, cookies["abg_session"])
            with sqlite3.connect(db) as conn:
                all_values = " ".join(str(value) for row in conn.execute("SELECT * FROM users") for value in row)
                all_values += " " + " ".join(str(value) for row in conn.execute("SELECT * FROM sessions") for value in row)
            self.assertNotIn("long-enough-pass", all_values)
            self.assertNotIn(cookies["abg_session"], all_values)
            self.assertNotIn(cookies["abg_csrf"], all_values)

            me = call(app, "/auth/me", cookies=cookies, csrf=cookies["abg_csrf"])
            self.assertEqual(json.loads(me.body)["email"], "a@example.com")
            bad_logout = call(app, "/auth/logout", "POST", cookies=cookies, csrf="wrong-token")
            self.assertEqual(bad_logout.status_code, 403)
            logout = call(app, "/auth/logout", "POST", cookies=cookies, csrf=cookies["abg_csrf"])
            self.assertEqual(logout.status_code, 200)
            denied = call(app, "/auth/me", cookies=cookies, csrf=cookies["abg_csrf"])
            self.assertEqual(denied.status_code, 401)

            fresh = response_cookies(call(app, "/auth/csrf"))
            login = asyncio.run(async_call(app, "/auth/login", "POST", {"email": "a@example.com", "password": "long-enough-pass"}, fresh, fresh["abg_csrf"]))
            self.assertEqual(login.status_code, 200)
            expired_cookies = response_cookies(login)
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE sessions SET expires_at='2000-01-01T00:00:00+00:00'")
            expired = call(app, "/auth/me", cookies=expired_cookies, csrf=expired_cookies["abg_csrf"])
            self.assertEqual(expired.status_code, 401)
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_duplicate_signup_has_generic_response(self):
        import asyncio
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(hosted_mode=True, hosted_database=Path(temp) / "hosted.sqlite")
            csrf = response_cookies(call(app, "/auth/csrf"))["abg_csrf"]
            first = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "same@example.com", "password": "long-enough-pass"}, {"abg_csrf": csrf}, csrf))
            cookies = response_cookies(first)
            duplicate = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "same@example.com", "password": "another-long-pass"}, cookies, cookies["abg_csrf"]))
            self.assertEqual(duplicate.status_code, 400)
            self.assertEqual(json.loads(duplicate.body), {"message": "Could not create account with those details."})
            self.assertNotIn("same@example.com", duplicate.body.decode())

    def test_auth_does_not_log_password_or_session_token(self):
        import asyncio
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(hosted_mode=True, hosted_database=Path(temp) / "hosted.sqlite")
            csrf = response_cookies(call(app, "/auth/csrf"))["abg_csrf"]
            password = "private-test-password"
            log_stream = io.StringIO()
            handler = logging.StreamHandler(log_stream)
            root_logger = logging.getLogger()
            root_logger.addHandler(handler)
            try:
                signup = asyncio.run(async_call(app, "/auth/signup", "POST", {"email": "secret@example.com", "password": password}, {"abg_csrf": csrf}, csrf))
            finally:
                root_logger.removeHandler(handler)
            session_token = response_cookies(signup)["abg_session"]
            self.assertNotIn(password, log_stream.getvalue())
            self.assertNotIn(session_token, log_stream.getvalue())

    def test_login_rate_limit_triggers_and_survives_app_restart(self):
        import asyncio
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            app = create_app(hosted_mode=True, hosted_database=db)
            csrf = response_cookies(call(app, "/auth/csrf"))["abg_csrf"]
            for _ in range(5):
                response = asyncio.run(async_call(app, "/auth/login", "POST", {"email": "unknown@example.com", "password": "wrong-password"}, {"abg_csrf": csrf}, csrf))
                self.assertEqual(response.status_code, 401)
                self.assertEqual(json.loads(response.body)["message"], "Email or password is incorrect.")
            restarted = create_app(hosted_mode=True, hosted_database=db)
            limited = asyncio.run(async_call(restarted, "/auth/login", "POST", {"email": "unknown@example.com", "password": "wrong-password"}, {"abg_csrf": csrf}, csrf))
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(json.loads(limited.body)["message"], "Unable to sign in. Try again later.")

    def test_hosted_public_dashboard_is_synthetic_and_does_not_fall_through_to_local_ledger(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            local = root / "personal.sqlite"
            with sqlite3.connect(local) as conn:
                conn.execute("CREATE TABLE usage (model TEXT, input_tokens INTEGER, output_tokens INTEGER)")
                conn.execute("INSERT INTO usage VALUES ('private-model', 999, 111)")
            app = create_app(database=local, hosted_mode=True, hosted_database=root / "hosted.sqlite")
            with patch("agent_budget_guard.web.import_codex_usage") as importer:
                response = call(app, "/api/dashboard")
                sync = call(app, "/api/sync", "POST")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.body)["demo"])
            self.assertEqual(json.loads(response.body)["tokens"]["input"], 40200)
            self.assertNotIn(b"private-model", response.body)
            self.assertEqual(sync.status_code, 403)
            importer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
