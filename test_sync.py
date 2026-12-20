import unittest

from sync_demo import CalendarError, DATES, UID, sync

class FakeCalendar:
    def __init__(self):
        self.events = {}
        self.writes = 0
        self.conflict = False

    def __call__(self, method, key, headers=None, body=None):
        headers = headers or {}
        existing = self.events.get(key)
        if method == "GET":
            return (200, {"ETag": f'"{self.writes}"'}, existing) if existing else (404, {}, b"")
        if self.conflict:
            return 412, {}, b""
        if existing:
            assert headers["If-Match"] == f'"{self.writes}"'
        else:
            assert headers["If-None-Match"] == "*"
        self.events[key] = body
        self.writes += 1
        return (204 if existing else 201), {}, b""

class SyncTest(unittest.TestCase):
    def test_create_stores_one_deadline_in_utc(self):
        cal = FakeCalendar()
        self.assertEqual(sync(cal, "create"), "created")
        event, = cal.events.values()
        self.assertIn(f"UID:{UID}".encode(), event)
        self.assertIn(b"DTSTART:20261204T155900Z\r\n", event)

    def test_repeat_and_reschedule_keep_same_resource(self):
        cal = FakeCalendar()
        for phase, result in [("create", "created"), ("create", "unchanged"),
                              ("reschedule", "updated"), ("reschedule", "unchanged")]:
            self.assertEqual(sync(cal, phase), result)
        event, = cal.events.values()
        self.assertEqual(cal.writes, 2)
        self.assertIn(b"DTSTART:20261206T155900Z\r\n", event)
        self.assertIn(b"SEQUENCE:1\r\n", event)

    def test_reschedule_requires_existing_event(self):
        cal = FakeCalendar()
        with self.assertRaises(CalendarError):
            sync(cal, "reschedule")
        self.assertEqual(cal.writes, 0)

    def test_unrelated_uid_collision(self):
        cal = FakeCalendar()
        sync(cal, "create")
        key, = cal.events
        original = cal.events[key].replace(UID.encode(), b"unrelated@example.invalid")
        cal.events[key] = original
        with self.assertRaises(CalendarError):
            sync(cal, "reschedule")
        self.assertEqual(cal.events[key], original)

    def test_conflict_fails_without_overwriting(self):
        cal = FakeCalendar()
        sync(cal, "create")
        cal.conflict = True
        with self.assertRaises(CalendarError):
            sync(cal, "reschedule")
        self.assertEqual(cal.writes, 1)

    def test_create_cannot_undo_reschedule(self):
        cal = FakeCalendar()
        sync(cal, "create")
        sync(cal, "reschedule")
        self.assertEqual(sync(cal, "create"), "unchanged")
        self.assertEqual(cal.writes, 2)

if __name__ == "__main__":
    unittest.main()
