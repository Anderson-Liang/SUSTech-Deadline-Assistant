import unittest
from dataclasses import replace
from datetime import timedelta

from tests.test_assistant import S, feed, mail
from ddl_assistant.calendar_sink import CalendarSink
from ddl_assistant.config import load_semester
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.sources.blackboard import parse_assignments
from ddl_assistant.sources.mail import extract_exams

class SimulatedCalDAV:
    def __init__(self):
        self.data = {}
        self.writes = 0

    def __call__(self, method, key, headers=None, body=None):
        old = self.data.get(key)
        if method == "GET":
            return (200,{"ETag":old[0]},old[1]) if old else (404,{},b"")
        assert method == "PUT"
        assert headers == ({"If-Match":old[0]} if old else {"If-None-Match":"*"})
        self.writes += 1
        self.data[key] = (f'"{self.writes}"',body)
        return 204 if old else 201,{},b""

class RoundTrip(unittest.TestCase):
    def test_same_event_updates_and_retains_alarm(self):
        sem = load_semester(S)
        original, = parse_assignments(feed(),sem)
        changed = replace(original,starts_at=original.starts_at+timedelta(days=1),source_at=original.source_at+timedelta(days=1))
        server=SimulatedCalDAV()
        sink=CalendarSink(server)
        def run(item, apply=True):
            return run_pipeline({"blackboard":lambda:[item]},sink,apply=apply)
        self.assertEqual(run(original,False)["create"],1)
        self.assertEqual(server.writes,0)
        self.assertEqual(run(original)["create"],1)
        key, = server.data
        etag, raw = server.data[key]
        server.data[key] = (etag,raw.replace(b"END:VEVENT",b"BEGIN:VALARM\r\nTRIGGER:-PT30M\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\nEND:VALARM\r\nEND:VEVENT"))
        self.assertEqual(run(changed)["update"],1)
        self.assertEqual(run(original)["skip"],1)
        self.assertEqual((len(server.data),server.writes),(1,2))
        self.assertIn(b"TRIGGER:-PT30M",server.data[key][1])

    def test_unknown_sender_and_cancel_do_not_write(self):
        sem = load_semester(S)
        for raw in [mail("CS304 期中考试","2027年4月16日14:00",sender="other@example.invalid"),
                    mail("CS304 期中考试取消","2027年4月16日14:00")]:
            candidate = extract_exams(raw,sem)
            self.assertEqual(len(candidate.candidates),0)
            self.assertEqual(len(candidate.review),1)

    def test_explicit_update_followed_by_duplicate_does_not_block_update(self):
        sem=load_semester(S)
        s=SimulatedCalDAV()
        sink=CalendarSink(s)
        a,=extract_exams(mail("CS304 期中考试","2027年4月16日14:00"),sem).candidates
        b,=extract_exams(mail("CS304 期中考试改期","改为 2027年4月17日14:00",11),sem).candidates
        c,=extract_exams(mail("CS304 期中考试","2027年4月17日14:00",12),sem).candidates
        created = run_pipeline({"mail":lambda:[a]},sink,True)
        self.assertEqual((created["create"], created["blackboard_source_read"], created["blackboard_qq_writes"]), (1, 0, 0))
        summary=run_pipeline({"mail":lambda:[b,c]},sink,True)
        self.assertEqual(summary["update"],1)
        self.assertEqual(sink.get(c).starts_at,c.starts_at)
        self.assertEqual(sink.get(c).source_at,c.source_at)
