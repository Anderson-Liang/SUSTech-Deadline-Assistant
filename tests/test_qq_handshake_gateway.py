import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from ddl_assistant.blackboard_handshake import HandshakeCalendar
from ddl_assistant.blackboard_sync_state import FileSyncState
from ddl_assistant.calendar_sink import QQCalendarSink, identity, serialize
from ddl_assistant.ical import events, value
from ddl_assistant.model import Candidate
from ddl_assistant.pipeline import run_pipeline
from sync_demo import CalendarError


COLLECTION = "https://dav.qq.com/calendar/test-handshake/"
PATH = "/calendar/test-handshake/"
START = datetime(2027, 1, 4, tzinfo=timezone.utc)
ITEM = Candidate("bb:term:assignment-id", "assignment", "CS101", "Homework", START)
MARKER = sha256(ITEM.key.encode()).hexdigest()
RESOURCE, _ = identity(ITEM.key)


def multistatus(*rows):
    xml = ''.join(rows)
    return f'<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{xml}</multistatus>'.encode()


def row(href, *, contents="", status=200):
    if status == 200:
        props = f'<propstat><prop><getetag>qq-tag</getetag>{contents}</prop><status>HTTP/1.1 200 OK</status></propstat>'
    else:
        props = f'<status>HTTP/1.1 {status} Failed</status>'
    return f'<response><href>{escape(href)}</href>{props}</response>'


def appointment(href, raw):
    return multistatus(row(href, contents=f'<c:calendar-data>{escape(raw.decode())}</c:calendar-data>'))


