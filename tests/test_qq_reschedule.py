import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.sax.saxutils import escape
from ddl_assistant.blackboard_handshake import HandshakeCalendar
from ddl_assistant.blackboard_sync_state import FileSyncState, SyncRecord
from ddl_assistant.calendar_sink import QQCalendarSink, identity, serialize
from ddl_assistant.ical import events, timestamp, unescape, value
from sync_demo import CalendarError, stamp
from ddl_assistant.model import Candidate
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.reconcile import Decision
from tests.test_qq_handshake_gateway import multistatus, row


def t(day, hour=0):
    return datetime(2027, 1, day, hour, tzinfo=timezone.utc)


class QQRescheduleTests(unittest.TestCase):
    def sync(self, old, new, *, apply=True, etag='qq-tag', conflict=False, move_deadlines=True,
             existing_only=False, store=None, strip_version=False, returned_version=None):
        resource, uid = identity(new.key)
        self.puts = []
        raw = None
        if old and old.key == new.key:
            raw = serialize(old, uid).replace(b'\r\n ', b'').replace(uid.encode(), b'qq-uid')
            raw = raw.replace(b'END:VEVENT', b'DTEND:' + stamp(old.starts_at).encode() + b'\r\nDESCRIPTION:keep notes\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nDESCRIPTION:reminder\r\nEND:VALARM\r\nEND:VEVENT')
        self.after = raw
        self.strip_version = strip_version
        self.returned_version = returned_version
        def request(method, path, headers, body=None):
            if method == "PROPFIND":
                collection = "/calendar/sample/"
                members = [row(collection + resource)] if self.after is not None else []
                return 207, {}, multistatus(row(collection), *members)
            if method == "PUT":
                self.puts.append((path, headers, body))
                if conflict:
                    return 412, {}, b""
                self.after = body
                if self.strip_version:
                    self.after = b"\r\n".join(line for line in body.split(b"\r\n")
                                              if not line.startswith(b"X-SUSTECH-SOURCE-AT:"))
                elif self.returned_version:
                    self.after = b"\r\n".join(
                        b"X-SUSTECH-SOURCE-AT:" + stamp(self.returned_version).encode()
                        if line.startswith(b"X-SUSTECH-SOURCE-AT:") else line for line in body.split(b"\r\n"))
                return 204, {}, b""
            self.assertEqual(method, "REPORT")
            if self.after is None:
                contents = '<status>HTTP/1.1 404 Not Found</status>'
            else:
                contents = (f'<propstat><prop><getetag>{escape(etag)}</getetag>'
                            f'<c:calendar-data>{escape(self.after.decode())}</c:calendar-data>'
                            '</prop><status>HTTP/1.1 200 OK</status></propstat>')
            return 207, {}, (f'<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                            f'<response><href>/calendar/sample/{resource}</href>{contents}</response></multistatus>').encode()
        sink = QQCalendarSink(request, "https://dav.qq.com/calendar/sample/", deadline_day=date(2027, 1, 3),
                              move_deadlines=move_deadlines, existing_only=existing_only)
        self.qq = sink
        if store is not None:
            sink = HandshakeCalendar(sink, store, apply=apply)
        return run_pipeline({"blackboard":lambda:[new]}, sink=sink, apply=apply)

    def assignment(self, at):
        return Candidate("bb:term:example", "assignment", "CS101", "Homework example", at)

    def test_enriches_title_in_place_even_when_deadline_moves_are_disabled(self):
        bare = replace(self.assignment(t(4)), course_code="", blackboard_assignment_title="Homework example")
        labeled = replace(bare, course_code="CS101", title="课程 ｜ Homework example", starts_at=t(5))
        result = self.sync(bare, labeled, move_deadlines=False)
        self.assertEqual((result["update"], result["create"], result["errors"]), (1, 0, 0))
        self.assertEqual(len(self.puts), 1)
        (ev,) = events(self.after)
        self.assertEqual((value(ev, "UID"), unescape(value(ev, "SUMMARY"))), ("qq-uid", labeled.title))
        self.assertEqual(timestamp(ev, "DTSTART", timezone.utc), t(4))
        self.assertEqual(timestamp(ev, "DTEND", timezone.utc), t(4))
        self.assertIn(b"TRIGGER:-PT15M", self.after)
        repeat = self.sync(replace(labeled, starts_at=t(4)), labeled, move_deadlines=False)
        self.assertEqual((repeat["skip"], repeat["update"], repeat["create"]), (1, 0, 0))
        self.assertEqual(self.puts, [])

    def test_missing_map_does_not_undo_verified_title_during_reschedule(self):
        bare = replace(self.assignment(t(4)), title="- Homework example", course_code="",
                       blackboard_assignment_title="- Homework example")
        labeled = replace(bare, course_code="CS101", title="课程 ｜ Homework example")
        result = self.sync(labeled, replace(bare, starts_at=t(5)))
        self.assertEqual((result["update"], result["create"], result["errors"]), (1, 0, 0))
        (ev,) = events(self.after)
        self.assertEqual(unescape(value(ev, "SUMMARY")), labeled.title)
        self.assertEqual(timestamp(ev, "DTSTART", timezone.utc), t(5))

    def test_older_explicit_revision_does_not_reverse_qq_deadline(self):
        old = replace(self.assignment(t(4)), source_at=t(3), explicit_revision=True)
        stale = replace(old, starts_at=t(6), source_at=t(2))
        result = self.sync(old, stale)
        self.assertEqual((result["skip"], result["update"], result["errors"]), (1, 0, 0))
        self.assertEqual(self.puts, [])

    def test_newer_unchanged_deadline_persists_version_across_handshake_runs(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, source_at=t(5))
        stale = replace(old, starts_at=t(12), source_at=t(4))
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            result = self.sync(old, latest, store=store)
            self.assertEqual((result["advance"], result["errors"]), (1, 0))
            self.assertEqual(self.puts, [])
            self.assertEqual(next(iter(store.snapshot().values())).source_at, t(5).isoformat())
            for item in (latest, stale):
                sink = HandshakeCalendar(self.qq, store, apply=True)
                result = run_pipeline({"blackboard": lambda: [item]}, sink, apply=True)
                self.assertEqual((result["skip"], result["errors"]), (1, 0))
        event, = events(self.after)
        self.assertEqual(value(event, "X-SUSTECH-SOURCE-AT"), "20270103T000000Z")
        self.assertEqual(value(event, "DTSTART"), "20270110T000000Z")
        self.assertEqual((value(event, "UID"), value(event, "SEQUENCE")), ("qq-uid", "0"))
        self.assertIn(b"TRIGGER:-PT15M", self.after)
        self.assertEqual(len(self.puts), 0)

    def test_conflicting_deadline_with_equal_or_lost_version_is_reviewed(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        for source_at in (old.source_at, None):
            with self.subTest(source_at=source_at):
                result = self.sync(old, replace(old, starts_at=t(12), source_at=source_at))
                self.assertEqual((result["review"], result["errors"], len(self.puts)), (1, 0, 0))

    def test_title_update_while_moves_disabled_leaves_revision_eligible(self):
        old = replace(self.assignment(t(10)), source_at=t(3), course_code="",
                      blackboard_assignment_title="Homework example")
        latest = replace(old, source_at=t(5), starts_at=t(12), course_code="CS101",
                         title="CS101 ｜ Homework example")
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            result = self.sync(old, latest, move_deadlines=False, store=store)
            self.assertEqual((result["update"], result["errors"]), (1, 0))
            self.assertEqual(self.qq.get(latest).source_at, t(3))
            self.qq.move_deadlines = True
            sink = HandshakeCalendar(self.qq, store, apply=True)
            result = run_pipeline({"blackboard": lambda: [latest]}, sink, apply=True)
            self.assertEqual((result["update"], result["errors"]), (1, 0))
        saved = self.qq.get(latest)
        self.assertEqual((saved.source_at, saved.starts_at), (t(5), t(12)))

    def test_stripped_version_reports_failure_then_retry_repairs_metadata(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        for deadline in (t(10), t(12)):
            with self.subTest(deadline=deadline):
                latest = replace(old, source_at=t(5), starts_at=deadline)
                result = self.sync(old, latest, strip_version=True)
                self.assertEqual((result["advance"], result["update"], result["errors"]), (0, 0, 1))
                self.strip_version = False
                recovered = run_pipeline({"blackboard": lambda: [latest]}, self.qq, apply=True)
                self.assertEqual((recovered["advance"], recovered["errors"]), (1, 0))
                self.assertEqual(self.qq.get(latest).source_at, t(5))

    def test_skipped_or_reviewed_notice_blocks_intermediate_replay_after_restart(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, starts_at=t(16), source_at=t(5))
        stale = replace(old, starts_at=t(14), source_at=t(4))
        for enabled in (True, False):
            with self.subTest(moves=enabled), TemporaryDirectory() as directory:
                store = FileSyncState(Path(directory) / "state.json", "a" * 64)
                store.initialize({})
                proposal = replace(latest, title="Other title") if enabled else latest
                first = self.sync(old, proposal, store=store, move_deadlines=enabled)
                self.assertEqual(first["review" if enabled else "skip"], 1)
                replay = self.sync(old, stale, store=store)
                self.assertEqual((replay["skip"], self.puts), (1, []))
                final = self.sync(old, latest, store=store)
                self.assertEqual((final["update"], self.qq.get(latest).starts_at), (1, t(16)))

    def test_unresolved_qq_write_remains_visible_with_stale_or_missing_feed(self):
        for versioned in (True, False):
            with self.subTest(versioned=versioned), TemporaryDirectory() as directory:
                store = FileSyncState(Path(directory) / "state.json", "a" * 64)
                store.initialize({})
                old = replace(self.assignment(t(10)), source_at=t(3) if versioned else None)
                latest = replace(old, starts_at=t(16), source_at=t(5) if versioned else None)
                self.assertEqual(self.sync(old, latest, store=store, conflict=True)["errors"], 1)
                restarted = HandshakeCalendar(self.qq, store, apply=True)
                if versioned:
                    stale = replace(old, source_at=t(4))
                    self.assertEqual(run_pipeline({"blackboard": lambda: [stale]}, restarted, True)["skip"], 1)
                self.assertEqual(restarted.finish()["confirmation_errors"], 1)
                self.assertTrue(next(iter(store.snapshot().values())).write_unconfirmed)
                if not versioned:
                    self.sync(replace(latest, source_at=t(8)), latest, apply=False)
                    self.assertEqual(HandshakeCalendar(self.qq, store, apply=True).finish()["confirmation_errors"], 1)
                self.sync(replace(latest, source_at=None), latest, apply=False)
                self.assertEqual(HandshakeCalendar(self.qq, store, apply=True).finish()["confirmation_errors"], 0)
                self.assertFalse(next(iter(store.snapshot().values())).write_unconfirmed)

    def test_calendar_read_outage_does_not_forget_the_latest_blackboard_notice(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, starts_at=t(16), source_at=t(5))
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            self.assertEqual(self.sync(old, old, store=store)["skip"], 1)
            with patch.object(self.qq, "request", side_effect=CalendarError("temporarily unavailable")):
                sink = HandshakeCalendar(self.qq, store, apply=True)
                self.assertEqual(run_pipeline({"blackboard": lambda: [latest]}, sink, True)["errors"], 1)
            stale = replace(old, starts_at=t(14), source_at=t(4))
            self.assertEqual(self.sync(old, stale, store=store)["skip"], 1)
            self.assertEqual(self.puts, [])

    def test_handshake_accepts_stripped_version_without_rewriting_or_replaying(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, starts_at=t(12), source_at=t(5))
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            result = self.sync(old, latest, store=store, strip_version=True)
            self.assertEqual((result["update"], result["errors"], self.qq.get(latest).starts_at), (1, 0, t(12)))
            for version in (t(4), None):
                replay = replace(old, source_at=version)
                sink = HandshakeCalendar(self.qq, store, apply=True)
                result = run_pipeline({"blackboard": lambda: [replay]}, sink, apply=True)
                self.assertEqual((result["errors"], len(self.puts), self.qq.get(latest).starts_at),
                                 (0, 1, t(12)))
            sink = HandshakeCalendar(self.qq, store, apply=True)
            result = run_pipeline({"blackboard": lambda: [latest]}, sink, apply=True)
            self.assertEqual((result["skip"], self.qq.get(latest).source_at, len(self.puts)), (1, None, 1))

    def test_handshake_retries_wrong_explicit_qq_version_after_restart(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, starts_at=t(12), source_at=t(5))
        for incorrect in (t(4), t(6)):
            with self.subTest(incorrect=incorrect), TemporaryDirectory() as directory:
                store = FileSyncState(Path(directory) / "state.json", "a" * 64)
                store.initialize({})
                first = self.sync(old, latest, store=store, returned_version=incorrect)
                self.assertEqual((first["errors"], first["update"]), (1, 0))
                sink = HandshakeCalendar(self.qq, store, apply=True)
                retry = run_pipeline({"blackboard": lambda: [latest]}, sink, apply=True)
                self.assertEqual((retry["errors"], retry["skip"], retry["advance"]), (1, 0, 0))
                record, = store.snapshot().values()
                self.assertEqual((record.source_at, record.write_unconfirmed), (t(5).isoformat(), True))
                self.assertEqual(HandshakeCalendar(self.qq, store, apply=True).finish()["confirmation_errors"], 1)
                self.returned_version = None
                # If QQ reports a higher revision, a matching source notice must corroborate it.
                source = latest if incorrect < t(5) else replace(latest, source_at=incorrect)
                restored = run_pipeline({"blackboard": lambda: [source]},
                                        HandshakeCalendar(self.qq, store, apply=True), apply=True)
                self.assertEqual(restored["errors"], 0)
                record, = store.snapshot().values()
                self.assertEqual((record.write_unconfirmed, record.source_at), (False, source.source_at.isoformat()))

    def test_finish_acknowledges_updated_fields_without_a_source_after_a_lost_readback(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, starts_at=t(12), source_at=t(5))
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            self.assertEqual(self.sync(old, latest, store=store, conflict=True)["errors"], 1)
            # Later the readback shows the requested fields, with the QQ version stripped.
            self.sync(replace(latest, source_at=None), latest, apply=False)
            self.assertEqual(HandshakeCalendar(self.qq, store, apply=True).finish()["confirmation_errors"], 0)
            self.assertFalse(next(iter(store.snapshot().values())).write_unconfirmed)

    def test_preview_uses_observed_qq_revision_to_plan_the_same_title_update(self):
        saved = replace(self.assignment(t(12)), title="Lab", source_at=t(5))
        mapped = replace(saved, title="CS101 ｜ Lab", blackboard_assignment_title="Lab", source_at=None)
        resource, _ = identity(mapped.key)
        key = sha256(mapped.key.encode()).hexdigest()
        stored = SyncRecord("confirmed", resource=resource, qq_uid_hash=sha256(b"qq-uid").hexdigest(),
                            source_at=t(3).isoformat(), source_due_at=t(10).isoformat())
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({key: stored})
            preview = self.sync(saved, mapped, store=store, apply=False)
            self.assertEqual((preview["update"], self.puts, store.snapshot()[key]), (1, [], stored))
            applied = self.sync(saved, mapped, store=store)
            self.assertEqual((applied["update"], len(self.puts)), (1, 1))

    def test_finish_confirms_latest_recorded_due_only_after_lost_reschedule(self):
        saved = replace(self.assignment(t(12)), source_at=t(5))
        key = sha256(saved.key.encode()).hexdigest()
        resource, _ = identity(saved.key)
        pending = SyncRecord("pending", due_at=t(10).isoformat(), resource=resource,
                             source_at=t(5).isoformat(), source_due_at=t(12).isoformat())
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({key: pending})
            for seen in (replace(saved, starts_at=t(10)), replace(saved, source_at=t(4)),
                         replace(saved, source_at=t(6), starts_at=t(14))):
                self.sync(seen, seen, apply=False)
                recovery = HandshakeCalendar(self.qq, store, apply=True).finish()
                self.assertEqual((recovery["pending_confirmation"], store.snapshot()[key]), (1, pending))
            self.sync(replace(saved, source_at=None), saved, apply=False)
            recovery = HandshakeCalendar(self.qq, store, apply=True).finish()
            self.assertEqual((recovery["pending_confirmation"], recovery["creation_confirmed"]), (0, 1))
            self.assertEqual(store.snapshot()[key].source_at, t(5).isoformat())

    def test_handshake_blocks_intermediate_revision_after_unapplied_put(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        latest = replace(old, starts_at=t(12), source_at=t(5))
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            self.assertEqual(self.sync(old, latest, store=store, conflict=True)["errors"], 1)
            between = replace(old, starts_at=t(11), source_at=t(4))
            result = self.sync(old, between, store=store)
            self.assertEqual((result["skip"], len(self.puts)), (1, 0))
            result = self.sync(old, latest, store=store)
            self.assertEqual((result["update"], self.qq.get(latest).starts_at), (1, t(12)))

    def test_title_can_be_enriched_with_moves_disabled_after_a_failed_reschedule(self):
        old = replace(self.assignment(t(10)), source_at=t(3), course_code="",
                      blackboard_assignment_title="Homework example")
        delayed = replace(old, starts_at=t(12), source_at=t(5))
        labeled = replace(delayed, course_code="CS101", title="CS101 ｜ Homework example")
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            self.assertEqual(self.sync(old, delayed, store=store, conflict=True)["errors"], 1)
            result = self.sync(old, labeled, store=store, move_deadlines=False)
            self.assertEqual((result["update"], self.qq.get(labeled).starts_at), (1, t(10)))
            self.qq.move_deadlines = True
            sink = HandshakeCalendar(self.qq, store, apply=True)
            result = run_pipeline({"blackboard": lambda: [labeled]}, sink, apply=True)
            self.assertEqual((result["update"], self.qq.get(labeled).starts_at), (1, t(12)))

    def test_handshake_retains_a_higher_revision_observed_on_qq_only_when_applying(self):
        saved = replace(self.assignment(t(14)), source_at=t(7))
        replay = replace(saved, starts_at=t(12), source_at=t(6))
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            result = self.sync(saved, replay, apply=False, store=store)
            self.assertEqual((result["skip"], store.snapshot()), (1, {}))
            self.assertEqual(self.sync(saved, replay, store=store)["skip"], 1)
            result = self.sync(replace(saved, source_at=None), replay, store=store)
            self.assertEqual((result["skip"], self.puts), (1, []))

    def test_handshake_create_can_be_verified_with_missing_source_version(self):
        item = replace(self.assignment(t(10)), source_at=t(3))
        self.sync(None, item, apply=False, strip_version=True)
        marker = sha256(item.key.encode()).hexdigest()
        saved = self.qq.create_appointment(item, marker)
        self.assertEqual((saved.current.starts_at, saved.current.source_at, saved.marker), (t(10), None, marker))

    def test_version_only_write_respects_concurrent_change(self):
        old = replace(self.assignment(t(10)), source_at=t(3))
        result = self.sync(old, replace(old, source_at=t(5)), conflict=True)
        self.assertEqual((result["errors"], result["advance"], len(self.puts)), (1, 0, 1))
        self.assertEqual(self.qq.get(old).source_at, t(3))

    def test_moves_existing_at_beijing_midnight_preserving_uid_and_alarm(self):
        a = self.assignment(t(2, 16))  # Jan 3 00:00 Beijing
        result = self.sync(a, replace(a, starts_at=t(5)))
        self.assertEqual((result["update"],result["create"],result["errors"]),(1,0,0))
        self.assertEqual(len(self.puts),1)
        self.assertEqual(self.puts[0][:2],(identity(a.key)[0],{"If-Match":'"qq-tag"'}))
        (ev,) = events(self.after)
        self.assertEqual((value(ev,"UID"),value(ev,"SEQUENCE")),("qq-uid","1"))
        self.assertEqual(timestamp(ev,"DTEND",timezone.utc),t(5))
        self.assertIn(b"DESCRIPTION:keep notes",self.after)
        self.assertIn(b"TRIGGER:-PT15M",self.after)

    def test_yesterday_moves_to_future_in_original_qq_event(self):
        a = self.assignment(t(2,15))
        extended = replace(a, starts_at=t(5))
        result = self.sync(a, extended)
        self.assertEqual((result["update"], result["create"], result["errors"]), (1, 0, 0))
        self.assertEqual(self.puts[0][:2], (identity(a.key)[0], {"If-Match": '"qq-tag"'}))
        event, = events(self.after)
        self.assertEqual((value(event, "UID"), timestamp(event, "DTSTART", timezone.utc)), ("qq-uid", t(5)))
        self.assertIn(b"TRIGGER:-PT15M", self.after)
        result = self.sync(a, extended, move_deadlines=False)
        self.assertEqual((result["skip"], self.puts), (1, []))

    def test_future_to_yesterday_and_new_yesterday_are_left_alone(self):
        a = self.assignment(t(4))
        for old in (None,a):
            result = self.sync(old, replace(a,starts_at=t(2,15)))
            self.assertEqual((result["skip"],result["update"],result["create"]),(1,0,0))
            self.assertFalse(self.puts)

    def test_same_title_different_id_is_created_not_overwritten(self):
        a = self.assignment(t(4))
        new = replace(a,key="bb:term:other",starts_at=t(5))
        result = self.sync(a,new)
        self.assertEqual((result["create"],result["update"],result["errors"]),(1,0,0))
        self.assertEqual(self.puts[0][:2],(identity(new.key)[0],{"If-None-Match":"*"}))

    def test_existing_only_reviews_missing_assignment_and_updates_existing(self):
        old = self.assignment(t(4))
        new = replace(old, starts_at=t(5))
        for apply in (False, True):
            with self.subTest(apply=apply):
                result = self.sync(None, new, apply=apply, existing_only=True)
                self.assertEqual((result["review"], result["create"], result["errors"]), (1, 0, 0))
                self.assertEqual(self.puts, [])
        result = self.sync(old, new, existing_only=True)
        self.assertEqual((result["update"], result["create"], result["errors"]), (1, 0, 0))
        self.assertEqual(self.puts[0][:2], (identity(new.key)[0], {"If-Match": '"qq-tag"'}))

    def test_existing_only_refuses_direct_create_decision_before_calendar_io(self):
        def request(*args, **kwargs):
            self.fail("Existing-only create reached calendar I/O")

        sink = QQCalendarSink(request, "https://dav.qq.com/calendar/sample/", existing_only=True)
        with self.assertRaises(CalendarError):
            sink.apply(Decision("create", self.assignment(t(4))))

    def test_preview_predicts_update_but_does_not_write(self):
        a = self.assignment(t(4))
        result = self.sync(a,replace(a,starts_at=t(5)),apply=False)
        self.assertEqual((result["update"],result["errors"]),(1,0))
        self.assertFalse(self.puts)

    def test_unmatched_title_and_weak_tag_are_not_overwritten(self):
        a = self.assignment(t(4))
        result = self.sync(a,replace(a,starts_at=t(5),title="Unmatched homework"))
        self.assertEqual(result["review"],1)
        self.assertFalse(self.puts)
        result = self.sync(a,replace(a,starts_at=t(5)),etag='W/"weak"')
        self.assertEqual(result["errors"],1)
        self.assertFalse(self.puts)

    def test_concurrent_change_fails_without_retry(self):
        a = self.assignment(t(4))
        result = self.sync(a,replace(a,starts_at=t(5)),conflict=True)
        self.assertEqual((result["errors"],result["update"],len(self.puts)),(1,0,1))
