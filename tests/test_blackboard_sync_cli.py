import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from ddl_assistant.__main__ import main
from ddl_assistant.calendar_sink import identity
from ddl_assistant.model import Candidate
from tests.test_qq_handshake_gateway import appointment, multistatus, row


CONFIG = Path(__file__).resolve().parents[1] / "config" / "semester.example.toml"
QQ_ENV = {"CALDAV_COLLECTION_URL": "https://dav.qq.com/calendar/sample/",
          "CALDAV_USERNAME": "student@example.invalid", "CALDAV_APP_PASSWORD": "sample-credential",
          "DDL_DEDICATED_CALENDAR_CONFIRMED": "1", "DDL_BLACKBOARD_VERIFIED": "1"}


class BlackboardSyncCliTests(unittest.TestCase):
    def test_missing_configured_feed_is_reported_even_with_initialized_state(self):
        qq = Mock(path="/calendar/sample/")
        with TemporaryDirectory() as folder:
            state_path = Path(folder) / "state.json"
            args = ["--config", str(CONFIG), "--blackboard-sync-state", str(state_path), "--check-calendar", "--apply"]
            with (patch.dict("os.environ", QQ_ENV, clear=True),
                  patch("ddl_assistant.__main__.qq_sink", return_value=qq),
                  patch("ddl_assistant.blackboard_sync_state.FileSyncState.snapshot", return_value={}),
                  redirect_stdout(StringIO()) as output):
                self.assertEqual(main(args), 1)
            result = json.loads(output.getvalue())
            self.assertEqual((result["blackboard_source_missing"], result["errors"]), (1, 1))
            self.assertFalse(qq.method_calls)

    def test_enabled_blackboard_is_reported_missing_when_another_source_runs(self):
        args = ["--config", str(CONFIG), "--blackboard-sync-state", "unused.json", "--check-calendar",
                "--eml", str(CONFIG.parent.parent / "examples" / "exam.eml"), "--apply"]
        with (patch.dict("os.environ", QQ_ENV, clear=True),
              patch("ddl_assistant.__main__.qq_sink", return_value=Mock(path="/calendar/sample/")),
              patch("ddl_assistant.blackboard_sync_state.FileSyncState.snapshot", return_value={}),
              patch("ddl_assistant.__main__.combine_mail", return_value=[]),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(main(args), 1)
        self.assertEqual(json.loads(output.getvalue())["blackboard_source_missing"], 1)

    def test_restart_after_partial_bootstrap_and_cancel_does_not_publish_an_old_deadline(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            config, feed, state = (root / name for name in ("term.toml", "feed.ics", "state.json"))
            config.write_text(CONFIG.read_text(encoding="utf-8").replace("2027", "2099"), encoding="utf-8")
            qq_path = "/calendar/sample/"
            saved = {}
            puts = []

            def transport(method, resource, headers, body=None):
                if method == "PROPFIND":
                    return 207, {}, multistatus(row(qq_path), *(row(qq_path + name) for name in saved))
                if method == "REPORT":
                    href = ElementTree.fromstring(body).findtext("{DAV:}href")
                    event = saved.get(href.removeprefix(qq_path))
                    return 207, {}, appointment(href, event) if event else multistatus(row(href, status=404))
                self.assertEqual(method, "PUT")
                self.assertEqual(headers, {"If-Match": '"qq-tag"'} if resource in saved else {"If-None-Match": "*"})
                puts.append(resource)
                saved[resource] = b"\r\n".join(line for line in body.split(b"\r\n")
                                              if not line.startswith(b"X-SUSTECH-SOURCE-AT:"))
                return 204, {}, b""

            def run(revision, deadline, *options):
                detail = f"DTSTART:209904{deadline:02}T155900Z" if deadline else "STATUS:CANCELLED"
                feed.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
                                "UID:_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10\n"
                                f"SUMMARY:Lab\nLAST-MODIFIED:209903{revision:02}T120000Z\n{detail}\n"
                                "END:VEVENT\nEND:VCALENDAR", encoding="utf-8")
                with redirect_stdout(StringIO()) as output:
                    args = ["--config", str(config), "--blackboard-file", str(feed), "--check-calendar",
                            "--blackboard-sync-state", str(state), "--sync-blackboard-reschedules", *options]
                    self.assertEqual(main(args), 0)
                return json.loads(output.getvalue())

            with (patch.dict("os.environ", QQ_ENV, clear=True),
                  patch("ddl_assistant.calendar_sink.transport", return_value=transport)):
                self.assertEqual(run(4, 20, "--initialize-blackboard-sync-state")["creation_confirmed"], 0)
                self.assertEqual(run(3, 7, "--apply")["create"], 0)
                self.assertEqual(run(4, 20)["create"], 1)
                self.assertEqual(puts, [])
                self.assertEqual(run(4, 20, "--apply")["creation_confirmed"], 1)
                self.assertEqual(run(5, 20, "--apply")["advance"], 1)
                self.assertEqual(run(7, None, "--apply")["errors"], 0)
                self.assertEqual(run(6, 10, "--apply")["update"], 0)
                self.assertEqual(len(puts), 1)
                self.assertEqual(run(8, 22, "--apply")["update"], 1)
                self.assertEqual(puts, [puts[0], puts[0]])
                self.assertIn(b"DTSTART:20990422T155900Z", saved[puts[0]])

    def test_existing_only_write_without_state_stops_before_contacting_qq(self):
        args = ["--config", str(CONFIG), "--blackboard-file", "unused.ics",
                "--check-calendar", "--existing-blackboard-only", "--apply"]
        with (patch.dict("os.environ", QQ_ENV, clear=True),
              patch("ddl_assistant.__main__.qq_sink") as qq, redirect_stderr(StringIO()) as error):
            self.assertEqual(main(args), 2)
        qq.assert_not_called()
        self.assertIn("sync state", error.getvalue())

    def test_blackboard_apply_requires_state_before_opening_qq(self):
        args = ["--config", str(CONFIG), "--blackboard-file", "unused.ics", "--apply"]
        with patch.dict("os.environ", {}, clear=True), redirect_stderr(StringIO()) as error:
            self.assertEqual(main(args), 2)
        self.assertIn("sync state", error.getvalue())

    def test_initialization_cannot_write_qq(self):
        args = ["--initialize-blackboard-sync-state", "--blackboard-sync-state", "unused.json",
                "--check-calendar", "--apply"]
        with redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit) as failure:
            main(args)
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("cannot be combined with --apply", error.getvalue())

    def test_state_requires_calendar_check(self):
        with redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit) as failure:
            main(["--blackboard-sync-state", "unused.json"])
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("sync state requires --check-calendar", error.getvalue())

    def test_apply_with_uninitialized_state_does_not_open_source_or_write_qq(self):
        qq = SimpleNamespace(path="/calendar/sample/")
        with TemporaryDirectory() as folder:
            state_path = Path(folder) / "state.json"
            args = ["--config", str(CONFIG), "--blackboard-file", "unused.ics", "--blackboard-sync-state",
                    str(state_path), "--apply"]
            with (patch.dict("os.environ", QQ_ENV, clear=True),
                  patch("ddl_assistant.__main__.qq_sink", return_value=qq),
                  patch("ddl_assistant.__main__.read_limited") as read_source,
                  redirect_stderr(StringIO()) as error):
                self.assertEqual(main(args), 2)
            self.assertIn("Initialize Blackboard sync state", error.getvalue())
            read_source.assert_not_called()
            self.assertFalse(state_path.exists())

    def test_initialize_records_existing_qq_event_with_no_write_request(self):
        item = Candidate("bb:term:item", "assignment", "CS101", "Course assignment",
                         datetime(2099, 2, 1, tzinfo=timezone.utc))
        resource = identity(item.key)[0]
        qq = Mock(path="/calendar/sample/", deadline_day=date(2099, 1, 1))
        qq.list_resources.return_value = (resource,)
        qq.read_appointment.return_value = SimpleNamespace(
            current=item, resource=resource, marker=None, qq_uid_hash="a" * 64)
        with TemporaryDirectory() as folder:
            state_path = Path(folder) / "state.json"
            args = ["--config", str(CONFIG), "--blackboard-file", "unused.ics", "--check-calendar",
                    "--blackboard-sync-state", str(state_path), "--initialize-blackboard-sync-state"]
            with (patch.dict("os.environ", QQ_ENV, clear=True),
                  patch("ddl_assistant.__main__.qq_sink", return_value=qq),
                  patch("ddl_assistant.__main__.read_limited", return_value=b"fixture"),
                  patch("ddl_assistant.__main__.blackboard_items", return_value=[item]) as read_assignments,
                  redirect_stdout(StringIO()) as output):
                self.assertEqual(main(args), 0)
            self.assertIsNone(read_assignments.call_args.args[3])
            self.assertEqual(json.loads(output.getvalue()), {
                "mode": "initialize-blackboard-sync-state", "creation_confirmed": 1,
            })
            document = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual({record["status"] for record in document["records"].values()}, {"confirmed"})
            self.assertNotIn(QQ_ENV["CALDAV_APP_PASSWORD"], str(document))
        qq.list_resources.assert_called_once()
        qq.create_appointment.assert_not_called()
        qq.update_appointment.assert_not_called()
