import json
import tempfile
import unittest
from pathlib import Path

import sync_demo


class QQLocalTests(unittest.TestCase):
    def test_config_loads_prefilled_account_and_password(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "qq.local.toml"
            path.write_text(
                'calendar_url = "https://dav.qq.com/calendar/example/"\n'
                'username = "sample@qq.com"\napp_password = "sample-only"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                sync_demo.credentials(path, {}),
                ["https://dav.qq.com/calendar/example/", "sample@qq.com", "sample-only"],
            )
            self.assertEqual(sync_demo.credentials(path, {"CALDAV_USERNAME": "unused"}),
                             sync_demo.credentials(path, {}))
            path.write_text('calendar_url = "https://other.invalid/calendar/example/"\n'
                            'username = "sample@qq.com"\napp_password = "sample-only"\n',
                            encoding="utf-8")
            with self.assertRaises(sync_demo.CalendarError):
                sync_demo.credentials(path, {})

    def test_diagnose_reports_alternate_path_without_writing_or_printing_it(self):
        calls = []

        def request(method, key, headers=None, body=None):
            calls.append(method)
            if method == "GET":
                return 404, {}, b""
            return 207, {}, (
                b'<multistatus xmlns="DAV:"><response><href>/calendar/example/</href></response>'
                b'<response><href>/calendar/example/server-name.ics</href></response></multistatus>'
            )

        result = sync_demo.diagnose(request)
        self.assertEqual(calls, ["GET", "PROPFIND"])
        self.assertEqual(result["ics_files"], 1)
        self.assertFalse(result["original_name_listed"])
        self.assertNotIn("server-name", json.dumps(result))

class QQRescheduleTests(unittest.TestCase):
    url = "https://dav.qq.com/calendar/example/"

    def fake_report(self, phase, etag="server-tag", parent="/calendar/example/", altered=False):
        from xml.sax.saxutils import escape
        event = sync_demo.event_bytes(phase).decode().replace(sync_demo.UID, "qq-generated-id")
        if altered:
            event = event.replace("SUMMARY:", "SUMMARY:wrong ")
        return (f'<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                f'<response><href>{parent}{sync_demo.RESOURCE}</href><propstat><prop>'
                f'<getetag>{etag}</getetag><c:calendar-data>{escape(event)}</c:calendar-data>'
                f'</prop><status>HTTP/1.1 200 OK</status></propstat></response></multistatus>').encode()

    def test_qq_get_404_uses_report_and_reschedules_once_with_existing_uid(self):
        state = {"phase": "create", "puts": 0}

        def request(method, key, headers=None, body=None):
            if method == "GET":
                return 404, {}, b""
            if method == "REPORT":
                self.assertIn(b"time-range", body)
                return 207, {}, self.fake_report(state["phase"])
            self.assertEqual((method, key, headers), ("PUT", sync_demo.RESOURCE, {"If-Match": '"server-tag"'}))
            self.assertIn(b"UID:qq-generated-id", body)
            self.assertNotIn(sync_demo.UID.encode(), body)
            state.update(phase="reschedule", puts=state["puts"] + 1)
            return 204, {}, b""

        self.assertEqual(sync_demo.sync(request, "reschedule", self.url), "updated")
        self.assertEqual(sync_demo.sync(request, "reschedule", self.url), "unchanged")
        self.assertEqual(state["puts"], 1)

    def test_different_collection_or_unrelated_event_or_weak_etag_cannot_write(self):
        for values in ({"parent": "/calendar/other/"}, {"altered": True}, {"etag": 'W/"weak"'}):
            def request(method, key, headers=None, body=None):
                if method == "GET":
                    return 404, {}, b""
                self.assertEqual(method, "REPORT")
                return 207, {}, self.fake_report("create", **values)
            with self.subTest(values=values), self.assertRaises(sync_demo.CalendarError):
                sync_demo.sync(request, "reschedule", self.url)
