import unittest
from datetime import datetime, timezone
from xml.sax.saxutils import escape
from ddl_assistant.calendar_sink import QQCalendarSink, identity, serialize, qq_sink
from ddl_assistant.model import Candidate
from tests.test_qq_handshake_gateway import appointment


class QQMultigetTest(unittest.TestCase):
    def test_qq_readback_respects_explicit_beijing_midnight(self):
        expected_utc = datetime(2027, 1, 2, 16, tzinfo=timezone.utc)
        item = Candidate("bb:midnight", "assignment", "CS101", "Homework", expected_utc)
        resource, uid = identity(item.key)
        original = serialize(item, uid)
        for field in (b"DTSTART;TZID=Asia/Shanghai:20270103T000000",
                      b'DTSTART;TZID="China Standard Time":20270103T000000',
                      b"DTSTART:20270102T160000Z", b"DTSTART:20270102T160000"):
            with self.subTest(field=field):
                raw = original.replace(b"DTSTART:20270102T160000Z", field)
                response = appointment("/calendar/example/" + resource, raw)

                def request(method, key, headers, body):
                    self.assertEqual(method, "REPORT")
                    return 207, {}, response

                sink = QQCalendarSink(request, "https://dav.qq.com/calendar/example/")
                self.assertEqual(sink.get(item).starts_at, expected_utc)

    def test_existing_qq_event_is_not_created_again_despite_server_rewritten_uid(self):
        from unittest.mock import patch
        from ddl_assistant.pipeline import run_pipeline
        from sync_demo import stamp
        item = Candidate("bb:proof", "assignment", "LAB212", "Sample assignment",
                         datetime(2027, 1, 2, tzinfo=timezone.utc))
        resource, uid = identity(item.key)
        raw = serialize(item, uid).decode().replace(uid, "qq-rewritten")
        raw = raw.replace("END:VEVENT", "DTEND:" + stamp(item.starts_at) + "\r\nEND:VEVENT")
        def request(method, key, headers=None, body=None):
            self.assertEqual(method, "REPORT")
            self.assertIn(b"calendar-multiget", body)
            self.assertEqual(key, "")
            response = (f'<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                        f'<response><href>/calendar/example/{resource}</href><propstat>'
                        f'<prop><getetag>qq-tag</getetag><c:calendar-data>{escape(raw)}</c:calendar-data></prop>'
                        f'<status>HTTP/1.1 200 OK</status></propstat></response></multistatus>')
            return 207, {}, response.encode()
        with patch("ddl_assistant.calendar_sink.transport", return_value=request):
            sink = qq_sink("https://dav.qq.com/calendar/example/", "sample@qq.com", "not-a-real-secret")
        result = run_pipeline({"blackboard":lambda:[item]}, sink=sink, apply=True)
        self.assertEqual((result["create"], result["skip"], result["errors"]), (0, 1, 0))
