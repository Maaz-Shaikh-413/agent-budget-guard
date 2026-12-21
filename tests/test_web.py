import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from typer.testing import CliRunner
from datetime import datetime, timezone
from pathlib import Path

from agent_budget_guard.budget import set_monthly_budget
from agent_budget_guard.web import create_app
from agent_budget_guard.cli import app as cli_app


class WebDashboardTests(unittest.TestCase):
    @staticmethod
    def endpoint(app, path, method="GET"):
        route = next(
            route for route in app.routes
            if getattr(route, "path", None) == path and method in getattr(route, "methods", set())
        )
        return route.endpoint()

    def test_cli_can_start_hosted_mode_with_separate_persistent_database(self):
        with tempfile.TemporaryDirectory() as temp, patch("agent_budget_guard.cli.uvicorn.run") as server:
            hosted_db = Path(temp) / "hosted.sqlite"
            result = CliRunner().invoke(cli_app, [
                "web", "--hosted-mode", "--hosted-database", str(hosted_db),
                "--host", "127.0.0.1", "--port", "8123",
            ])
            self.assertEqual(result.exit_code, 0, result.output)
            application = server.call_args.args[0]
            self.assertTrue(application.state.hosted_mode)
            self.assertEqual(application.state.hosted_database, hosted_db)
            self.assertTrue(hosted_db.exists())

    def test_cli_rejects_hosted_mode_without_a_separate_database(self):
        with patch("agent_budget_guard.cli.uvicorn.run") as server:
            result = CliRunner().invoke(cli_app, ["web", "--hosted-mode"])
            self.assertEqual(result.exit_code, 1)
            self.assertIn("--hosted-database is required", result.output)
            server.assert_not_called()

    def test_page_has_responsive_dashboard_structure_and_refresh_controls(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            response = self.endpoint(create_app(root / "usage.sqlite", root / "config.json"), "/")

        body = response.body.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="viewport"', body)
        self.assertIn("@media(max-width:760px)", body)
        self.assertIn("@media(max-width:560px)", body)
        self.assertIn("Local usage", body)
        self.assertIn("Sync Codex usage", body)
        self.assertIn('id="refresh"', body)
        self.assertIn("Last refreshed", body)

    def test_empty_ledger_api_returns_aggregates_and_empty_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "usage.sqlite"
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE usage (model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER, event_timestamp TEXT)")
            response = self.endpoint(create_app(database, root / "config.json"), "/api/dashboard")

        data = json.loads(response.body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["tokens"], {"input": 0, "cached_input": 0, "output": 0})
        self.assertEqual(data["records"], 0)
        self.assertEqual(data["daily"], [])
        self.assertIsNone(data["budget"])
        self.assertIn("refreshed_at", data)
        self.assertNotIn("usage", data)

    def test_dashboard_api_returns_safe_aggregates_budget_and_zero_days(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, config = root / "usage.sqlite", root / "config.json"
            set_monthly_budget(100, config)
            today = datetime.now(timezone.utc).date().isoformat()
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE usage (source TEXT, event_id TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER, event_timestamp TEXT)")
                conn.execute("INSERT INTO usage VALUES ('rollout-secret', 'event-secret', 'model-secret', 80, 10, 30, ?)", (today + "T12:00:00Z",))
            response = self.endpoint(create_app(database, config), "/api/dashboard")

        body = response.body.decode()
        data = json.loads(body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["tokens"], {"input": 80, "cached_input": 30, "output": 10})
        self.assertEqual(data["budget"]["used"], 90)
        self.assertTrue(data["budget"]["warning"])
        self.assertEqual(data["daily"][-1]["date"], today)
        self.assertTrue(all(not day["input"] and not day["output"] for day in data["daily"][:-1]))
        for secret in ("rollout-secret", "event-secret", "model-secret"):
            self.assertNotIn(secret, body)

    def test_sync_calls_existing_deduplicating_importer_and_returns_refreshed_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sessions = root / "sessions"
            sessions.mkdir()
            (sessions / "rollout.jsonl").write_text(
                json.dumps({"type": "turn_context", "payload": {"model": "private-model"}}) + "\n" +
                json.dumps({"timestamp": "2026-01-01T12:00:00Z", "type": "token_usage_record", "payload": {"response_id": "secret-id", "usage": {"input_tokens": 12, "output_tokens": 3}}}) + "\n",
                encoding="utf-8",
            )
            app = create_app(root / "usage.sqlite", root / "config.json", sessions)
            first = self.endpoint(app, "/api/sync", "POST")
            second = self.endpoint(app, "/api/sync", "POST")

        first_data, second_data = json.loads(first.body), json.loads(second.body)
        self.assertTrue(first_data["ok"])
        self.assertEqual(first_data["imported"], 1)
        self.assertEqual(first_data["dashboard"]["tokens"]["output"], 3)
        self.assertEqual(second_data["imported"], 0)

    def test_demo_mode_uses_only_synthetic_data_and_blocks_import(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database, config, sessions = root / "usage.sqlite", root / "config.json", root / "sessions"
            # These paths contain recognizable private values if demo code accidentally reads them.
            sessions.mkdir()
            (sessions / "private.jsonl").write_text(
                '{"type":"token_usage_record","payload":{"response_id":"private-event",'
                '"usage":{"input_tokens":999999,"output_tokens":999999}}}\n', encoding="utf-8")
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE usage (source TEXT, event_id TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER, event_timestamp TEXT)")
                conn.execute("INSERT INTO usage VALUES ('private-source','private-id','private-model',999999,999999,0,NULL)")
            config.write_text('{"monthly_token_budget":1}', encoding="utf-8")
            app = create_app(database, config, sessions, demo=True)
            with patch("agent_budget_guard.web.import_codex_usage") as importer:
                dashboard = self.endpoint(app, "/api/dashboard")
                sync = self.endpoint(app, "/api/sync", "POST")
                page = self.endpoint(app, "/")

        body = dashboard.body.decode()
        data = json.loads(body)
        self.assertTrue(data["demo"])
        self.assertEqual(data["data_label"], "Synthetic sample usage · not real account data")
        self.assertEqual(data["tokens"]["input"], 40200)
        self.assertNotIn("private", body)
        self.assertNotIn("private-model", body)
        self.assertEqual(sync.status_code, 403)
        importer.assert_not_called()
        page_body = page.body.decode()
        self.assertIn("DEMO · synthetic usage", page_body)
        self.assertIn("Synthetic sample usage", page_body)
        self.assertNotIn('id="sync"', page_body)

    def test_demo_mode_environment_flag_is_read_at_app_creation(self):
        with patch.dict("os.environ", {"AGENT_BUDGET_GUARD_DEMO": "true"}):
            app = create_app(Path("/does/not/exist/usage.sqlite"), Path("/private/config.json"), Path("/private/sessions"))
        data = json.loads(self.endpoint(app, "/api/dashboard").body)
        self.assertTrue(data["demo"])


if __name__ == "__main__":
    unittest.main()
