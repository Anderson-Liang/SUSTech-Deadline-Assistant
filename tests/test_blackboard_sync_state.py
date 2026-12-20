import io
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlsplit

from ddl_assistant.blackboard_sync_state import (
    FileSyncState,
    GitHubSyncState,
    StateError,
    SyncRecord,
)


SCOPE = "a" * 64
KEY = "b" * 64
RESOURCE = "sustech-ddl-" + KEY + ".ics"
PENDING = SyncRecord("pending", "2026-12-03T15:00:00+00:00", RESOURCE)
CONFIRMED = SyncRecord("confirmed", "2026-12-03T15:00:00+00:00", RESOURCE, "c" * 64)


class FileStateTests(unittest.TestCase):
    def test_legacy_state_can_persist_a_revision_before_retry_and_never_reduce_it(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"version": 1, "scope": SCOPE, "records": {KEY: {
                "status": "pending", "due_at": PENDING.due_at, "resource": RESOURCE, "qq_uid_hash": None,
            }}}), encoding="utf-8")
            store = FileSyncState(path, SCOPE)
            self.assertEqual(store.snapshot()[KEY], PENDING)
            revised = replace(PENDING, source_at="2026-12-02T09:00:00+08:00", source_due_at=PENDING.due_at)
            store.set(KEY, PENDING, revised)
            restarted = FileSyncState(path, SCOPE)
            self.assertEqual(restarted.snapshot()[KEY], revised)
            restarted.set(KEY, revised, revised)
            for invalid in (PENDING, replace(revised, source_at=None),
                            replace(revised, source_at="2026-12-02T00:00:00+00:00"),
                            replace(revised, source_due_at="2026-12-09T15:00:00+00:00"),
                            replace(revised, source_at="invalid"),
                            replace(revised, source_due_at="2026-12-03T15:00:00"),
                            replace(revised, resource="different.ics")):
                with self.subTest(invalid=invalid), self.assertRaises(StateError):
                    restarted.set(KEY, revised, invalid)
            self.assertEqual(restarted.snapshot()[KEY], revised)

    def test_v2_ledger_preserves_withdrawal_until_a_strictly_newer_revision(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            prior = replace(CONFIRMED, source_at="2027-01-02T09:00:00+08:00", source_due_at=PENDING.due_at)
            v2_fields = {name: getattr(prior, name) for name in (
                "status", "due_at", "resource", "qq_uid_hash", "source_at", "source_due_at")}
            path.write_text(json.dumps({"version": 2, "scope": SCOPE, "records": {KEY: v2_fields}}),
                            encoding="utf-8")
            store = FileSyncState(path, SCOPE)
            fence = replace(prior, source_due_at=None)
            store.set(KEY, prior, fence)
            self.assertEqual(store.snapshot()[KEY], fence)
            for old in (prior, replace(prior, source_at="2027-01-01T09:00:00+08:00")):
                with self.assertRaises(StateError):
                    store.set(KEY, fence, old)
            restored = replace(prior, source_at="2027-01-03T09:00:00+08:00")
            store.set(KEY, fence, restored)
            self.assertEqual(store.snapshot()[KEY], restored)
            self.assertFalse(store.snapshot()[KEY].write_unconfirmed)
            awaiting_readback = replace(restored, write_unconfirmed=True)
            store.set(KEY, restored, awaiting_readback)
            self.assertEqual(FileSyncState(path, SCOPE).snapshot()[KEY], awaiting_readback)

    def test_observed_revision_does_not_register_a_creation_attempt(self):
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", SCOPE)
            store.initialize({})
            observed = SyncRecord("observed", source_at="2027-01-02T09:00:00+08:00")
            store.set(KEY, None, observed)
            restored = replace(PENDING, source_at="2027-01-03T09:00:00+08:00", source_due_at=PENDING.due_at)
            store.set(KEY, observed, restored)
            self.assertEqual(store.snapshot()[KEY], restored)
            fingerprint = replace(restored, visible_hash="1" * 64)
            store.set(KEY, restored, fingerprint)
            self.assertEqual(FileSyncState(store.path, SCOPE).snapshot()[KEY], fingerprint)
            with self.assertRaises(StateError):
                store.set(KEY, fingerprint, replace(fingerprint, visible_hash="invalid"))

    def test_pending_record_requires_a_deadline_even_after_a_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = FileSyncState(path, SCOPE)
            with self.assertRaises(StateError):
                store.initialize({KEY: SyncRecord("pending", resource=RESOURCE)})
            self.assertIsNone(store.snapshot())

    def test_missing_snapshot_is_read_only_and_compare_and_set_persists(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = FileSyncState(path, SCOPE)
            second = FileSyncState(path, SCOPE)
            self.assertIsNone(first.snapshot())
            self.assertEqual(list(path.parent.iterdir()), [])
            with self.assertRaises(StateError):
                first.set(KEY, None, PENDING)
            first.initialize({})
            self.assertEqual(second.snapshot(), {})
            first.set(KEY, None, PENDING)
            self.assertEqual(second.snapshot(), {KEY: PENDING})
            with self.assertRaises(StateError):
                second.set(KEY, None, PENDING)
            with self.assertRaises(StateError):
                second.initialize({})
            second.set(KEY, PENDING, CONFIRMED)
            self.assertEqual(first.snapshot(), {KEY: CONFIRMED})

    def test_wrong_scope_and_invalid_record_fail_closed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = FileSyncState(path, SCOPE)
            store.initialize({KEY: PENDING})
            with self.assertRaises(StateError):
                FileSyncState(path, "d" * 64).snapshot()
            with self.assertRaises(StateError):
                store.set(KEY, PENDING, SyncRecord("confirmed", None, "..%2Fother.ics"))
            self.assertEqual(store.snapshot(), {KEY: PENDING})
            path.write_text('{"version":1,"version":1}', encoding="utf-8")
            with self.assertRaises(StateError):
                store.snapshot()


class GitData:
    """Use a fake Git Data transport. No traffic can leave this process."""

    def __init__(self):
        self.repo = "/repos/test-owner/deadlines"
        self.ref = "refs/heads/blackboard-sync-state"
        self.head = None
        self.blobs = {}
        self.trees = {}
        self.commits = {}
        self.calls = []
        self.public = False
        self.conflict_on_update = False

    def _save(self, objects, kind, value):
        sha = kind + f"{len(objects):039x}"
        objects[sha] = value
        return {"sha": sha}

    def open(self, request, timeout):
        target = urlsplit(request.full_url)
        assert (target.scheme, target.netloc, timeout) == ("https", "api.github.com", 20)
        assert request.get_header("Authorization") == "Bearer mock-token"
        assert target.path.startswith(self.repo)
        path = target.path.removeprefix(self.repo)
        method = request.get_method()
        data = json.loads(request.data) if request.data else None
        self.calls.append((method, path))

        def reject(status):
            raise HTTPError(request.full_url, status, "sensitive mock error", None, None)

        match method, path:
            case "GET", "":
                result = {"private": not self.public, "visibility": "public" if self.public else "private",
                          "full_name": "test-owner/deadlines", "default_branch": "main"}
            case "GET", "/git/ref/heads/blackboard-sync-state":
                if self.head is None:
                    reject(404)
                result = {"ref": self.ref, "object": {"type": "commit", "sha": self.head}}
            case "GET", value if value.startswith("/git/commits/"):
                commit = self.commits[value.rsplit("/", 1)[1]]
                result = {"tree": {"sha": commit["tree"]}}
            case "GET", value if value.startswith("/git/trees/"):
                result = {"tree": self.trees[value.rsplit("/", 1)[1]], "truncated": False}
            case "GET", value if value.startswith("/git/blobs/"):
                result = self.blobs[value.rsplit("/", 1)[1]]
            case "POST", "/git/blobs":
                result = self._save(self.blobs, "a", data)
            case "POST", "/git/trees":
                result = self._save(self.trees, "b", data["tree"])
            case "POST", "/git/commits":
                result = self._save(self.commits, "c", data)
            case "POST", "/git/refs":
                assert data["ref"] == self.ref and self.head is None
                self.head = data["sha"]
                result = {"ref": self.ref, "object": {"type": "commit", "sha": self.head}}
            case "PATCH", "/git/refs/heads/blackboard-sync-state":
                assert data["force"] is False
                if self.conflict_on_update or self.commits[data["sha"]]["parents"] != [self.head]:
                    reject(422)
                self.head = data["sha"]
                result = {"ref": self.ref, "object": {"type": "commit", "sha": self.head}}
            case _:
                raise AssertionError(f"Unexpected API request: {method} {path}")
        return io.BytesIO(json.dumps(result).encode())


class GitHubStateTests(unittest.TestCase):
    def test_branch_initialization_and_fast_forward_compare_and_set(self):
        client = GitData()
        state = GitHubSyncState("test-owner/deadlines", "mock-token", SCOPE, client=client)
        self.assertIsNone(state.snapshot())
        self.assertTrue(all(method == "GET" for method, _ in client.calls))
        state.initialize({})
        self.assertEqual(client.commits[client.head]["parents"], [])
        state.set(KEY, None, PENDING)
        old_head = client.head
        self.assertEqual(state.snapshot(), {KEY: PENDING})
        client.conflict_on_update = True
        with self.assertRaises(StateError) as error:
            state.set(KEY, PENDING, CONFIRMED)
        self.assertNotIn("sensitive mock error", str(error.exception))
        self.assertEqual(client.head, old_head)
        self.assertEqual(state.snapshot(), {KEY: PENDING})

    def test_public_repository_or_unexpected_branch_contents_never_written(self):
        client = GitData()
        state = GitHubSyncState("test-owner/deadlines", "mock-token", SCOPE, client=client)
        client.public = True
        with self.assertRaises(StateError):
            state.initialize({})
        self.assertTrue(all(method == "GET" for method, _ in client.calls))
        client.public = False
        state.initialize({})
        client.trees[client.commits[client.head]["tree"]].append({"path": "unexpected"})
        client.calls.clear()
        with self.assertRaises(StateError):
            state.set(KEY, None, PENDING)
        self.assertTrue(all(method == "GET" for method, _ in client.calls))

    def test_identical_competing_changes_have_distinct_commit_objects(self):
        client = GitData()
        state = GitHubSyncState("test-owner/deadlines", "mock-token", SCOPE, client=client)
        state.initialize({})
        client.conflict_on_update = True
        # Two workers started from the same parent and both prepared the same content.
        for _ in range(2):
            with self.assertRaises(StateError):
                state.set(KEY, None, PENDING)
        first, second = list(client.commits.values())[-2:]
        self.assertEqual(first["parents"], second["parents"])
        self.assertNotEqual(first["message"], second["message"])


if __name__ == "__main__":
    unittest.main()
