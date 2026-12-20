import json
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree

from ddl_assistant.blackboard_handshake import HandshakeCalendar
from ddl_assistant.blackboard_sync_state import FileSyncState, SyncRecord
from ddl_assistant.calendar_sink import QQCalendarSink, identity, identity_from_hash, serialize
from ddl_assistant.config import load_semester
from ddl_assistant.model import Candidate
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.sources.blackboard import BlackboardBatch
from tests.test_qq_handshake_gateway import COLLECTION, PATH, appointment, multistatus, row


NATIVE_ID = "_blackboard.platform.gradebook2.GradableItem-_941_1@bbapps10"
NATIVE_HASH = sha256(NATIVE_ID.encode()).hexdigest()


def day(value):
    return datetime(2027, 1, value, tzinfo=timezone.utc)


class BlackboardTermIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = FileSyncState(Path(tmp.name) / "state.json", "a" * 64)
        self.saved = {}
        self.writes = []
        self.qq = QQCalendarSink(self.request, COLLECTION, deadline_day=date(2027, 1, 1))
        self.old = Candidate("bb:old-term:" + NATIVE_ID, "assignment", "", "Homework", day(12),
                             source_at=day(2), source_id=NATIVE_ID, blackboard_assignment_title="Homework")
        self.new = replace(self.old, key="bb:new-term:" + NATIVE_ID, starts_at=day(14), source_at=day(4))

    def request(self, method, resource, headers, body=None):
        if method == "PROPFIND":
            return 207, {}, multistatus(row(PATH), *(row(PATH + key) for key in self.saved))
        if method == "REPORT":
            href = ElementTree.fromstring(body).findtext("{DAV:}href")
            saved = self.saved.get(href.removeprefix(PATH))
            return 207, {}, appointment(href, saved) if saved else multistatus(row(href, status=404))
        self.assertEqual(method, "PUT")
        self.assertEqual(headers, {"If-Match": '"qq-tag"'} if resource in self.saved else {"If-None-Match": "*"})
        self.writes.append(resource)
        self.saved[resource] = body
        return 204, {}, b""

    def sync(self, item, *, apply=True, legacy_terms=()):
        sink = HandshakeCalendar(self.qq, self.store, apply=apply, legacy_semester_ids=legacy_terms)
        result = run_pipeline({"blackboard": lambda: [item]}, sink, apply=apply)
        self.assertEqual(result["errors"], 0, result)
        return result

    def test_two_semesters_share_the_qq_event_and_replay_watermark(self):
        self.store.initialize({})
        self.assertEqual(self.sync(self.old)["create"], 1)
        self.assertEqual(self.sync(self.new)["update"], 1)
        self.assertEqual(self.sync(self.old)["skip"], 1)
        self.assertEqual(len(set(self.writes)), 1)
        self.assertEqual(list(self.store.snapshot()), [NATIVE_HASH])

    def test_bootstrap_recovers_markerless_term_path_created_on_another_node(self):
        old_uid = NATIVE_ID.replace("bbapps10", "bbapps6")
        path, _ = identity(self.old.key.replace(NATIVE_ID, old_uid))
        self.saved[path] = serialize(self.old, "qq-rewritten-uid")
        current = replace(self.old, source_id=NATIVE_ID.replace("bbapps10", "bbapps7"))
        self.assertEqual(HandshakeCalendar(self.qq, self.store).bootstrap([current]), 1)
        self.assertEqual(self.sync(self.new)["update"], 1)
        self.assertEqual(self.writes, [path])
        self.assertEqual(next(iter(self.store.snapshot().values())).native_id_hash, NATIVE_HASH)

    def test_bound_previous_node_survives_rotation_even_from_a_newly_observed_node(self):
        old_uid = NATIVE_ID.replace("bbapps10", "bbapps24")
        old_hash = sha256(old_uid.encode()).hexdigest()
        path, uid = identity_from_hash(old_hash)
        self.saved[path] = serialize(self.old, uid, marker=old_hash)
        self.store.initialize({old_hash: SyncRecord("confirmed", resource=path, native_id_hash=old_hash,
                                                    qq_uid_hash=sha256(uid.encode()).hexdigest())})
        notice = replace(self.new, source_id=old_uid)
        self.assertEqual(self.sync(notice, apply=False)["update"], 1)
        self.assertEqual(self.store.snapshot()[old_hash].native_id_hash, old_hash)
        self.assertEqual(self.sync(notice)["update"], 1)
        self.assertEqual(self.store.snapshot()[old_hash].native_id_hash, NATIVE_HASH)
        self.assertEqual(self.sync(self.new)["skip"], 1)
        self.assertEqual(self.writes, [path])

    def test_conflicting_node_copies_are_reviewed(self):
        self.store.initialize({})
        for suffix in ("bbapps6", "bbapps7"):
            digest = sha256(NATIVE_ID.replace("bbapps10", suffix).encode()).hexdigest()
            path, uid = identity_from_hash(digest)
            self.saved[path] = serialize(self.old, uid, marker=digest)
        self.assertEqual(self.sync(self.new)["review"], 1)
        self.assertEqual(self.writes, [])

    def test_foreign_marker_at_previous_node_path_blocks_creation(self):
        self.store.initialize({})
        previous_node = self.new.key.replace("bbapps10", "bbapps6")
        path, uid = identity(previous_node)
        self.saved[path] = serialize(self.old, uid, marker="b" * 64)
        self.assertEqual(self.sync(self.new, legacy_terms=("old-term",))["review"], 1)
        self.assertEqual(self.writes, [])

    def test_same_revision_reactivates_observed_date_but_not_cancellation_in_new_term(self):
        batch = BlackboardBatch(observed_deadlines={self.old.key: (self.new.source_at, self.new.starts_at)})
        self.assertEqual(HandshakeCalendar(self.qq, self.store).bootstrap(batch), 0)
        self.assertEqual(self.sync(self.new)["create"], 1)
        later = replace(self.new, source_at=day(5))
        # The source fence still advances when QQ is offline.
        with patch.object(self.qq, "request", side_effect=AssertionError("Calendar access during observation")):
            sink = HandshakeCalendar(self.qq, self.store, apply=True)
            self.assertEqual(sink.record_withdrawal(self.old.key, later.source_at), "skip")
        self.assertEqual(self.sync(later)["review"], 1)
        self.assertEqual(self.sync(replace(later, starts_at=day(15), source_at=day(6)))["update"], 1)
        self.assertEqual(len(set(self.writes)), 1)

    def test_v1_current_term_proves_old_marker_and_retains_qq_resource_across_upgrade(self):
        raw_key = sha256(self.old.key.encode()).hexdigest()
        path, uid = identity(self.old.key)
        self.saved[path] = serialize(self.old, uid, marker=raw_key)
        record = {"status": "confirmed", "resource": path, "qq_uid_hash": sha256(uid.encode()).hexdigest(),
                  "due_at": None}
        self.store.path.write_text(json.dumps({"version": 1, "scope": self.store.scope, "records": {raw_key: record}}))
        self.assertEqual(self.sync(self.new)["review"], 1)
        self.assertEqual(self.sync(self.old, apply=False)["skip"], 1)
        self.assertIsNone(self.store.snapshot()[raw_key].native_id_hash)
        self.assertEqual(self.sync(self.old)["skip"], 1)
        self.assertEqual(self.store.snapshot()[raw_key].native_id_hash, NATIVE_HASH)
        self.assertEqual(self.sync(self.new)["update"], 1)
        self.assertEqual(self.writes, [path])
        self.assertEqual(list(self.store.snapshot()), [raw_key])

    def test_unbound_old_qq_object_cannot_be_recreated_from_next_term_without_ledger(self):
        raw_key = sha256(self.old.key.encode()).hexdigest()
        path, uid = identity(self.old.key)
        self.saved[path] = serialize(self.old, uid, marker=raw_key)
        self.store.initialize({})
        self.assertEqual(self.sync(self.new)["review"], 1)
        self.assertEqual(self.store.snapshot()[NATIVE_HASH].status, "observed")
        self.assertEqual(self.sync(self.old)["skip"], 1)
        self.assertEqual(self.sync(self.new)["update"], 1)
        self.assertEqual(self.writes, [path])

    def test_new_id_source_observation_does_not_require_calendar_access(self):
        self.store.initialize({})
        sink = HandshakeCalendar(self.qq, self.store, apply=True)
        with patch.object(self.qq, "request", side_effect=AssertionError("Calendar access during observation")):
            self.assertEqual(sink.record_deadline_observation(self.old.key, day(4), day(12)), "skip")
        self.assertEqual(self.store.snapshot()[NATIVE_HASH].latest_source(), (day(4), day(12)))
        self.assertEqual(self.sync(self.new)["review"], 1)

    def test_complete_legacy_term_list_recovers_qq_marker_and_allows_an_unrelated_new_id(self):
        config = Path(__file__).resolve().parents[1] / "config/semester.example.toml"
        path = self.store.path.with_name("config.toml")
        path.write_text(config.read_text(encoding="utf-8").replace(
            "[semester]", '[semester]\nlegacy_semester_ids = ["old-term"]'), encoding="utf-8")
        terms = load_semester(path).legacy_semester_ids
        self.assertEqual(terms, ("old-term",))
        raw_key = sha256(self.old.key.encode()).hexdigest()
        _, uid = identity(self.old.key)
        self.saved["renamed.ics"] = serialize(self.old, uid, marker=raw_key)
        self.store.initialize({})
        self.assertEqual(self.sync(self.new, legacy_terms=terms)["update"], 1)
        self.assertEqual(self.writes, ["renamed.ics"])
        # A different legacy assignment is still opaque in the version-1 ledger.
        self.store.set("b" * 64, None, SyncRecord("confirmed", resource="other.ics", qq_uid_hash="c" * 64))
        other = replace(self.new, key=self.new.key.replace("_941_", "_942_"))
        self.assertEqual(self.sync(other)["review"], 1)
        self.assertEqual(self.sync(other, legacy_terms=terms)["create"], 1)

    def test_late_legacy_binding_merges_earlier_offline_withdrawal_before_any_qq_write(self):
        self.store.initialize({})
        raw_key = sha256(self.old.key.encode()).hexdigest()
        path, uid = identity(self.old.key)
        self.saved[path] = serialize(self.old, uid, marker=raw_key)
        with patch.object(self.qq, "request", side_effect=AssertionError("Calendar access during observation")):
            sink = HandshakeCalendar(self.qq, self.store, apply=True)
            self.assertEqual(sink.record_withdrawal(self.new.key, day(5)), "skip")
        self.assertEqual(self.sync(self.new, legacy_terms=("old-term",))["skip"], 1)
        records = self.store.snapshot()
        self.assertEqual(list(records), [raw_key])
        self.assertEqual((records[raw_key].native_id_hash, records[raw_key].latest_source()), (NATIVE_HASH, (day(5), None)))
        self.assertEqual(self.writes, [])

    def test_two_proven_legacy_markers_are_reviewed(self):
        self.store.initialize({})
        paths = []
        for term in ("first", "second"):
            old = replace(self.old, key=f"bb:{term}:{NATIVE_ID}")
            path, uid = identity(old.key)
            paths.append(path)
            self.saved[path] = serialize(old, uid, marker=sha256(old.key.encode()).hexdigest())
        terms = ("first", "second")
        self.assertEqual(self.sync(self.new, legacy_terms=terms)["review"], 1)
        self.assertEqual(self.writes, [])
        del self.saved[paths[0]]
        replay = replace(self.new, starts_at=day(13), source_at=day(3))
        self.assertEqual(self.sync(replay, legacy_terms=terms)["skip"], 1)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.sync(self.new, legacy_terms=terms)["update"], 1)
        self.assertEqual(self.writes, paths[1:])

    def test_only_surviving_marker_keeps_conflict_revision_when_confirmed_copy_was_removed(self):
        self.store.initialize({})
        self.assertEqual(self.sync(self.old)["create"], 1)
        native_path, = self.writes
        old_path, uid = identity(self.old.key)
        self.saved[old_path] = serialize(self.old, uid, marker=sha256(self.old.key.encode()).hexdigest())
        terms = ("old-term",)
        self.assertEqual(self.sync(self.new, legacy_terms=terms)["review"], 1)
        del self.saved[native_path]
        replay = replace(self.new, source_at=day(3), starts_at=day(13))
        self.assertEqual(self.sync(replay, legacy_terms=terms)["skip"], 1)
        self.assertEqual(self.sync(self.new, legacy_terms=terms)["update"], 1)
        self.assertEqual(self.writes, [native_path, old_path])
