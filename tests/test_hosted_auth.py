import json
import inspect
import io
import logging
from unittest.mock import patch
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path

from starlette.requests import Request

from agent_budget_guard.hosted_db import migrate
from agent_budget_guard.web import create_app


def call(app, path, method="GET", payload=None, cookies=None, csrf=None, origin="https://test",
         query="", extra_headers=None):
    route = next(r for r in app.routes if getattr(r, "path", None) == path and method in getattr(r, "methods", set()))
    body = json.dumps(payload or {}).encode()
    headers = [(b"content-type", b"application/json"), (b"host", b"test")]
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    if csrf:
        headers.append((b"x-csrf-token", csrf.encode()))
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    for key, value in (extra_headers or {}).items():
        headers.append((key.lower().encode(), str(value).encode()))
    scope = {"type": "http", "method": method, "path": path, "headers": headers,
             "query_string": query.encode(), "server": ("test", 80), "client": ("127.0.0.1", 1234),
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
    @staticmethod
    def signup(app, email):
        import asyncio
        csrf = response_cookies(call(app, "/auth/csrf"))["abg_csrf"]
        response = asyncio.run(async_call(
            app, "/auth/signup", "POST", {"email": email, "password": "long-enough-pass"},
            {"abg_csrf": csrf}, csrf,
        ))
        if response.status_code != 201:
            raise AssertionError(response.body)
        return response_cookies(response)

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
            self.assertEqual([r[0] for r in versions], list(range(1, 10)))
            self.assertIn("user_id", [row[1] for row in usage_info])
            self.assertTrue(unique_indexes)


    def test_hosted_monthly_budget_is_user_scoped_and_reflected_in_dashboard(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            app = create_app(hosted_mode=True, hosted_database=db)
            owner = self.signup(app, "budget-owner@example.com")
            other = self.signup(app, "other-owner@example.com")
            csrf = owner["abg_csrf"]
            import asyncio
            saved = asyncio.run(async_call(app, "/api/me/budget", "PUT", {"monthly_tokens": 1000}, owner, csrf))
            self.assertEqual(saved.status_code, 200, saved.body)
            summary = json.loads(call(app, "/api/me/dashboard", cookies=owner).body)
            self.assertEqual(summary["budget"]["budget"], 1000)
            self.assertEqual(summary["budget"]["used"], 0)
            with sqlite3.connect(db) as conn:
                conn.execute("INSERT INTO usage(user_id, source, event_id, model, input_tokens, output_tokens, cached_input_tokens, event_timestamp) VALUES (1, 'test', 'budget-event', 'model', 800, 0, 0, ?)", (datetime.now(timezone.utc).date().isoformat() + "T12:00:00Z",))
            warning = json.loads(call(app, "/api/me/dashboard", cookies=owner).body)["budget"]
            self.assertTrue(warning["warning"])
            self.assertEqual(warning["percentage"], 80.0)
            exceeded_save = asyncio.run(async_call(app, "/api/me/budget", "PUT", {"monthly_tokens": 700}, owner, csrf))
            self.assertEqual(exceeded_save.status_code, 200)
            self.assertTrue(json.loads(call(app, "/api/me/dashboard", cookies=owner).body)["budget"]["exceeded"])
            other_summary = json.loads(call(app, "/api/me/dashboard", cookies=other).body)
            self.assertIsNone(other_summary["budget"])
            invalid = asyncio.run(async_call(app, "/api/me/budget", "PUT", {"monthly_tokens": True}, owner, csrf))
            self.assertEqual(invalid.status_code, 400)
            no_csrf = asyncio.run(async_call(app, "/api/me/budget", "PUT", {"monthly_tokens": 100}, owner))
            self.assertEqual(no_csrf.status_code, 403)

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

    def test_hosted_landing_auth_pages_and_sync_token_workflow(self):
        import asyncio
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(hosted_mode=True, hosted_database=Path(temp) / "hosted.sqlite")
            home = call(app, "/")
            login_page = call(app, "/login")
            signup_page = call(app, "/signup")
            self.assertEqual(home.status_code, 200)
            self.assertIn(b"Create account", home.body)
            self.assertIn(b"Sign in", home.body)
            self.assertIn(b"Welcome back", login_page.body)
            self.assertIn(b"Create your account", signup_page.body)
            cookies = self.signup(app, "sync@example.com")
            csrf = cookies["abg_csrf"]
            created = asyncio.run(async_call(app, "/api/me/sync-token", "POST", {}, cookies, csrf))
            self.assertEqual(created.status_code, 200, created.body)
            token = json.loads(created.body)["token"]
            self.assertTrue(token.startswith("abg_"))
            denied = asyncio.run(async_call(app, "/api/cloud-sync", "POST", {}, extra_headers={"Authorization": "Bearer wrong"}))
            self.assertEqual(denied.status_code, 401)
            bundle = {"format": "agent-budget-guard-usage", "version": 1, "records": [
                {"event_id": "sync-event-1", "timestamp": "2026-12-17T10:00:00Z", "model": "codex-test",
                 "input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 25}
            ]}
            synced = asyncio.run(async_call(app, "/api/cloud-sync", "POST", bundle,
                extra_headers={"Authorization": "Bearer " + token}))
            self.assertEqual(synced.status_code, 200, synced.body)
            self.assertEqual(json.loads(synced.body)["imported"], 1)
            with sqlite3.connect(Path(temp) / "hosted.sqlite") as conn:
                stored = conn.execute("SELECT token_hash FROM api_tokens").fetchone()[0]
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0], 1)
            from agent_budget_guard.hosted_auth import token_hash
            self.assertEqual(stored, token_hash(token))
            self.assertNotEqual(stored, token)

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
            with patch("agent_budget_guard.web.import_codex_usage") as importer, \
                    patch("agent_budget_guard.web._dashboard_data", side_effect=AssertionError("local ledger read")), \
                    patch("agent_budget_guard.web.load_user_usage_summary", side_effect=AssertionError("private data read")):
                response = call(app, "/api/dashboard")
                sync = call(app, "/api/sync", "POST")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.body)["demo"])
            self.assertEqual(json.loads(response.body)["tokens"]["input"], 40200)
            self.assertNotIn(b"private-model", response.body)
            self.assertEqual(sync.status_code, 403)
            importer.assert_not_called()

    def test_private_dashboard_exposes_usage_import_and_monthly_budget_controls(self):
        with tempfile.TemporaryDirectory() as temp:
            app = create_app(hosted_mode=True, hosted_database=Path(temp) / "hosted.sqlite")
            cookies = self.signup(app, "dashboard-controls@example.com")
            page = call(app, "/dashboard", cookies=cookies)
            body = page.body.decode()
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="usage-file"', body)
            self.assertIn('id="import-usage"', body)
            self.assertIn('id="monthly-budget"', body)
            self.assertIn('/api/me/budget', body)
            self.assertIn('/api/me/usage/import', body)

    def test_private_dashboard_and_api_isolate_two_users_and_ignore_supplied_user_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "hosted.sqlite"
            app = create_app(database=root / "personal.sqlite", hosted_mode=True, hosted_database=db)
            first_cookies = self.signup(app, "first@example.com")
            second_cookies = self.signup(app, "second@example.com")
            today = datetime.now(timezone.utc).date()
            with sqlite3.connect(db) as conn:
                users = dict(conn.execute("SELECT email, id FROM users"))
                conn.executemany(
                    "INSERT INTO usage(user_id, source, event_id, model, input_tokens, output_tokens, cached_input_tokens, event_timestamp) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (users["first@example.com"], "local-export", "a1", "model-a", 100, 10, 30, today.isoformat() + "T10:00:00Z"),
                        (users["first@example.com"], "local-export", "a2", "model-a", 50, 8, 5, (today - timedelta(days=1)).isoformat() + "T10:00:00Z"),
                        (users["first@example.com"], "local-export", "a3", "model-a", 15, 2, 0, None),
                        (users["second@example.com"], "local-export", "b1", "model-b", 10000, 2000, 5000, today.isoformat() + "T11:00:00Z"),
                    ],
                )

            first = call(app, "/api/me/dashboard", cookies=first_cookies)
            second = call(app, "/api/me/dashboard", cookies=second_cookies)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers.get("cache-control"), "no-store")
            self.assertEqual(json.loads(first.body)["records"], 3)
            self.assertEqual(json.loads(first.body)["tokens"], {"input": 165, "cached_input": 35, "output": 20})
            self.assertEqual(json.loads(second.body)["records"], 1)
            self.assertEqual(json.loads(second.body)["tokens"], {"input": 10000, "cached_input": 5000, "output": 2000})
            self.assertNotIn(b"model-b", first.body)
            self.assertNotIn(b"model-a", second.body)

            spoofed = call(
                app, "/api/me/dashboard", cookies=first_cookies,
                payload={"user_id": users["second@example.com"]},
                query=f"user_id={users['second@example.com']}",
                extra_headers={"X-User-Id": users["second@example.com"]},
            )
            self.assertEqual(json.loads(spoofed.body)["tokens"], {"input": 165, "cached_input": 35, "output": 20})

            unauthorized_api = call(
                app, "/api/me/dashboard", query=f"user_id={users['second@example.com']}",
                extra_headers={"X-User-Id": users["second@example.com"]},
            )
            unauthorized_page = call(app, "/dashboard")
            self.assertEqual(unauthorized_api.status_code, 401)
            self.assertEqual(unauthorized_page.status_code, 303)
            self.assertEqual(unauthorized_page.headers.get("location"), "/login?next=/dashboard")

            private_page = call(app, "/dashboard", cookies=first_cookies)
            self.assertEqual(private_page.status_code, 200)
            self.assertIn("Private usage", private_page.body.decode())
            self.assertIn("/api/me/dashboard", private_page.body.decode())
            self.assertIn('id="logout"', private_page.body.decode())
            self.assertNotIn('id="sync"', private_page.body.decode())
            self.assertNotIn("local session usage", private_page.body.decode())


if __name__ == "__main__":
    unittest.main()
