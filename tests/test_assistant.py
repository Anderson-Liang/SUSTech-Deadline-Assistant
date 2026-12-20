import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from dataclasses import replace

from ddl_assistant.config import load_semester
from ddl_assistant.sources.mail import extract_exams
from ddl_assistant.sources.blackboard import parse_assignments
from ddl_assistant.reconcile import plan_change
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.calendar_sink import CalendarSink, CalendarError

S = Path(__file__).resolve().parents[1] / "config/semester.example.toml"

def mail(subject, body, day=10, sender="teacher@example.invalid"):
    m = EmailMessage()
    m["Subject"], m["From"] = subject, sender
    m["Date"] = f"{day} Apr 2027 09:00:00 +0800"
    m.set_content(body)
    return m.as_bytes()

def feed(due="20270420T155900Z", uid="a1"):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20270410T000000Z\r\n"
            f"DTSTART:{due}\r\nSUMMARY:CS304 Assignment 2\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n").encode()

class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.sem = load_semester(S)

    def test_course_config(self):
        self.assertEqual(self.sem.courses[0].code, "CS304")
        self.assertIn("Software Engineering", self.sem.courses[0].aliases)

    def test_exam_exact_time(self):
        for course in ("CS304", "软件工程", "Software Engineering"):
            result = extract_exams(mail(course+" 期中考试", "2027 年 4 月 16 日 14:00"), self.sem)
            item, = result.candidates
            self.assertEqual(item.key, "exam:2027-spring:CS304:midterm")
            self.assertEqual(item.starts_at.astimezone(timezone.utc).hour, 6)
            self.assertIsNone(item.ends_at)

    def test_ignore_non_exam(self):
        for title, body in [("CS304 期末复习", "2027年4月16日14:00"),
                            ("CS304 期中考试成绩", "2027年4月16日14:00"),
                            ("CS304", "> 期中考试 2027年4月16日14:00"),
                            ("MA999 期中考试", "2027年4月16日14:00"),
                            ("CS304 模拟期末考试", "2027年4月16日14:00")]:
            self.assertFalse(extract_exams(mail(title,body), self.sem).candidates)

    def test_incomplete_or_ambiguous(self):
        for body in ("2027年4月16日", "2027年4月16日14:00 或 16:00",
                     "分两场，2027年4月16日14:00", "2027年4月16日14:00 UTC"):
            self.assertEqual(len(extract_exams(mail("CS304 期中考试",body),self.sem).review),1)

    def test_match_individual_lines_and_keep_room(self):
        data = mail("期末考试", "CS304 期末考试 2027年4月16日 14:00-16:00 地点：教学楼 101\nMA999 期末考试 2027年4月16日 15:00")
        item, = extract_exams(data,self.sem).candidates
        self.assertEqual(item.ends_at.hour, 16)
        self.assertEqual(item.location, "教学楼 101")

    def test_blackboard_assignments_and_html(self):
        item, = parse_assignments(feed(), self.sem)
        self.assertEqual(item.key, "bb:2027-spring:a1")
        self.assertEqual(item.starts_at.astimezone(self.sem.tz).hour, 23)
        self.assertEqual(parse_assignments(feed().replace(b"Assignment",b"Lecture"),self.sem), [])
        with self.assertRaises(ValueError):
            parse_assignments(b"<html>login</html>",self.sem)

    def test_exam_update_replay_and_conflict(self):
        old, = extract_exams(mail("CS304 期中考试","2027年4月16日14:00"),self.sem).candidates
        new, = extract_exams(mail("CS304 期中考试改期","改为 2027年4月17日14:00",11),self.sem).candidates
        self.assertEqual(plan_change(None,old).action,"create")
        self.assertEqual(plan_change(old,old).action,"skip")
        self.assertEqual(plan_change(old,new).action,"update")
        self.assertEqual(plan_change(new,old).action,"skip")
        self.assertEqual(plan_change(old,replace(new,explicit_revision=False)).action,"review")

    def test_calendar_etag_conflict(self):
        item, = parse_assignments(feed(),self.sem)
        def request(method, key, headers=None, body=None):
            if method == "GET":
                return 404, {}, b""
            self.assertEqual(headers, {"If-None-Match":"*"})
            return 412, {}, b""
        with self.assertRaises(CalendarError):
            CalendarSink(request).apply(plan_change(None,item))

    def test_pipeline_partial_failure_and_dry_run(self):
        item, = parse_assignments(feed(),self.sem)
        def broken():
            raise ValueError("PRIVATE")
        summary = run_pipeline({"blackboard": lambda: [item], "mail": broken})
        self.assertEqual((summary["create"],summary["errors"]), (1,1))
        self.assertNotIn("PRIVATE", str(summary))
        self.assertEqual(run_pipeline({})["disabled"], 2)
