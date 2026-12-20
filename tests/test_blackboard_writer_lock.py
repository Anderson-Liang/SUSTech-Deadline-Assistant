import multiprocessing
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ddl_assistant.blackboard_handshake import HandshakeCalendar
from ddl_assistant.blackboard_sync_state import FileSyncState, GitHubSyncState
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.sources.blackboard import BlackboardBatch
from tests.test_blackboard_handshake import ASSIGNMENT, KEY, CalendarFixture
from tests.test_blackboard_sync_state import GitData


def _paused_create(path, in_request, release):
    store = FileSyncState(path, "a" * 64)

    class PausedCalendar(CalendarFixture):
        def create_appointment(self, item, marker):
            in_request.set()
            if not release.wait(15):
                raise RuntimeError("Test calendar timed out")
            return super().create_appointment(item, marker)

    sink = HandshakeCalendar(PausedCalendar(store), store, apply=True)
    result = run_pipeline({"blackboard": lambda: [ASSIGNMENT]}, sink, apply=True)
    if result["create"] != 1:
        raise AssertionError(result)


def _competing_withdrawal(path, attempted, done, stale):
    store = FileSyncState(path, "a" * 64)
    sink = HandshakeCalendar(CalendarFixture(store), store, apply=True)
    assert sink.records[KEY].status == "pending"
    batch = BlackboardBatch(withdrawn={ASSIGNMENT.key: ASSIGNMENT.starts_at})
    attempted.set()
    result = run_pipeline({"blackboard": lambda: batch}, sink, apply=True)
    if result.get("blackboard_sync_state_failed") == 1:
        stale.set()
    done.set()


def _github_initialization(folder, attempted, done):
    state = GitHubSyncState("test-owner/deadlines", "mock-token", "a" * 64, client=GitData())
    with patch("ddl_assistant.blackboard_sync_state.gettempdir", return_value=folder):
        attempted.set()
        state.initialize({})
        done.set()


class WriterLockTests(unittest.TestCase):
    def test_github_clients_share_a_local_writer_lock_but_preview_creates_no_file(self):
        ctx = multiprocessing.get_context("spawn")
        with TemporaryDirectory() as folder, patch("ddl_assistant.blackboard_sync_state.gettempdir", return_value=folder):
            state = GitHubSyncState("test-owner/deadlines", "mock-token", "a" * 64, client=GitData())
            sink = HandshakeCalendar(CalendarFixture(state), state, apply=False)
            self.assertEqual(run_pipeline({"blackboard": lambda: [ASSIGNMENT]}, sink)["review"], 1)
            self.assertEqual(list(Path(folder).iterdir()), [])
            attempted, done = ctx.Event(), ctx.Event()
            child = ctx.Process(target=_github_initialization, args=(folder, attempted, done))
            try:
                with state.writer_lock():
                    child.start()
                    self.assertTrue(attempted.wait(10))
                    self.assertFalse(done.wait(0.4))
                child.join(10)
                self.assertEqual(child.exitcode, 0)
                self.assertTrue(done.is_set())
            finally:
                if child.is_alive():
                    child.terminate()
                    child.join(5)

    def test_cross_process_pending_state_is_locked_through_qq_acknowledgement(self):
        ctx = multiprocessing.get_context("spawn")
        with TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            store = FileSyncState(state, "a" * 64)
            store.initialize({})
            in_request, release, attempted, done, stale = (ctx.Event() for _ in range(5))
            writer = ctx.Process(target=_paused_create, args=(state, in_request, release))
            competitor = ctx.Process(target=_competing_withdrawal, args=(state, attempted, done, stale))
            writer.start()
            try:
                self.assertTrue(in_request.wait(10))
                competitor.start()
                self.assertTrue(attempted.wait(10))
                self.assertFalse(done.wait(0.4), "Another process accessed the reservation during the QQ write")
                release.set()
                writer.join(10)
                competitor.join(10)
                self.assertEqual((writer.exitcode, competitor.exitcode), (0, 0))
                self.assertTrue(stale.is_set())
                self.assertEqual(store.snapshot()[KEY].status, "confirmed")
                sink = HandshakeCalendar(CalendarFixture(store), store, apply=True)
                self.assertEqual(sink.record_withdrawal(ASSIGNMENT.key, ASSIGNMENT.starts_at), "skip")
                self.assertEqual(store.snapshot()[KEY].source_at, ASSIGNMENT.starts_at.isoformat())
            finally:
                release.set()
                for worker in (writer, competitor):
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(5)

    def test_crashed_worker_releases_lock_and_keeps_create_pending(self):
        ctx = multiprocessing.get_context("spawn")
        with TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            store = FileSyncState(state, "a" * 64)
            store.initialize({})
            entered, release = ctx.Event(), ctx.Event()
            worker = ctx.Process(target=_paused_create, args=(state, entered, release))
            worker.start()
            try:
                self.assertTrue(entered.wait(10))
            finally:
                worker.terminate()
                worker.join(5)
            pending = store.snapshot()[KEY]
            self.assertEqual(pending.status, "pending")
            store.set(KEY, pending, pending)
            calendar = CalendarFixture(store)
            sink = HandshakeCalendar(calendar, store, apply=True)
            result = run_pipeline({"blackboard": lambda: [ASSIGNMENT]}, sink, apply=True)
            self.assertEqual((result["review"], result["errors"], calendar.created), (1, 0, 0))
