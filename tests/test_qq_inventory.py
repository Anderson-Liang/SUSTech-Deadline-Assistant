import unittest
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import sync_demo
from ddl_assistant.blackboard_handshake import HandshakeCalendar
from ddl_assistant.blackboard_sync_state import FileSyncState, StateError, SyncRecord
from ddl_assistant.calendar_sink import QQCalendarSink, identity_from_hash, serialize
from ddl_assistant.pipeline import run_pipeline
from tests.test_qq_handshake_gateway import COLLECTION, PATH, ITEM, START, multistatus, row


class InventoryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FileSyncState(Path(directory.name) / "state.json", "a" * 64)
        self.objects = {}
        self.calls = Counter()
        self.sink = QQCalendarSink(self.request, COLLECTION, deadline_day=START.date())
        self.single_only = False
        self.tags = True
        self.all_day = b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:holiday\r\nDTSTART;VALUE=DATE:20270101\r\nSUMMARY:New Year\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"

    def request(self, method, resource, headers, body=None):
        self.calls[method] += 1
        if method == "PROPFIND":
            members = [row(PATH + n).replace("qq-tag", sha256(data).hexdigest() if self.tags else "")
                       for n, data in self.objects.items()]
            return 207, {}, multistatus(row(PATH), *members)
        if method == "PUT":
            self.assertEqual(headers.get("If-None-Match") == "*", resource not in self.objects)
            self.objects[resource] = body
            return 204, {}, b""
        self.assertEqual(method, "REPORT")
        hrefs = ET.fromstring(body).findall("{DAV:}href")
        rows = []
        for href in (hrefs[:1] if self.single_only else hrefs):
            data = self.objects.get(href.text.removeprefix(PATH))
            rows.append(row(href.text, contents=f"<c:calendar-data>{escape(data.decode())}</c:calendar-data>")
                        .replace("qq-tag", sha256(data).hexdigest()) if data else row(href.text, status=404))
        return 207, {}, multistatus(*rows)

    def assignment(self, n):
        uid = f"_blackboard.platform.gradebook2.GradableItem-_{n}_1@bbapps10"
        return replace(ITEM, key=f"bb:term:{uid}", source_id=uid, source_at=START)

    def seed(self, item):
        key = sha256(item.source_id.encode()).hexdigest()
        path, uid = identity_from_hash(key)
        self.objects[path] = serialize(item, uid, marker=key)
        return key, SyncRecord("confirmed", resource=path, qq_uid_hash=sha256(uid.encode()).hexdigest(),
                               native_id_hash=key)

    def sync(self, items):
        return run_pipeline({"blackboard": lambda: items}, HandshakeCalendar(self.sink, self.store, apply=True),
                            apply=True)

    def test_weekly_event_blocks_only_its_own_assignment(self):
        first, second, third = (self.assignment(n) for n in range(3))
        key, record = self.seed(first)
        other_key, other_record = self.seed(second)
        self.store.initialize({key: record, other_key: other_record})
        self.objects["weekly.ics"] = serialize(ITEM, "personal-event").replace(b"END:VEVENT", b"RRULE:FREQ=WEEKLY\r\nEND:VEVENT")
        self.objects[other_record.resource] = self.objects[other_record.resource].replace(
            b"END:VEVENT", b"RRULE:FREQ=WEEKLY\r\nEND:VEVENT")
        later = START.replace(day=9)
        result = self.sync([replace(i, starts_at=later, source_at=later) for i in (first, second, third)])
        self.assertEqual((result["update"], result["review"], result["create"], result["errors"]), (1, 1, 1, 0))
        self.assertEqual(self.calls["PUT"], 2)
        self.assertIn(b"RRULE:FREQ=WEEKLY", self.objects[other_record.resource])

    def test_scans_60_existing_events_and_creates_16_with_bounded_requests(self):
        items = [self.assignment(n) for n in range(76)]
        self.store.initialize(dict(self.seed(i) for i in items[:60]))
        result = self.sync(items)
        self.assertEqual((result["skip"], result["create"], result["errors"]), (60, 16, 0))
        self.assertLess(sum(self.calls.values()), 400, self.calls)

    def test_bootstrap_with_unrelated_recurring_and_all_day_entries(self):
        self.objects["holiday.ics"] = self.all_day
        self.objects["series.ics"] = serialize(ITEM, "personal-event").replace(
            b"END:VEVENT", b"RRULE:FREQ=WEEKLY\r\nEND:VEVENT")
        item = self.assignment(2)
        self.assertEqual(HandshakeCalendar(self.sink, self.store).bootstrap([item]), 0)
        self.assertEqual(self.sync([item])["create"], 1)
        self.assertEqual(len(self.objects), 3)

    def test_existing_probe_does_not_block_bootstrap_or_creation(self):
        current, missing = self.assignment(1), self.assignment(2)
        self.seed(current)
        probe = sync_demo.event_bytes("reschedule").replace(sync_demo.UID.encode(), b"qq-assigned-uid")
        self.objects[sync_demo.RESOURCE] = probe
        self.assertEqual(HandshakeCalendar(self.sink, self.store).bootstrap([current, missing]), 1)
        self.assertEqual(self.calls["PUT"], 0)
        result = self.sync([current, missing])
        self.assertEqual((result["create"], result["skip"], result["errors"]), (1, 1, 0))
        self.assertEqual(self.objects[sync_demo.RESOURCE], probe)

    def test_probe_lookalikes_still_block_new_assignments(self):
        probe = sync_demo.event_bytes("create")
        for path, raw in (("renamed.ics", probe),
                          (sync_demo.RESOURCE, probe.replace(b"SUMMARY:", b"SUMMARY:Other ")),
                          (sync_demo.RESOURCE, probe.replace(b"DESCRIPTION:", b"DESCRIPTION:Other ")),
                          (sync_demo.RESOURCE, probe.replace(b"END:VEVENT", b"X-SUSTECH-ASSIGNMENT-ID:" +
                                                            b"a" * 64 + b"\r\nEND:VEVENT"))):
            with self.subTest(path=path, raw=raw):
                self.objects = {path: raw}
                with self.assertRaises(StateError):
                    HandshakeCalendar(self.sink, self.store).bootstrap([self.assignment(1)])
                self.assertEqual(self.calls["PUT"], 0)

    def test_probe_sharing_assignment_uid_still_blocks_the_write(self):
        item = self.assignment(1)
        key = sha256(item.source_id.encode()).hexdigest()
        _, uid = identity_from_hash(key)
        self.objects[sync_demo.RESOURCE] = sync_demo.event_bytes("create").replace(sync_demo.UID.encode(), uid.encode())
        self.store.initialize({})
        result = self.sync([item])
        self.assertEqual((result["create"], result["review"], self.calls["PUT"]), (0, 1, 0))

    def test_single_href_server_rechecks_new_members_for_matching_recurring_uid(self):
        self.single_only = True
        first, second = self.assignment(1), self.assignment(2)
        key, record = self.seed(first)
        other_key, other_record = self.seed(second)
        self.store.initialize({key: record, other_key: other_record})
        later = replace(first, source_at=START.replace(day=9), starts_at=START.replace(day=10))
        sink = HandshakeCalendar(self.sink, self.store, apply=True)
        decision = sink.plan_deadline(sink.get(later), later)
        self.assertEqual(decision.action, "update")
        _, uid = identity_from_hash(key)
        self.objects["copy.ics"] = serialize(ITEM, uid).replace(b"END:VEVENT", b"RRULE:FREQ=WEEKLY\r\nEND:VEVENT")
        from sync_demo import CalendarError
        with self.assertRaises(CalendarError):
            sink.apply(decision)
        self.assertEqual(self.calls["PUT"], 0)

    def test_collection_and_members_without_etags_are_scanned(self):
        def request(method, resource, headers, body):
            self.assertIsNotNone(ET.fromstring(body).find(".//{DAV:}resourcetype"))
            present = "<propstat><prop><resourcetype><collection/></resourcetype></prop><status>HTTP/1.1 200 OK</status></propstat>"
            missing_tag = "<propstat><prop><getetag/></prop><status>HTTP/1.1 404 Not Found</status></propstat>"
            response = f"<response><href>{PATH}</href>{present}{missing_tag}</response>"
            return 207, {}, multistatus(response, row(PATH + "one.ics"))
        self.assertEqual(QQCalendarSink(request, COLLECTION).list_resources(), ("one.ics",))
