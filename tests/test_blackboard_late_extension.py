import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from ddl_assistant.__main__ import main
from ddl_assistant.ical import events, timestamp, value
from tests.test_blackboard_sync_cli import CONFIG, QQ_ENV
from tests.test_qq_handshake_gateway import multistatus, row


BEIJING = timezone(timedelta(hours=8))


class BlackboardLateExtensionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.feed = root / "feed.ics"
        self.config = root / "spring.toml"
        self.fall_config = root / "fall.toml"
        self.state = root / "state.json"
        spring = CONFIG.read_text(encoding="utf-8")
        self.config.write_text(spring, encoding="utf-8")
        self.fall_config.write_text(spring.replace("2027-spring", "2027-fall")
                                    .replace("2027-02-01", "2027-08-01")
                                    .replace("2027-07-31", "2027-12-31"), encoding="utf-8")
        self.now = datetime(2027, 7, 28, 20, tzinfo=BEIJING)
        self.resources = {}
        self.puts = []
        self.forbidden = False
        self.notice("20270725", "20270730")

    def notice(self, revision, deadline):
        self.feed.write_text(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:_blackboard.platform.gradebook2.GradableItem-_512_1@bbapps10\n"
            f"SUMMARY:Lab\nLAST-MODIFIED:{revision}T040000Z\nDTSTART;TZID=Asia/Shanghai:{deadline}T235900\n"
            "END:VEVENT\nEND:VCALENDAR\n", encoding="utf-8")

    def request(self, method, resource, headers, body=None):
        collection = "/calendar/sample/"
        if method == "PROPFIND":
            return 207, {}, multistatus(row(collection), *(row(collection + key) for key in self.resources))
        if method == "REPORT":
            rows = []
            for href in ElementTree.fromstring(body).findall("{DAV:}href"):
                data = self.resources.get(href.text.removeprefix(collection))
                rows.append(row(href.text, contents=f"<c:calendar-data>{escape(data.decode())}</c:calendar-data>")
                            if data else row(href.text, status=404))
            return 207, {}, multistatus(*rows)
        self.assertEqual(method, "PUT")
        self.assertEqual(headers, {"If-Match": '"qq-tag"'} if resource in self.resources else {"If-None-Match": "*"})
        self.puts.append(resource)
        if self.forbidden:
            return 403, {}, b""
        self.resources[resource] = body
        return 204, {}, b""

    def sync(self, *, initialize=False, moves=True, expected_status=0):
        args = ["--config", str(self.config), "--blackboard-file", str(self.feed),
                "--blackboard-sync-state", str(self.state), "--check-calendar",
                "--initialize-blackboard-sync-state" if initialize else "--apply"]
        if moves:
            args.append("--sync-blackboard-reschedules")
        with (patch.dict("os.environ", QQ_ENV, clear=True),
              patch("ddl_assistant.__main__.datetime") as clock,
              patch("ddl_assistant.calendar_sink.transport", return_value=self.request),
              redirect_stdout(StringIO()) as output):
            clock.now.side_effect = self.now.astimezone
            status = main(args)
        self.assertEqual(status, expected_status, output.getvalue())
        return json.loads(output.getvalue())

    def appointment(self):
        (resource, raw), = self.resources.items()
        event, = events(raw)
        return resource, value(event, "UID"), timestamp(event, "DTSTART", timezone.utc).astimezone(BEIJING)

    def test_permission_recovery_retries_once_at_the_original_path(self):
        self.sync(initialize=True)
        self.forbidden = True
        self.assertEqual(self.sync(expected_status=1)["errors"], 1)
        self.assertFalse(self.resources)
        self.forbidden = False
        result = self.sync()
        self.assertEqual((result["create"], result["creation_confirmed"], result["pending_confirmation"]), (1, 1, 0))
        self.assertEqual(self.sync()["skip"], 1)
        resource, _, deadline = self.appointment()
        self.assertEqual(self.puts, [resource, resource])
        self.assertEqual(deadline, datetime(2027, 7, 30, 23, 59, tzinfo=BEIJING))

    def test_after_original_deadline_cross_term_extension_updates_the_same_qq_resource(self):
        self.sync(initialize=True)
        self.assertEqual(self.sync()["create"], 1)
        resource, uid, original_due = self.appointment()
        self.assertEqual(original_due, datetime(2027, 7, 30, 23, 59, tzinfo=BEIJING))
        self.now = datetime(2027, 7, 31, 16, tzinfo=BEIJING)
        self.notice("20270731", "20270802")
        self.assertEqual(self.sync()["update"], 0)

        self.now = datetime(2027, 8, 1, 0, 5, tzinfo=BEIJING)
        self.config = self.fall_config
        self.notice("20270729", "20270804")
        self.assertEqual(self.sync()["skip"], 1)
        self.notice("20270731", "20270802")
        self.assertEqual(self.sync(moves=False)["skip"], 1)
        self.assertEqual((self.puts, self.appointment()), ([resource], (resource, uid, original_due)))
        self.assertEqual(self.sync()["update"], 1)
        self.notice("20270729", "20270804")
        self.assertEqual(self.sync()["skip"], 1)
        self.assertEqual(self.puts, [resource, resource])
        self.assertEqual(self.appointment(), (resource, uid, datetime(2027, 8, 2, 23, 59, tzinfo=BEIJING)))
