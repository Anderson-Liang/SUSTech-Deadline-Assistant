import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from ddl_assistant.blackboard_handshake import HandshakeCalendar, _visible_hash
from ddl_assistant.blackboard_sync_state import FileSyncState, StateError, SyncRecord
from ddl_assistant.calendar_sink import CreationRejected, QQCalendarSink, identity
from ddl_assistant.model import Candidate
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.sources.blackboard import BlackboardBatch
from sync_demo import CalendarError


DUE = datetime(2027, 1, 10, 8, tzinfo=timezone.utc)
ASSIGNMENT = Candidate("bb:term:known", "assignment", "CS101", "CS ｜ Lab", DUE,
                       blackboard_assignment_title="Lab")
RESOURCE = identity(ASSIGNMENT.key)[0]
KEY = sha256(ASSIGNMENT.key.encode()).hexdigest()
UID_HASH = sha256(b"calendar-assigned-uid").hexdigest()


class CalendarFixture:
    existing_only = False
    deadline_day = date(2027, 1, 1)

    def __init__(self, store):
        self.store = store
        self.appointments = {}
        self.created = 0
        self.reads = []
        self.updated = []
        self.fail_after_send = False
        self.reject_create = False
        self.hidden = False
        self.listed_but_missing = ()
        self.planner = QQCalendarSink(None, "https://dav.qq.com/calendar/example/", deadline_day=self.deadline_day)

    def read_appointment(self, item, resource=None):
        resource = resource or identity(item.key)[0]
        self.reads.append(resource)
        appointment = None if self.hidden else self.appointments.get(resource)
        if appointment:
            current = replace(item, starts_at=appointment.current.starts_at, title=appointment.current.title,
                              source_at=appointment.current.source_at)
            return SimpleNamespace(**{**vars(appointment), "current": current})
        return None

    def list_resources(self):
        return () if self.hidden else (*self.appointments, *self.listed_but_missing)

    def plan_deadline(self, old, item):
        return self.planner.plan_deadline(old, item)

    def create_appointment(self, item, marker):
        if self.store.snapshot()[marker].status != "pending":
            raise AssertionError("The pending record must be durable before the request")
        self.created += 1
        if self.reject_create:
            raise CreationRejected("Request rejected before write")
        appointment = self.add(item, identity(item.key)[0], marker)
        if self.fail_after_send:
            raise CalendarError("Response lost")
        return appointment

    def update_appointment(self, decision, expected):
        self.updated.append(expected.resource)
        return self.add(decision.item, expected.resource, expected.marker)

    def add(self, item, resource=RESOURCE, marker=None, qq_uid_hash=None):
        if qq_uid_hash is None:
            qq_uid_hash = UID_HASH if item.key == ASSIGNMENT.key else sha256(("qq:" + item.key).encode()).hexdigest()
        appointment = SimpleNamespace(current=item, resource=resource, marker=marker,
                                      qq_uid_hash=qq_uid_hash, etag='"version"', body=b"")
        self.appointments[resource] = appointment
        return appointment


class HandshakeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FileSyncState(Path(directory.name) / "state.json", "a" * 64)
        self.calendar = CalendarFixture(self.store)

    def run_sync(self, items=(ASSIGNMENT,), *, apply=True):
        sink = HandshakeCalendar(self.calendar, self.store, apply=apply)
        summary = run_pipeline({"blackboard": lambda: items}, sink=sink, apply=apply)
        return {**summary, **sink.finish()}

    def test_new_assignment_is_acknowledged_after_qq_readback(self):
        self.store.initialize({})
        result = self.run_sync()
        self.assertEqual((result["create"], result["creation_confirmed"], self.calendar.created), (1, 1, 1))
        self.assertEqual((result["blackboard_source_read"], result["blackboard_candidates"],
                          result["blackboard_qq_writes"]), (1, 1, 1))
        self.assertEqual(self.store.snapshot()[KEY].status, "confirmed")
        repeated = self.run_sync()
        self.assertEqual((repeated["skip"], repeated["blackboard_qq_writes"]), (1, 0))
        self.assertEqual(self.calendar.created, 1)

    def test_lost_create_response_is_recovered_without_second_create(self):
        self.store.initialize({})
        self.calendar.fail_after_send = True
        self.assertEqual(self.run_sync()["pending_confirmation"], 1)
        self.assertEqual(self.store.snapshot()[KEY].status, "pending")
        result = self.run_sync()
        self.assertEqual((result["creation_confirmed"], result["pending_confirmation"], self.calendar.created),
                         (1, 0, 1))

    def test_versioned_creation_waits_for_the_expected_revision_after_a_lost_response(self):
        self.store.initialize({})
        latest = replace(ASSIGNMENT, source_at=DUE.replace(day=5))
        self.calendar.fail_after_send = True
        self.assertEqual(self.run_sync((latest,))["pending_confirmation"], 1)
        self.calendar.add(replace(latest, source_at=DUE.replace(day=4)), marker=KEY)
        self.assertEqual(self.run_sync(())["pending_confirmation"], 1)
        stale = replace(latest, starts_at=DUE.replace(day=12), source_at=DUE.replace(day=4))
        result = self.run_sync((stale,))
        self.assertEqual((result["skip"], result["pending_confirmation"], self.calendar.updated), (1, 1, []))
        self.calendar.add(replace(latest, source_at=None), marker=KEY)
        result = self.run_sync((latest,))
        self.assertEqual((result["skip"], result["creation_confirmed"], self.calendar.created), (1, 1, 1))

    def test_bootstrap_and_rebinding_retain_qq_revision_after_it_disappears(self):
        latest = replace(ASSIGNMENT, source_at=DUE.replace(day=5))
        self.calendar.add(latest, marker=KEY)
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap((ASSIGNMENT,)), 1)
        self.calendar.appointments.clear()
        self.calendar.add(ASSIGNMENT, "moved.ics", marker=KEY)
        replay = replace(latest, starts_at=DUE.replace(day=12), source_at=DUE.replace(day=4))
        self.assertEqual(self.run_sync((replay,))["skip"], 1)
        self.assertEqual((self.store.snapshot()[KEY].resource, self.calendar.updated), ("moved.ics", []))

    def test_pending_record_with_no_visible_event_is_rechecked_every_run(self):
        self.store.initialize({KEY: SyncRecord("pending", due_at=DUE.isoformat(), resource=RESOURCE)})
        for _ in range(2):
            self.calendar.reads.clear()
            result = self.run_sync()
            self.assertIn(RESOURCE, self.calendar.reads)
            self.assertEqual((result["review"], result["pending_confirmation"], self.calendar.created), (1, 1, 0))

    def test_pending_record_can_be_confirmed_when_assignment_leaves_feed(self):
        self.store.initialize({KEY: SyncRecord("pending", due_at=DUE.isoformat(), resource=RESOURCE)})
        self.calendar.add(ASSIGNMENT, marker=KEY)
        result = self.run_sync(())
        self.assertEqual((result["creation_confirmed"], result["pending_confirmation"], self.calendar.created), (1, 0, 0))

    def test_pending_record_can_be_confirmed_at_another_path_with_unchanged_client_uid(self):
        self.store.initialize({KEY: SyncRecord("pending", due_at=DUE.isoformat(), resource=RESOURCE)})
        client_uid_hash = sha256(identity(ASSIGNMENT.key)[1].encode()).hexdigest()
        self.calendar.add(ASSIGNMENT, "moved.ics", qq_uid_hash=client_uid_hash)
        result = self.run_sync()
        self.assertEqual((result["creation_confirmed"], result["pending_confirmation"], self.calendar.created), (1, 0, 0))
        self.assertEqual(self.store.snapshot()[KEY].resource, "moved.ics")

    def test_definitive_rejection_can_be_retried_after_another_inventory_check(self):
        self.store.initialize({})
        self.calendar.reject_create = True
        self.assertEqual(self.run_sync()["errors"], 1)
        self.assertEqual(self.store.snapshot()[KEY].status, "retryable")
        self.assertFalse(self.calendar.appointments)
        self.calendar.reject_create = False
        self.assertEqual(self.run_sync()["creation_confirmed"], 1)
        self.assertEqual((self.calendar.created, len(self.calendar.appointments)), (2, 1))

    def test_confirmed_record_is_not_recreated_after_false_absence(self):
        self.store.initialize({KEY: SyncRecord("confirmed", resource=RESOURCE, qq_uid_hash=UID_HASH)})
        self.calendar.add(ASSIGNMENT)
        self.calendar.hidden = True
        result = self.run_sync()
        self.assertEqual((result["review"], self.calendar.created), (1, 0))
        self.assertEqual(self.store.snapshot()[KEY].status, "confirmed")

    def test_qq_uid_finds_alternate_resource_for_in_place_update(self):
        self.store.initialize({KEY: SyncRecord("confirmed", resource=RESOURCE, qq_uid_hash=UID_HASH)})
        self.calendar.add(ASSIGNMENT, "moved.ics")
        moved = replace(ASSIGNMENT, starts_at=DUE.replace(day=12))
        result = self.run_sync((moved,))
        self.assertEqual((result["update"], self.calendar.updated, self.calendar.created), (1, ["moved.ics"], 0))
        self.assertEqual(self.store.snapshot()[KEY].resource, "moved.ics")

    def test_duplicate_markers_block_only_the_ambiguous_assignment(self):
        self.store.initialize({})
        self.assertEqual(self.run_sync()["create"], 1)
        self.calendar.add(ASSIGNMENT, "copy.ics", marker=KEY, qq_uid_hash="c" * 64)
        independent = replace(ASSIGNMENT, key="bb:term:other")
        result = self.run_sync([replace(ASSIGNMENT, starts_at=DUE.replace(day=12)), independent])
        self.assertEqual((result["review"], result["create"], result["update"], result["errors"]), (1, 1, 0, 0))
        self.assertEqual(self.calendar.updated, [])

    def test_bootstrap_recognizes_stale_qq_date_then_updates_the_same_event(self):
        old = replace(ASSIGNMENT, source_at=DUE.replace(day=2))
        revised = replace(old, starts_at=DUE.replace(day=14), source_at=DUE.replace(day=4))
        independent = replace(ASSIGNMENT, key="bb:term:other")
        self.calendar.add(old, marker=KEY)
        sink = HandshakeCalendar(self.calendar, self.store)
        self.assertEqual(sink.bootstrap((revised, independent)), 1)
        self.assertEqual((self.calendar.updated, self.calendar.created), ([], 0))
        replay = replace(old, source_at=DUE.replace(day=3), starts_at=DUE.replace(day=11))
        self.assertEqual(self.run_sync([replay])["skip"], 1)
        result = self.run_sync([revised, independent])
        self.assertEqual((result["update"], result["create"], result["errors"]), (1, 1, 0))
        self.assertEqual(self.calendar.updated, [RESOURCE])

    def test_bootstrap_keeps_equal_revision_conflict_out_of_independent_sync(self):
        old = replace(ASSIGNMENT, source_at=DUE.replace(day=2))
        revised = replace(old, starts_at=DUE.replace(day=14))
        self.calendar.add(old, marker=KEY)
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap((revised,)), 1)
        independent = replace(ASSIGNMENT, key="bb:term:other")
        result = self.run_sync([revised, independent])
        self.assertEqual((result["review"], result["create"], result["update"], result["errors"]), (1, 1, 0, 0))

    def test_bootstrap_isolates_duplicate_resources_from_an_independent_assignment(self):
        self.calendar.add(ASSIGNMENT, marker=KEY)
        self.calendar.add(ASSIGNMENT, "copy.ics", marker=KEY, qq_uid_hash="c" * 64)
        independent = replace(ASSIGNMENT, key="bb:term:other")
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT, independent]), 0)
        self.assertEqual((self.calendar.updated, self.calendar.created), ([], 0))
        result = self.run_sync([ASSIGNMENT, independent])
        self.assertEqual((result["review"], result["create"], result["errors"]), (1, 1, 0))

    def test_recognizable_unmarked_copy_does_not_block_an_independent_new_assignment(self):
        self.calendar.add(ASSIGNMENT, marker=KEY)
        self.calendar.add(ASSIGNMENT, "copy.ics", qq_uid_hash=UID_HASH)
        independent = replace(ASSIGNMENT, key="bb:term:other")
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT, independent]), 0)
        result = self.run_sync([ASSIGNMENT, independent])
        self.assertEqual((result["review"], result["create"], result["errors"]), (1, 1, 0))

    def test_canonical_path_and_foreign_marker_cannot_bind_either_assignment(self):
        self.store.initialize({})
        other = replace(ASSIGNMENT, key="bb:term:other")
        self.calendar.add(ASSIGNMENT, RESOURCE, marker=sha256(other.key.encode()).hexdigest())
        result = self.run_sync([ASSIGNMENT, replace(other, starts_at=DUE.replace(day=12))])
        self.assertEqual((result["review"], result["update"], self.calendar.updated), (2, 0, []))

    def test_duplicate_withdrawn_assignment_never_blocks_an_independent_creation(self):
        self.calendar.add(ASSIGNMENT, marker=KEY)
        self.calendar.add(ASSIGNMENT, "copied.ics", marker=KEY, qq_uid_hash="b" * 64)
        independent = replace(ASSIGNMENT, key="bb:term:independent")
        batch = BlackboardBatch(candidates=[independent], withdrawn={ASSIGNMENT.key: DUE.replace(day=2)})
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap(batch), 0)
        self.assertEqual(self.run_sync(batch)["create"], 1)
        self.calendar.appointments.pop(RESOURCE)
        self.calendar.appointments.pop("copied.ics")
        later = replace(ASSIGNMENT, source_at=DUE.replace(day=4))
        self.assertEqual(self.run_sync([later])["review"], 1)
        self.assertEqual(self.calendar.created, 1)

    def test_empty_calendar_bootstrap_allows_first_apply_and_deduplicates(self):
        sink = HandshakeCalendar(self.calendar, self.store)
        self.assertEqual(sink.bootstrap((ASSIGNMENT,)), 0)
        self.assertEqual(self.store.snapshot(), {})
        self.assertEqual(self.calendar.created, 0)
        self.assertEqual(self.run_sync()["creation_confirmed"], 1)
        self.assertEqual(self.run_sync()["skip"], 1)
        self.assertEqual(self.calendar.created, 1)

    def test_partial_bootstrap_creates_only_the_seventh_assignment(self):
        existing = [replace(ASSIGNMENT, key=f"bb:term:{i}") for i in range(6)]
        for i, item in enumerate(existing):
            resource, uid = identity(item.key)
            # The first legacy appointment moved but retained its original UID.
            self.calendar.add(item, "moved.ics" if i == 0 else resource,
                              qq_uid_hash=sha256(uid.encode()).hexdigest())
        # Identical titles and due dates on different, proven IDs are allowed.
        items = [ASSIGNMENT, *existing]
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap(items), 6)
        self.assertEqual((len(self.store.snapshot()), self.calendar.created), (6, 0))
        first = self.run_sync(items)
        self.assertEqual((first["creation_confirmed"], first["skip"], first["errors"]), (1, 6, 0))
        second = self.run_sync(items)
        self.assertEqual((second["skip"], second["errors"], self.calendar.created), (7, 0, 1))

    def test_returning_assignment_cannot_duplicate_an_unidentified_qq_event(self):
        original = replace(ASSIGNMENT, key="bb:term:temporarily-missing", title="Other lab")
        self.calendar.add(ASSIGNMENT)
        self.calendar.add(original, "qq-legacy.ics", qq_uid_hash="b" * 64)
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT]), 1)
        changed = replace(ASSIGNMENT, starts_at=DUE.replace(day=11))
        returned = replace(original, starts_at=DUE.replace(day=12))
        result = self.run_sync([returned, changed])
        self.assertEqual((result["review"], result["update"], self.calendar.created), (1, 1, 0))
        self.assertEqual(len(self.calendar.appointments), 2)

    def test_bootstrap_remembers_version_of_a_proven_missing_active_assignment(self):
        latest = replace(ASSIGNMENT, source_at=DUE.replace(day=5))
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap([latest]), 0)
        record = self.store.snapshot()[KEY]
        self.assertEqual((record.status, record.source_at, record.source_due_at),
                         ("observed", latest.source_at.isoformat(), DUE.isoformat()))
        for revision in (DUE.replace(day=4), None):
            result = self.run_sync([replace(latest, source_at=revision, starts_at=DUE.replace(day=11))])
            self.assertEqual((result["create"], result["errors"], self.calendar.created), (0, 0, 0))
        self.assertEqual(self.run_sync([latest])["creation_confirmed"], 1)
        self.assertEqual(self.run_sync([latest])["skip"], 1)

    def test_conflicting_active_deadlines_at_one_revision_fence_both_versions(self):
        latest = replace(ASSIGNMENT, source_at=DUE.replace(day=5))
        HandshakeCalendar(self.calendar, self.store).bootstrap([latest])
        disputed = replace(latest, starts_at=DUE.replace(day=11))
        self.assertEqual(self.run_sync([disputed])["review"], 1)
        self.assertIsNone(self.store.snapshot()[KEY].source_due_at)
        self.assertEqual(self.run_sync([latest])["review"], 1)
        self.assertEqual(self.calendar.created, 0)
        self.assertEqual(self.run_sync([replace(latest, source_at=DUE.replace(day=6))])["create"], 1)

    def test_cancellation_only_bootstrap_fences_replay_and_allows_later_reactivation(self):
        cancelled_at = DUE.replace(day=5)
        batch = BlackboardBatch(withdrawn={ASSIGNMENT.key: cancelled_at})
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap(batch), 0)
        self.assertEqual((self.store.snapshot()[KEY].status, self.store.snapshot()[KEY].source_due_at),
                         ("observed", None))
        for revision in (DUE.replace(day=4), cancelled_at, None):
            result = self.run_sync([replace(ASSIGNMENT, source_at=revision)])
            self.assertEqual((result["create"], result["errors"], self.calendar.created), (0, 0, 0))
        self.assertEqual(self.run_sync([replace(ASSIGNMENT, source_at=DUE.replace(day=6))])["create"], 1)

    def test_mixed_bootstrap_preserves_withdrawn_qq_event_and_creates_independent_assignment(self):
        version = DUE.replace(day=5)
        cancelled = replace(ASSIGNMENT, source_at=version)
        self.calendar.add(cancelled)
        active = replace(ASSIGNMENT, key="bb:term:other", title="Another lab", source_at=version)
        batch = BlackboardBatch(candidates=[active], review=[cancelled.key], withdrawn={cancelled.key: version})
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap(batch), 1)
        result = self.run_sync(batch)
        self.assertEqual((result["create"], result["review"], result["errors"]), (1, 1, 0))
        self.assertEqual((self.calendar.updated, len(self.calendar.appointments)), ([], 2))
        self.assertEqual(self.run_sync([cancelled])["review"], 1)

    def test_equal_version_withdrawal_preserves_the_confirmed_qq_event_and_fences_old_updates(self):
        original = replace(ASSIGNMENT, source_at=DUE.replace(day=5))
        self.calendar.add(original)
        HandshakeCalendar(self.calendar, self.store).bootstrap([original])
        sink = HandshakeCalendar(self.calendar, self.store, apply=True)
        self.assertEqual(sink.record_withdrawal(original.key, original.source_at), "review")
        record = self.store.snapshot()[KEY]
        self.assertEqual((record.status, record.resource, record.source_due_at), ("confirmed", RESOURCE, None))
        for revision in (original.source_at, None, DUE.replace(day=4)):
            result = self.run_sync([replace(original, starts_at=DUE.replace(day=11), source_at=revision)])
            self.assertEqual((result["update"], result["errors"], self.calendar.updated), (0, 0, []))
        new = replace(original, starts_at=DUE.replace(day=12), source_at=DUE.replace(day=6))
        self.assertEqual(self.run_sync([new])["update"], 1)
        self.assertEqual(HandshakeCalendar(self.calendar, self.store, apply=True).record_withdrawal(
            original.key, original.source_at), "skip")
        self.assertEqual(self.store.snapshot()[KEY].source_due_at, new.starts_at.isoformat())

    def test_withdrawal_keeps_a_lost_create_pending_without_reissuing_it(self):
        self.store.initialize({})
        self.calendar.fail_after_send = True
        self.assertEqual(self.run_sync([ASSIGNMENT])["pending_confirmation"], 1)
        self.calendar.hidden = True
        HandshakeCalendar(self.calendar, self.store, apply=True).record_withdrawal(ASSIGNMENT.key, DUE.replace(day=5))
        self.assertEqual(self.store.snapshot()[KEY].status, "pending")
        result = self.run_sync([replace(ASSIGNMENT, source_at=DUE.replace(day=6))])
        self.assertEqual((result["review"], result["errors"], self.calendar.created), (1, 0, 1))
        self.calendar.hidden = False
        self.calendar.add(replace(ASSIGNMENT, starts_at=DUE.replace(day=11)), marker=KEY)
        self.assertEqual(self.run_sync([])["pending_confirmation"], 1)
        self.calendar.add(replace(ASSIGNMENT, title="Different appointment"), marker=KEY)
        self.assertEqual(self.run_sync([])["pending_confirmation"], 1)
        self.calendar.add(ASSIGNMENT, marker=KEY)
        confirmed = self.run_sync([])
        self.assertEqual((confirmed["creation_confirmed"], confirmed["pending_confirmation"]), (1, 0))
        record = self.store.snapshot()[KEY]
        self.assertEqual((record.status, record.source_at, record.source_due_at),
                         ("confirmed", DUE.replace(day=5).isoformat(), None))
        self.assertEqual(self.calendar.created, 1)

    def test_later_active_revision_already_visible_on_qq_replaces_the_withdrawal(self):
        self.calendar.add(ASSIGNMENT)
        HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT])
        sink = HandshakeCalendar(self.calendar, self.store, apply=True)
        sink.record_withdrawal(ASSIGNMENT.key, DUE.replace(day=4))
        current = replace(ASSIGNMENT, source_at=DUE.replace(day=6))
        self.calendar.add(current)
        self.assertEqual(self.run_sync([current])["skip"], 1)
        record = self.store.snapshot()[KEY]
        self.assertEqual((record.source_at, record.source_due_at),
                         (current.source_at.isoformat(), DUE.isoformat()))

    def test_withdrawal_preserves_the_expected_creation_revision_for_readback(self):
        self.store.initialize({})
        item = replace(ASSIGNMENT, source_at=DUE.replace(day=5))
        self.calendar.fail_after_send = True
        self.assertEqual(self.run_sync([item])["pending_confirmation"], 1)
        for day in (6, 7):
            HandshakeCalendar(self.calendar, self.store, apply=True).record_withdrawal(item.key, DUE.replace(day=day))
        for day in (3, 6, 7):
            self.calendar.add(replace(item, source_at=DUE.replace(day=day)), marker=KEY)
            self.assertEqual(self.run_sync([])["pending_confirmation"], 1)
        self.calendar.add(item, marker=KEY)
        result = self.run_sync([])
        self.assertEqual((result["creation_confirmed"], result["pending_confirmation"], self.calendar.created),
                         (1, 0, 1))
        self.assertEqual(self.store.snapshot()[KEY].latest_source(), (DUE.replace(day=7), None))

    def test_withdrawn_pending_reschedule_uses_visible_fingerprint_of_the_last_write(self):
        moved = replace(ASSIGNMENT, starts_at=DUE.replace(day=12), source_at=DUE.replace(day=6))
        earlier_record = SyncRecord("pending", due_at=DUE.isoformat(), resource=RESOURCE,
                                    source_at=moved.source_at.isoformat(), source_due_at=moved.starts_at.isoformat(),
                                    visible_hash=_visible_hash(moved))
        self.store.initialize({KEY: earlier_record})
        sink = HandshakeCalendar(self.calendar, self.store, apply=True)
        sink.record_withdrawal(ASSIGNMENT.key, DUE.replace(day=7))
        self.calendar.add(ASSIGNMENT, marker=KEY)
        self.assertEqual(self.run_sync([])["pending_confirmation"], 1)
        self.calendar.add(moved, marker=KEY)
        result = self.run_sync([])
        self.assertEqual((result["creation_confirmed"], result["pending_confirmation"], self.calendar.created),
                         (1, 0, 0))
        record = self.store.snapshot()[KEY]
        self.assertEqual((record.status, record.source_at, record.source_due_at),
                         ("confirmed", DUE.replace(day=7).isoformat(), None))

    def test_unidentified_legacy_appointment_blocks_bootstrap_for_missing_future_work(self):
        old = replace(ASSIGNMENT, title="Old title", starts_at=DUE.replace(year=2026))
        self.calendar.add(old, "renamed-by-qq.ics")
        with self.assertRaises(StateError):
            HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT])
        self.assertIsNone(self.store.snapshot())

    def test_expired_only_feed_cannot_initialize_over_an_unidentified_legacy_appointment(self):
        self.calendar.add(replace(ASSIGNMENT, starts_at=DUE.replace(day=8)), "legacy.ics")
        expired = replace(ASSIGNMENT, key="bb:term:past", starts_at=DUE.replace(year=2026))
        with self.assertRaises(StateError):
            HandshakeCalendar(self.calendar, self.store).bootstrap((expired,))
        self.assertIsNone(self.store.snapshot())
        # The omitted assignment returns with a different deadline on the next run.
        result = self.run_sync((ASSIGNMENT,))
        self.assertEqual((result["review"], self.calendar.created, len(self.calendar.appointments)), (1, 0, 1))

    def test_bootstrap_rejects_inconsistent_inventory_in_both_directions(self):
        self.calendar.listed_but_missing = (RESOURCE,)
        with self.assertRaises(CalendarError):
            HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT])
        self.calendar.listed_but_missing = ()
        self.calendar.add(ASSIGNMENT)
        with patch.object(self.calendar, "list_resources", return_value=()), self.assertRaises(CalendarError):
            HandshakeCalendar(self.calendar, self.store).bootstrap([ASSIGNMENT])
        self.assertIsNone(self.store.snapshot())

    def test_empty_blackboard_source_cannot_initialize_an_empty_calendar(self):
        with self.assertRaises(StateError):
            HandshakeCalendar(self.calendar, self.store).bootstrap([])
        self.assertIsNone(self.store.snapshot())

    def test_bootstrap_remembers_verified_old_ids_and_tolerates_unmatched_expired_items(self):
        old = replace(ASSIGNMENT, key="bb:term:expired", starts_at=DUE.replace(year=2026))
        unmatched = replace(old, key="bb:term:never-synced")
        old_resource = identity(old.key)[0]
        self.calendar.add(ASSIGNMENT)
        self.calendar.add(old, old_resource, qq_uid_hash="b" * 64)
        self.assertEqual(HandshakeCalendar(self.calendar, self.store).bootstrap((old, ASSIGNMENT, unmatched)), 2)
        self.assertEqual(self.store.snapshot()[sha256(old.key.encode()).hexdigest()].resource, old_resource)

    def test_unverified_historical_assignment_does_not_become_a_create_after_extension(self):
        old = replace(ASSIGNMENT, key="bb:term:legacy", starts_at=DUE.replace(year=2026))
        self.calendar.add(ASSIGNMENT)
        self.calendar.add(old, "unknown-legacy.ics", qq_uid_hash="b" * 64)
        sink = HandshakeCalendar(self.calendar, self.store)
        self.assertEqual(sink.bootstrap((ASSIGNMENT, old)), 1)
        extended = replace(old, starts_at=DUE.replace(day=12))
        result = self.run_sync((extended,))
        self.assertEqual((result["review"], result["pending_confirmation"], self.calendar.created), (1, 0, 0))

    def test_extension_can_create_after_bootstrap_verified_the_expired_assignment_was_absent(self):
        past = replace(ASSIGNMENT, starts_at=DUE.replace(year=2026), source_at=DUE.replace(year=2026, day=3))
        extended = replace(ASSIGNMENT, source_at=DUE.replace(day=2))
        sink = HandshakeCalendar(self.calendar, self.store)
        self.assertEqual(sink.bootstrap((past,)), 0)
        stale = replace(extended, source_at=past.source_at, starts_at=DUE.replace(day=15))
        self.assertEqual(self.run_sync((stale,))["review"], 1)
        # A genuine newer extension can also resolve the equal-version conflict above.
        result = self.run_sync((extended,))
        self.assertEqual((result["create"], result["errors"], self.calendar.created), (1, 0, 1))
        self.assertEqual(self.run_sync((extended,))["skip"], 1)

    def test_alternate_resource_with_uppercase_suffix_can_be_rebound(self):
        self.store.initialize({KEY: SyncRecord("confirmed", resource=RESOURCE, qq_uid_hash=UID_HASH)})
        self.calendar.add(ASSIGNMENT, "moved.ICS")
        self.assertEqual(self.run_sync()["skip"], 1)
        self.assertEqual(self.store.snapshot()[KEY].resource, "moved.ICS")

    def test_collection_listing_that_disagrees_with_report_blocks_creation(self):
        self.store.initialize({})
        self.calendar.listed_but_missing = (RESOURCE,)
        result = self.run_sync()
        self.assertEqual((result["create"], self.calendar.created, self.store.snapshot()), (0, 0, {}))

    def test_dry_run_previews_creation_without_writing_state(self):
        self.store.initialize({})
        result = self.run_sync(apply=False)
        self.assertEqual((result["create"], self.calendar.created, self.store.snapshot()), (1, 0, {}))


if __name__ == "__main__":
    unittest.main()