class QQHandshakeGatewayTests(unittest.TestCase):
    def test_copy_appearing_after_planning_blocks_put_by_marker_or_assigned_uid(self):
        for copy_marker, copy_uid in ((MARKER, "new-uid"), (None, "qq-uid")):
            with self.subTest(marker=copy_marker), TemporaryDirectory() as directory:
                objects = {RESOURCE: serialize(ITEM, "qq-uid", marker=MARKER)}
                writes = []

                def request(method, resource, headers, body=None):
                    if method == "PROPFIND":
                        return 207, {}, multistatus(row(PATH), *(row(PATH + name) for name in objects))
                    if method == "REPORT":
                        href = ET.fromstring(body).findtext("{DAV:}href")
                        return 207, {}, appointment(href, objects[href.removeprefix(PATH)])
                    writes.append(resource)
                    return 204, {}, b""

                qq = QQCalendarSink(request, COLLECTION, deadline_day=START.date())
                store = FileSyncState(Path(directory) / "state.json", "a" * 64)
                HandshakeCalendar(qq, store).bootstrap([ITEM])
                changed = replace(ITEM, starts_at=START.replace(day=8))
                sink = HandshakeCalendar(qq, store, apply=True)
                decision = sink.plan_deadline(sink.get(changed), changed)
                self.assertEqual(decision.action, "update")
                objects["copied.ics"] = serialize(ITEM, copy_uid, marker=copy_marker)
                with self.assertRaises(CalendarError):
                    sink.apply(decision)
                self.assertEqual(writes, [])

    def test_only_a_matching_newer_source_can_confirm_changed_fields_after_lost_creation(self):
        original = replace(ITEM, source_at=START.replace(day=1))
        newer = replace(original, starts_at=START.replace(day=7), title="Revised homework",
                        source_at=START.replace(day=3))
        raw = None
        writes = 0

        def request(method, resource, headers, body=None):
            nonlocal raw, writes
            if method == "PROPFIND":
                return 207, {}, multistatus(row(PATH), *([row(PATH + RESOURCE)] if raw else []))
            if method == "PUT":
                raw = body
                writes += 1
                raise CalendarError("Lost creation response")
            self.assertEqual(method, "REPORT")
            data = appointment(PATH + RESOURCE, raw) if raw else multistatus(row(PATH + RESOURCE, status=404))
            return 207, {}, data

        qq = QQCalendarSink(request, COLLECTION, deadline_day=START.date())
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            sink = HandshakeCalendar(qq, store, apply=True)
            self.assertEqual(run_pipeline({"blackboard": lambda: [original]}, sink, apply=True)["errors"], 1)
            raw = serialize(newer, "qq-rewritten-uid", marker=MARKER)
            for items in ([], [replace(newer, title="Different")], [replace(newer, source_at=None)],
                          [replace(newer, source_at=START.replace(day=2))]):
                sink = HandshakeCalendar(qq, store, apply=True)
                run_pipeline({"blackboard": lambda: items}, sink, apply=True)
                self.assertEqual(sink.finish()["pending_confirmation"], 1)
            sink = HandshakeCalendar(qq, store, apply=True)
            result = run_pipeline({"blackboard": lambda: [newer]}, sink, apply=True)
            self.assertEqual((result["skip"], result["errors"], sink.finish()["creation_confirmed"]), (1, 0, 1))
            record = store.snapshot()[MARKER]
            self.assertEqual((record.status, record.source_at, record.source_due_at),
                             ("confirmed", newer.source_at.isoformat(), newer.starts_at.isoformat()))
            self.assertEqual(writes, 1)

    def test_pending_create_never_confirms_changed_visible_fields_on_replay_or_missing_feed(self):
        item = replace(ITEM, source_at=START.replace(day=2))
        for field, incorrect in ((b"SUMMARY:Homework", b"SUMMARY:Unrelated"),
                                 (b"END:VEVENT", b"LOCATION:Somewhere\r\nEND:VEVENT")):
            with self.subTest(field=field), TemporaryDirectory() as directory:
                raw = expected = None
                writes = []

                def request(method, resource, headers, body=None):
                    nonlocal raw, expected
                    if method == "PROPFIND":
                        rows = [row(PATH)] + ([row(PATH + RESOURCE)] if raw else [])
                        return 207, {}, multistatus(*rows)
                    if method == "PUT":
                        writes.append(resource)
                        expected = b"\r\n".join(line for line in body.split(b"\r\n")
                                                if not line.startswith(b"X-SUSTECH-SOURCE-AT:"))
                        raw = expected.replace(field, incorrect)
                        return 201, {}, b""
                    self.assertEqual(method, "REPORT")
                    data = appointment(PATH + RESOURCE, raw) if raw else multistatus(row(PATH + RESOURCE, status=404))
                    return 207, {}, data

                qq = QQCalendarSink(request, COLLECTION, deadline_day=START.date())
                store = FileSyncState(Path(directory) / "state.json", "a" * 64)
                store.initialize({})
                sink = HandshakeCalendar(qq, store, apply=True)
                self.assertEqual(run_pipeline({"blackboard": lambda: [item]}, sink, apply=True)["errors"], 1)
                for items in ([], [item], []):
                    sink = HandshakeCalendar(qq, store, apply=True)
                    run_pipeline({"blackboard": lambda: items}, sink, apply=True)
                    result = sink.finish()
                    self.assertEqual((result["creation_confirmed"], result["pending_confirmation"]), (0, 1))
                raw = expected
                recovered = HandshakeCalendar(qq, store, apply=True).finish()
                self.assertEqual((recovered["creation_confirmed"], recovered["pending_confirmation"]), (1, 0))
                self.assertEqual(writes, [RESOURCE])

    def test_lost_pending_reschedule_confirms_new_visible_fields_after_feed_disappears(self):
        first = replace(ITEM, source_at=START.replace(day=1), course_code="", blackboard_assignment_title="Homework")
        later = replace(first, course_code="CS101", title="CS101 ｜ Homework", source_at=START.replace(day=2),
                        starts_at=START.replace(day=6))
        raw = None
        writes = 0

        def request(method, resource, headers, body=None):
            nonlocal raw, writes
            if method == "PROPFIND":
                return 207, {}, multistatus(row(PATH), *([row(PATH + RESOURCE)] if raw else []))
            if method == "PUT":
                writes += 1
                raw = b"\r\n".join(line for line in body.split(b"\r\n") if not line.startswith(b"X-SUSTECH-SOURCE-AT:"))
                if writes == 1:
                    raw = raw.replace(b"DTSTART:20270104", b"DTSTART:20270105")
                    return 201, {}, b""
                raise CalendarError("Lost update response")
            self.assertEqual(method, "REPORT")
            data = appointment(PATH + RESOURCE, raw) if raw else multistatus(row(PATH + RESOURCE, status=404))
            return 207, {}, data

        qq = QQCalendarSink(request, COLLECTION, deadline_day=START.date())
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            for item in (first, later):
                sink = HandshakeCalendar(qq, store, apply=True)
                self.assertEqual(run_pipeline({"blackboard": lambda: [item]}, sink, apply=True)["errors"], 1)
            result = HandshakeCalendar(qq, store, apply=True).finish()
            self.assertEqual((result["creation_confirmed"], result["pending_confirmation"], writes), (1, 0, 2))

    def test_stripped_metadata_creation_is_acknowledged_once_across_handshake_restarts(self):
        item = replace(ITEM, source_at=START.replace(day=2))
        raw = None
        writes = []

        def request(method, resource, headers, body=None):
            nonlocal raw
            if method == "PROPFIND":
                return 207, {}, multistatus(row(PATH), *([row(PATH + RESOURCE)] if raw else []))
            if method == "PUT":
                writes.append((resource, headers))
                raw = b"\r\n".join(line for line in body.split(b"\r\n")
                                    if not line.startswith(b"X-SUSTECH-SOURCE-AT:"))
                return 201, {}, b""
            self.assertEqual(method, "REPORT")
            data = appointment(PATH + RESOURCE, raw) if raw else multistatus(row(PATH + RESOURCE, status=404))
            return 207, {}, data

        qq = QQCalendarSink(request, COLLECTION, deadline_day=START.date())
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            sink = HandshakeCalendar(qq, store, apply=True)
            created = run_pipeline({"blackboard": lambda: [item]}, sink, apply=True)
            self.assertEqual((created["create"], sink.finish()["creation_confirmed"]), (1, 1))
            self.assertEqual(store.snapshot()[MARKER].source_at, item.source_at.isoformat())
            sink = HandshakeCalendar(qq, store, apply=True)
            again = run_pipeline({"blackboard": lambda: [item]}, sink, apply=True)
            self.assertEqual((again["skip"], again["errors"]), (1, 0))
            newer = replace(item, source_at=START.replace(day=3))
            latest = run_pipeline({"blackboard": lambda: [newer]}, HandshakeCalendar(qq, store, apply=True), apply=True)
            self.assertEqual((latest["advance"], latest["errors"]), (1, 0))
            self.assertEqual(store.snapshot()[MARKER].source_at, newer.source_at.isoformat())
            self.assertEqual(writes, [(RESOURCE, {"If-None-Match": "*"})])

    def test_qq_changed_date_or_explicit_version_cannot_confirm_a_versioned_creation(self):
        item = replace(ITEM, source_at=START.replace(day=2))
        for previous, unexpected in ((b"20270102T000000Z", b"20270101T000000Z"),
                                     (b"20270102T000000Z", b"invalid-time"),
                                     (b"X-SUSTECH-SOURCE-AT:", b"X-SUSTECH-SOURCE-AT:20270101T000000Z\r\nX-SUSTECH-SOURCE-AT:"),
                                     (b"DTSTART:20270104", b"DTSTART:20270105")):
            with self.subTest(previous=previous):
                saved = None

                def request(method, resource, headers, body):
                    nonlocal saved
                    if method == "PUT":
                        saved = body.replace(previous, unexpected)
                        return 201, {}, b""
                    return 207, {}, appointment(PATH + RESOURCE, saved)

                with self.assertRaises(CalendarError):
                    QQCalendarSink(request, COLLECTION).create_appointment(item, MARKER)

    def test_bootstrap_matches_encoded_primary_and_updates_at_the_listed_href(self):
        encoded = "%73" + RESOURCE[1:]
        for marker in (MARKER, None):
            with self.subTest(marker=marker), TemporaryDirectory() as directory:
                raw = serialize(ITEM, "qq-rewritten-uid", marker=marker)
                writes = []

                def request(method, resource, headers, body=None):
                    nonlocal raw
                    if method == "PROPFIND":
                        return 207, {}, multistatus(row(PATH), row(PATH + encoded))
                    if method == "PUT":
                        writes.append((resource, headers))
                        raw = body
                        return 204, {}, b""
                    self.assertEqual(method, "REPORT")
                    href = ET.fromstring(body).findtext("{DAV:}href")
                    self.assertEqual(unquote(href), PATH + RESOURCE)
                    return 207, {}, appointment(PATH + encoded, raw)

                qq = QQCalendarSink(request, COLLECTION, deadline_day=START.date())
                store = FileSyncState(Path(directory) / "state.json", "a" * 64)
                self.assertEqual(HandshakeCalendar(qq, store).bootstrap((ITEM,)), 1)
                self.assertEqual(store.snapshot()[MARKER].resource, encoded)
                changed = replace(ITEM, starts_at=START.replace(day=5))
                result = run_pipeline({"blackboard": lambda: [changed]},
                                      HandshakeCalendar(qq, store, apply=True), apply=True)
                self.assertEqual((result["update"], result["errors"]), (1, 0))
                self.assertEqual(writes, [(encoded, {"If-Match": '"qq-tag"'})])

    def test_collection_listing_requires_root_and_complete_safe_members(self):
        def request(method, resource, headers, body=None):
            self.assertEqual((method, resource, headers.get("Depth")), ("PROPFIND", "", "1"))
            return 207, {}, response

        sink = QQCalendarSink(request, COLLECTION)
        response = multistatus(row(PATH), row(COLLECTION + RESOURCE), row(PATH + "old-name.ics"))
        self.assertEqual(set(sink.list_resources()), {RESOURCE, "old-name.ics"})
        for additions in (
            (row(PATH + RESOURCE),),
            (row(PATH), row(PATH + "lost.ics", status=404)),
            (row(PATH), row("/calendar/another-calendar/foreign.ics")),
            (row(PATH), row(PATH + "%2Fforeign.ics")),
            (row(PATH), row(PATH + "dup.ics"), row(COLLECTION + "dup.ics")),
        ):
            with self.subTest(additions=additions), self.assertRaises(CalendarError):
                response = multistatus(*additions)
                sink.list_resources()

    def test_create_writes_fixed_resource_once_and_returns_verified_readback(self):
        requests = []
        saved = b""

        def request(method, resource, headers, body):
            nonlocal saved
            requests.append(method)
            if method == "PUT":
                self.assertEqual((resource, headers), (RESOURCE, {"If-None-Match": "*"}))
                event, = events(body)
                self.assertEqual(value(event, "X-SUSTECH-ASSIGNMENT-ID"), MARKER)
                saved = body.replace(b"\r\n ", b"").replace(value(event, "UID").encode(), b"qq-rewritten-uid")
                return 201, {}, b""
            self.assertEqual(method, "REPORT")
            return 207, {}, appointment(PATH + RESOURCE, saved)

        returned = QQCalendarSink(request, COLLECTION).create_appointment(ITEM, MARKER)
        self.assertEqual(requests, ["PUT", "REPORT"])
        self.assertEqual((returned.resource, returned.marker, returned.current.starts_at),
                         (RESOURCE, MARKER, START))
        self.assertEqual(returned.qq_uid_hash, sha256(b"qq-rewritten-uid").hexdigest())

    def test_successful_put_with_unconfirmed_readback_stays_ambiguous(self):
        from ddl_assistant.calendar_sink import CreationRejected

        calls = []

        def request(method, resource, headers, body):
            calls.append(method)
            if method == "PUT":
                return 201, {}, b""
            return 207, {}, multistatus(row(PATH + RESOURCE, status=404))

        with self.assertRaises(CalendarError) as failure:
            QQCalendarSink(request, COLLECTION).create_appointment(ITEM, MARKER)
        self.assertNotIsInstance(failure.exception, CreationRejected)
        self.assertEqual(calls, ["PUT", "REPORT"])

    def test_readback_refuses_malformed_or_duplicate_assignment_markers(self):
        def request(method, resource, headers, body):
            return 207, {}, appointment(PATH + RESOURCE, raw)

        sink = QQCalendarSink(request, COLLECTION)
        for markers in (b"X-SUSTECH-ASSIGNMENT-ID:bogus\r\n", f"X-SUSTECH-ASSIGNMENT-ID:{MARKER}\r\n".encode() * 2):
            with self.subTest(markers=markers), self.assertRaises(CalendarError):
                raw = serialize(ITEM, "qq-known-uid").replace(b"END:VEVENT", markers + b"END:VEVENT")
                sink.read_appointment(ITEM)

    def test_only_explicit_rejections_are_safe_to_retry(self):
        from ddl_assistant.calendar_sink import CreationRejected

        def request(method, resource, headers, body):
            self.assertEqual(method, "PUT")
            return status, {}, b""

        sink = QQCalendarSink(request, COLLECTION)
        for status in (401, 403, 405, 415, 404, 409, 412, 503):
            with self.subTest(status=status):
                with self.assertRaises(CalendarError) as failure:
                    sink.create_appointment(ITEM, MARKER)
                self.assertEqual(isinstance(failure.exception, CreationRejected), status in (401, 403, 405, 415))

    def test_update_targets_the_confirmed_alternate_resource(self):
        alternate = "moved-by-qq.ics"
        raw = serialize(ITEM, "qq-known-uid")
        calls = []

        def request(method, resource, headers, body):
            nonlocal raw
            if method == "PUT":
                calls.append((resource, headers))
                raw = body
                return 204, {}, b""
            self.assertEqual(method, "REPORT")
            self.assertIn((PATH + alternate).encode(), body)
            return 207, {}, appointment(PATH + alternate, raw)

        sink = QQCalendarSink(request, COLLECTION, deadline_day=date(2027, 1, 2))
        before = sink.read_appointment(ITEM, alternate)
        changed = replace(ITEM, starts_at=START.replace(day=5))
        decision = sink.plan_deadline(before.current, changed)
        after = sink.update_appointment(decision, before)
        self.assertEqual(calls, [(alternate, {"If-Match": '"qq-tag"'})])
        self.assertEqual((after.current.starts_at, after.qq_uid_hash), (changed.starts_at, before.qq_uid_hash))

    def test_alternate_resource_uid_change_blocks_update_before_write(self):
        alternate = "moved-by-qq.ics"
        raw = serialize(ITEM, "qq-known-uid")

        def request(method, resource, headers, body):
            self.assertEqual(method, "REPORT")
            return 207, {}, appointment(PATH + alternate, raw)

        sink = QQCalendarSink(request, COLLECTION, deadline_day=date(2027, 1, 2))
        before = sink.read_appointment(ITEM, alternate)
        changed = replace(ITEM, starts_at=START.replace(day=5))
        decision = sink.plan_deadline(before.current, changed)
        raw = serialize(ITEM, "different-uid")
        with self.assertRaises(CalendarError):
            sink.update_appointment(decision, before)
