import asyncio
import inspect
import json
import os
import sqlite3
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path

from starlette.requests import Request
from typer.testing import CliRunner

from agent_budget_guard.cli import app
from agent_budget_guard.hosted_db import connect
from agent_budget_guard.usage_bundle import BUNDLE_FORMAT, BUNDLE_VERSION, MAX_BUNDLE_BYTES
from agent_budget_guard.web import create_app


def endpoint_call(app, path, method="GET", body=b"", cookies=None, csrf=None,
                  origin="https://test", query="", headers=None, content_type="application/json"):
    route = next(r for r in app.routes if getattr(r, "path", None) == path and method in getattr(r, "methods", set()))
    raw_headers = [(b"host", b"test"), (b"content-type", content_type.encode())]
    if cookies:
        raw_headers.append((b"cookie", "; ".join(f"{key}={value}" for key, value in cookies.items()).encode()))
    if csrf:
        raw_headers.append((b"x-csrf-token", csrf.encode()))
    if origin is not None:
        raw_headers.append((b"origin", origin.encode()))
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode(), str(value).encode()))
    scope = {"type": "http", "method": method, "path": path, "headers": raw_headers,
             "query_string": query.encode(), "server": ("test", 443), "client": ("127.0.0.1", 1234),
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


async def invoke(*args, **kwargs):
    result = endpoint_call(*args, **kwargs)
    if hasattr(result, "__await__"):
        return await result
    return result


def cookie_values(response):
    parsed = SimpleCookie()
    for key, value in response.raw_headers:
        if key.lower() == b"set-cookie":
            parsed.load(value.decode())
    return {name: item.value for name, item in parsed.items()}


class UsageBundleTests(unittest.TestCase):
    def make_bundle(self, records=None, **extra):
        bundle = {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
                  "records": records if records is not None else [self.record()]}
        bundle.update(extra)
        return json.dumps(bundle, separators=(",", ":")).encode()

    @staticmethod
    def record(event_id="event-a", timestamp="2026-03-02T10:00:00+05:30", **overrides):
        record = {"event_id": event_id, "timestamp": timestamp, "model": "sample-model",
                  "input_tokens": 120, "cached_input_tokens": 40, "output_tokens": 25}
        record.update(overrides)
        return record

    def signup(self, application, email):
        csrf_response = endpoint_call(application, "/auth/csrf")
        csrf_cookie = cookie_values(csrf_response)["abg_csrf"]
        result = asyncio.run(invoke(
            application, "/auth/signup", "POST",
            json.dumps({"email": email, "password": "long-enough-pass"}).encode(),
            {"abg_csrf": csrf_cookie}, csrf_cookie,
        ))
        self.assertEqual(result.status_code, 201, result.body)
        return cookie_values(result)

    def import_bundle(self, application, body, cookies=None, csrf=None, **kwargs):
        return asyncio.run(invoke(application, "/api/me/usage/import", "POST", body,
                                  cookies=cookies, csrf=csrf, **kwargs))

    def test_cli_exports_only_normalized_token_fields_without_local_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "private-local.sqlite"
            output = root / "bundle.json"
            secret_path = "/Users/example/.codex/sessions/private-rollout.jsonl"
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE usage (source TEXT, event_id TEXT, model TEXT, input_tokens INTEGER, "
                             "output_tokens INTEGER, cached_input_tokens INTEGER, event_timestamp TEXT, prompt TEXT, response TEXT)")
                conn.execute("INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (secret_path, "response-id", "  model-x  ", 100, 12, 25,
                              "2026-03-02T10:00:00+05:30", "private prompt marker", "private response marker"))
            result = CliRunner().invoke(app, ["export-bundle", "--database", str(database), "--output", str(output)])
            self.assertEqual(result.exit_code, 0, result.output)
            raw = output.read_text(encoding="utf-8")
            exported = json.loads(raw)
            self.assertEqual(set(exported), {"format", "version", "records"})
            record = exported["records"][0]
            self.assertEqual(set(record), {"event_id", "timestamp", "model", "input_tokens", "cached_input_tokens", "output_tokens"})
            self.assertEqual(record["model"], "model-x")
            self.assertEqual(record["timestamp"], "2026-03-02T04:30:00Z")
            self.assertEqual(record["input_tokens"] + record["output_tokens"], 112)
            self.assertRegex(record["event_id"], r"^[0-9a-f]{64}$")
            for private_value in (secret_path, "private prompt marker", "private response marker", str(database)):
                self.assertNotIn(private_value, raw)
            self.assertEqual(os.stat(output).st_mode & 0o777, 0o600)

    def test_import_requires_auth_and_csrf_and_uses_session_identity_not_request_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            application = create_app(hosted_mode=True, hosted_database=db)
            user_a = self.signup(application, "a@example.com")
            user_b = self.signup(application, "b@example.com")
            with connect(db) as conn:
                ids = dict(conn.execute("SELECT email, id FROM users"))
                conn.execute("INSERT INTO usage(user_id, source, event_id, model, input_tokens, output_tokens, cached_input_tokens) "
                             "VALUES (?, 'existing', 'b-existing', 'model-b', 900, 90, 100)",
                             (ids["b@example.com"],))

            unauthenticated = self.import_bundle(application, self.make_bundle(), query="user_id=2", headers={"X-User-Id": 2})
            self.assertEqual(unauthenticated.status_code, 401)
            invalid_csrf = self.import_bundle(application, self.make_bundle(), user_a, "wrong-csrf")
            self.assertEqual(invalid_csrf.status_code, 403)
            cross_origin = self.import_bundle(application, self.make_bundle(), user_a, user_a["abg_csrf"], origin="https://attacker.test")
            self.assertEqual(cross_origin.status_code, 403)

            body = self.make_bundle()
            imported = self.import_bundle(
                application, body, user_a, user_a["abg_csrf"],
                query=f"user_id={ids['b@example.com']}", headers={"X-User-Id": ids["b@example.com"]},
            )
            self.assertEqual(imported.status_code, 200, imported.body)
            self.assertEqual(json.loads(imported.body), {"ok": True, "imported": 1, "skipped": 0, "rejected": 0})
            with connect(db) as conn:
                owners = conn.execute("SELECT user_id, event_id FROM usage ORDER BY user_id").fetchall()
                self.assertEqual(len(owners), 2)
                self.assertEqual(owners[0][0], ids["a@example.com"])
                self.assertEqual(owners[1][0], ids["b@example.com"])

            with_user_id = self.make_bundle(**{"user_id": ids["b@example.com"]})
            rejected = self.import_bundle(application, with_user_id, user_a, user_a["abg_csrf"])
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(json.loads(rejected.body)["rejected"], 1)

    def test_duplicate_import_is_idempotent_and_dashboard_totals_update(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            application = create_app(hosted_mode=True, hosted_database=db)
            cookies = self.signup(application, "owner@example.com")
            bundle = self.make_bundle([self.record("same-id"), self.record("second-id", input_tokens=10, cached_input_tokens=0, output_tokens=5)])
            first = self.import_bundle(application, bundle, cookies, cookies["abg_csrf"])
            second = self.import_bundle(application, bundle, cookies, cookies["abg_csrf"])
            self.assertEqual(json.loads(first.body), {"ok": True, "imported": 2, "skipped": 0, "rejected": 0})
            self.assertEqual(json.loads(second.body), {"ok": True, "imported": 0, "skipped": 2, "rejected": 0})
            dashboard = endpoint_call(application, "/api/me/dashboard", cookies=cookies)
            self.assertEqual(json.loads(dashboard.body)["records"], 2)
            self.assertEqual(json.loads(dashboard.body)["tokens"], {"input": 130, "cached_input": 40, "output": 30})

    def test_user_b_forged_user_ids_cannot_read_or_import_into_user_a(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            application = create_app(hosted_mode=True, hosted_database=db)
            cookies_a = self.signup(application, "owner-a@example.com")
            cookies_b = self.signup(application, "owner-b@example.com")
            with connect(db) as conn:
                ids = dict(conn.execute("SELECT email, id FROM users"))
                conn.execute(
                    "INSERT INTO usage(user_id, source, event_id, model, input_tokens, output_tokens, cached_input_tokens) "
                    "VALUES (?, 'existing', 'private-a', 'model-a', 700, 70, 100)",
                    (ids["owner-a@example.com"],),
                )

            # B supplies A's ID in both a query parameter and a header. The
            # importer must still attach the record to B's validated session.
            imported = self.import_bundle(
                application,
                self.make_bundle([self.record("private-b", input_tokens=11, cached_input_tokens=1, output_tokens=2)]),
                cookies_b,
                cookies_b["abg_csrf"],
                query=f"user_id={ids['owner-a@example.com']}",
                headers={"X-User-Id": ids["owner-a@example.com"]},
            )
            self.assertEqual(imported.status_code, 200, imported.body)
            self.assertEqual(json.loads(imported.body)["imported"], 1)

            # The same forged identity on a read request still returns B's
            # own summary, while A's original totals and row remain unchanged.
            dashboard_b = endpoint_call(
                application,
                "/api/me/dashboard",
                cookies=cookies_b,
                query=f"user_id={ids['owner-a@example.com']}",
                headers={"X-User-Id": ids["owner-a@example.com"]},
            )
            dashboard_a = endpoint_call(application, "/api/me/dashboard", cookies=cookies_a)
            self.assertEqual(dashboard_b.status_code, 200)
            self.assertEqual(json.loads(dashboard_b.body)["tokens"],
                             {"input": 11, "cached_input": 1, "output": 2})
            self.assertEqual(json.loads(dashboard_a.body)["tokens"],
                             {"input": 700, "cached_input": 100, "output": 70})

            # A forged user_id in the JSON bundle is rejected and cannot
            # mutate A's account, even when B sends the request.
            forged_bundle = self.make_bundle(
                [self.record("forged-owner", input_tokens=999, cached_input_tokens=0, output_tokens=999)],
                user_id=ids["owner-a@example.com"],
            )
            rejected = self.import_bundle(application, forged_bundle, cookies_b, cookies_b["abg_csrf"])
            self.assertEqual(rejected.status_code, 400)
            with connect(db) as conn:
                rows = conn.execute("SELECT user_id, event_id FROM usage ORDER BY user_id, event_id").fetchall()
            self.assertEqual([(row[0], row[1]) for row in rows], [
                (ids["owner-a@example.com"], "private-a"),
                (ids["owner-b@example.com"], "private-b"),
            ])

    def test_invalid_bundle_records_are_rejected_atomically(self):
        invalid_cases = [
            self.make_bundle(**{"version": 2}),
            self.make_bundle([self.record(input_tokens=-1)]),
            self.make_bundle([self.record(timestamp="2026-03-02T10:00:00")]),
            self.make_bundle([self.record(timestamp="not-a-timestamp")]),
            self.make_bundle([self.record(model="m" * 201)]),
            self.make_bundle([self.record(event_id="bad id")]),
            self.make_bundle([dict(self.record(), user_id=123)]),
            b"not-json",
        ]
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            application = create_app(hosted_mode=True, hosted_database=db)
            cookies = self.signup(application, "owner@example.com")
            for body in invalid_cases:
                response = self.import_bundle(application, body, cookies, cookies["abg_csrf"])
                self.assertEqual(response.status_code, 400, body)
                result = json.loads(response.body)
                self.assertEqual(result["imported"], 0)
                self.assertGreaterEqual(result["rejected"], 1)
            with connect(db) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0], 0)

    def test_oversized_bundle_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            application = create_app(hosted_mode=True, hosted_database=Path(temp) / "hosted.sqlite")
            cookies = self.signup(application, "owner@example.com")
            response = self.import_bundle(application, b" " * (MAX_BUNDLE_BYTES + 1), cookies, cookies["abg_csrf"])
            self.assertEqual(response.status_code, 413)
            self.assertEqual(json.loads(response.body)["rejected"], 1)

    def test_record_limit_and_non_json_content_type_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            application = create_app(hosted_mode=True, hosted_database=Path(temp) / "hosted.sqlite")
            cookies = self.signup(application, "owner@example.com")
            records = [self.record("e" + str(index)) for index in range(10001)]
            too_many = self.import_bundle(application, self.make_bundle(records), cookies, cookies["abg_csrf"])
            self.assertEqual(too_many.status_code, 413)
            self.assertEqual(json.loads(too_many.body)["imported"], 0)
            not_json = asyncio.run(invoke(
                application, "/api/me/usage/import", "POST", b"<form/>", cookies, cookies["abg_csrf"],
                content_type="application/x-www-form-urlencoded",
            ))
            self.assertEqual(not_json.status_code, 415)
            with connect(Path(temp) / "hosted.sqlite") as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0], 0)

    def test_failed_database_import_rolls_back_all_prior_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "hosted.sqlite"
            application = create_app(hosted_mode=True, hosted_database=db)
            cookies = self.signup(application, "owner@example.com")
            with connect(db) as conn:
                conn.execute("""CREATE TRIGGER reject_second BEFORE INSERT ON usage
                    WHEN NEW.event_id = 'second'
                    BEGIN SELECT RAISE(ABORT, 'test import failure'); END""")
            bundle = self.make_bundle([self.record("first"), self.record("second")])
            response = self.import_bundle(application, bundle, cookies, cookies["abg_csrf"])
            self.assertEqual(response.status_code, 500)
            self.assertEqual(json.loads(response.body)["imported"], 0)
            with connect(db) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
