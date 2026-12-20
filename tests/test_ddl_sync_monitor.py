import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock


MONITOR = run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "check-ddl-sync.py"))
WORKFLOW_PATH = "/workflows/ddl-sync.yml"
CREATED_AT = datetime(2026, 12, 6, 14, 17, tzinfo=timezone.utc)


class SyncMonitorTest(unittest.TestCase):
    def inspect_run(self, counts, *, warning=""):
        run = {
            "id": 42,
            "html_url": "https://github.com/example/deadlines/actions/runs/42",
            "head_sha": "0" * 40,
            "created_at": CREATED_AT.isoformat(),
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
        job = {
            "id": 43,
            "name": "sync",
            "conclusion": "success",
            "steps": [{"name": "Apply only after acceptance", "conclusion": "success"}],
        }
        responses = {
            WORKFLOW_PATH: {"state": "active"},
            WORKFLOW_PATH + "/runs?event=schedule&per_page=1": {"workflow_runs": [run]},
            "/runs/42/attempts/1/jobs": {"jobs": [job]},
        }
        actions = Mock()
        actions.data.side_effect = responses.__getitem__
        summary = json.dumps({"mode": "apply", "errors": 0, **counts})
        actions.read.return_value = f"2026-12-06T14:18:21.1234567Z {summary}\n{warning}"
        code, report = MONITOR["inspect"](actions, CREATED_AT + timedelta(minutes=35), None, 100)
        actions.read.assert_called_once_with("/jobs/43/logs")
        return code, report

    def test_old_summary_cannot_verify_blackboard_read(self):
        code, report = self.inspect_run({"create": 0, "update": 0})
        self.assertNotEqual(code, 0)
        self.assertEqual(report["status"], "blackboard_source_unverified")

    def test_source_read_with_missing_counters_is_incomplete(self):
        for counts in ({}, {"blackboard_candidates": 0}, {"blackboard_qq_writes": 0}):
            with self.subTest(counts=counts):
                code, report = self.inspect_run({"blackboard_source_read": 1, **counts})
                self.assertNotEqual(code, 0)
                self.assertEqual(report["status"], "apply_summary_incomplete")

    def test_verified_source_with_zero_writes_is_healthy(self):
        code, report = self.inspect_run({
            "blackboard_source_read": 1,
            "blackboard_candidates": 2,
            "blackboard_qq_writes": 0,
        })
        self.assertEqual((code, report["status"]), (0, "verified"))
        self.assertEqual(report["sync_counts"]["blackboard_qq_writes"], 0)

    def test_node20_warning_is_reported_for_old_summary(self):
        code, report = self.inspect_run(
            {"create": 0}, warning="2026-12-06T14:18:22Z ##[warning]Node.js 20 actions are deprecated.\n",
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(report["status"], "node20_warning")
        self.assertTrue(report["node20_warning"])


class CloudflareMonitorTest(unittest.TestCase):
    def setUp(self):
        self.actions = Mock()
        self.run = {
            "id": 8, "display_title": "DDL Cloudflare apply", "created_at": CREATED_AT.isoformat(),
            "conclusion": "success", "head_sha": "a" * 40, "html_url": "https://example.org/8",
            "status": "completed", "run_attempt": 1,
        }

    def history(self, *runs):
        self.actions.data.return_value = {"workflow_runs": runs, "total_count": len(runs)}

    def test_fallback_ignores_previews_and_manual_runs(self):
        self.history({"display_title": "DDL manual"}, {"display_title": "DDL Cloudflare preview"})
        self.assertFalse(MONITOR["skip_fallback"](self.actions, CREATED_AT))
        self.actions.data.assert_called_once_with(
            WORKFLOW_PATH + "/runs?event=workflow_dispatch&branch=main&per_page=100&page=1"
        )

    def test_fallback_only_suppressed_by_recent_success(self):
        for result, minutes, expected in [
            ("success", 89, True), ("success", 90, False), ("failure", 5, False),
            ("skipped", 1, False), ("cancelled", 5, False), (None, 10, False),
        ]:
            with self.subTest(result=result, minutes=minutes):
                self.history(dict(self.run, conclusion=result))
                self.assertEqual(MONITOR["skip_fallback"](self.actions, CREATED_AT + timedelta(minutes=minutes)), expected)

    def test_since_selects_first_apply_across_pages(self):
        self.actions.data.side_effect = [
            {"total_count": 101, "workflow_runs": [dict(self.run, created_at=(CREATED_AT + timedelta(hours=1)).isoformat())]},
            {"total_count": 101, "workflow_runs": [self.run]},
        ]
        self.assertEqual(MONITOR["cloudflare_run"](self.actions, WORKFLOW_PATH, CREATED_AT), self.run)
        self.assertIn("created=%3E%3D", self.actions.data.call_args.args[0])

    def test_cloudflare_monitor_validates_apply_log_and_age(self):
        for minutes, status in [(99, "verified"), (101, "scheduled_run_overdue")]:
            self.actions.data.side_effect = [
                {"state": "active"},
                {"total_count": 2, "workflow_runs": [{"display_title": "DDL manual"}, self.run]},
                {"jobs": [{"name": "sync", "id": 9, "conclusion": "success",
                           "steps": [{"name": "Apply only after acceptance", "conclusion": "success"}]}]},
            ]
            self.actions.read.return_value = json.dumps({
                "mode": "apply", "errors": 0, "blackboard_source_read": 1,
                "blackboard_candidates": 4, "blackboard_qq_writes": 0,
            })
            code, report = MONITOR["inspect"](self.actions, CREATED_AT + timedelta(minutes=minutes), None, 100, True)
            self.assertEqual((code, report["status"]), (int(minutes > 100), status))

    def test_missing_cloudflare_run_does_not_pass_on_native_success(self):
        self.actions.data.side_effect = [{"state": "active"}, {"total_count": 0, "workflow_runs": []}]
        self.assertEqual(MONITOR["inspect"](self.actions, CREATED_AT, None, 100, True),
                         (1, {"status": "no_cloudflare_run"}))
