"""Durable creation acknowledgements, scoped to one QQ calendar."""

import base64
import binascii
import errno
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener
from uuid import uuid4

from sync_demo import NoRedirect

from .calendar_sink import valid_qq_resource
from .sources.blackboard import SUSTECH_ID, stable_event_id


STATE_BRANCH = "blackboard-sync-state"
STATE_FILENAME = "blackboard-sync-state.json"
MAX_STATE_BYTES = 1_048_576
_MAX_RESPONSE_BYTES = (MAX_STATE_BYTES * 4 // 3) + 100_000
_HASH = re.compile(r"[a-f0-9]{64}")
_GIT_SHA = re.compile(r"[a-f0-9]{40}")
_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
_TRANSITIONS = {
    None: {"observed", "pending", "confirmed"},
    "observed": {"pending", "confirmed"},
    "pending": {"confirmed", "retryable"},
    "retryable": {"pending", "confirmed"},
    "confirmed": {"confirmed"},
    "unverified": {"confirmed"},
}


class StateError(RuntimeError):
    """The durable record could not be safely read or advanced."""


@dataclass(frozen=True)
class SyncRecord:
    status: str
    due_at: str | None = None
    resource: str | None = None
    qq_uid_hash: str | None = None
    source_at: str | None = None
    source_due_at: str | None = None
    write_unconfirmed: bool = False
    visible_hash: str | None = None
    native_id_hash: str | None = None
    latest_at: str | None = None
    latest_due_at: str | None = None
    # A later withdrawal may supersede source_at while an earlier create awaits readback.
    attempted_source_at: str | None = None

    def latest_source(self):
        """Newest reliable Blackboard notice, including changes deferred by the writer."""
        version = datetime.fromisoformat(self.source_at) if self.source_at else None
        if self.latest_at:
            observed = datetime.fromisoformat(self.latest_at)
            if version is None or observed > version:
                return observed, datetime.fromisoformat(self.latest_due_at)
        return version, datetime.fromisoformat(self.source_due_at) if self.source_due_at else None


def _validate_hash(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise StateError("Invalid Blackboard synchronization identifier")


def _validate_record(record):
    if not isinstance(record, SyncRecord) or record.status not in ("observed", "pending", "confirmed", "retryable", "unverified"):
        raise StateError("Invalid Blackboard synchronization status")
    if record.status in ("pending", "retryable", "unverified") and record.due_at is None:
        raise StateError("Pending Blackboard synchronization state requires a deadline")
    if record.source_at is None and (record.source_due_at is not None or record.status == "observed"):
        raise StateError("A Blackboard source observation requires a revision")
    if (record.latest_at is None) != (record.latest_due_at is None):
        raise StateError("Incomplete Blackboard deadline observation")
    if (type(record.write_unconfirmed) is not bool or
            (record.write_unconfirmed and (not (record.source_due_at or record.due_at) or record.status == "observed"))):
        raise StateError("Invalid Blackboard write confirmation")
    if record.attempted_source_at is not None and record.status not in ("pending", "retryable"):
        raise StateError("Only an outstanding creation can retain an attempted revision")
    for timestamp in (record.due_at, record.source_at, record.source_due_at, record.latest_at,
                      record.latest_due_at, record.attempted_source_at):
        if timestamp is None:
            continue
        try:
            if datetime.fromisoformat(timestamp).utcoffset() is None:
                raise ValueError
        except (TypeError, ValueError):
            raise StateError("Invalid Blackboard synchronization timestamp") from None
    if record.qq_uid_hash is not None:
        _validate_hash(record.qq_uid_hash)
    if record.visible_hash is not None:
        _validate_hash(record.visible_hash)
    if record.native_id_hash is not None:
        _validate_hash(record.native_id_hash)
    if record.resource is not None and (not isinstance(record.resource, str) or not valid_qq_resource(record.resource)):
        raise StateError("Invalid Blackboard synchronization resource")


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise StateError("Duplicate fields in Blackboard synchronization state")
    return obj


def _check_native_bindings(records):
    native_ids = [record.native_id_hash for record in records.values() if record.native_id_hash]
    if len(set(native_ids)) != len(native_ids):
        raise StateError("One Gradebook assignment has multiple Blackboard sync records")


def _encode(scope, records):
    encoded = {}
    for key, record in records.items():
        _validate_hash(key)
        _validate_record(record)
        encoded[key] = asdict(record)
    _check_native_bindings(records)
    data = (json.dumps({"version": 4, "scope": scope, "records": encoded}, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > MAX_STATE_BYTES:
        raise StateError("Blackboard synchronization state is too large")
    return data


def _decode(scope, data):
    if len(data) > MAX_STATE_BYTES:
        raise StateError("Blackboard synchronization state is too large")
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise StateError("Invalid Blackboard synchronization state") from None
    if (not isinstance(obj, dict) or set(obj) != {"version", "scope", "records"}
            or type(obj["version"]) is not int or obj["version"] not in (1, 2, 3, 4)
            or not isinstance(obj["records"], dict)):
        raise StateError("Invalid Blackboard synchronization state")
    if obj["scope"] != scope:
        raise StateError("Blackboard synchronization state belongs to another calendar")
    records = {}
    fields = {"status", "due_at", "resource", "qq_uid_hash"}
    if obj["version"] >= 2:
        fields.update(("source_at", "source_due_at"))
    if obj["version"] >= 3:
        fields.add("write_unconfirmed")
    optional_fields = {"visible_hash"} if obj["version"] >= 3 else set()
    if obj["version"] >= 4:
        optional_fields.update(("latest_at", "latest_due_at", "native_id_hash", "attempted_source_at"))
    for key, row in obj["records"].items():
        _validate_hash(key)
        if not isinstance(row, dict) or row.keys() - optional_fields != fields:
            raise StateError("Invalid Blackboard synchronization record")
        record = SyncRecord(**row)
        if obj["version"] < 3 and (record.status == "observed" or
                                   (record.source_at is not None and record.source_due_at is None)):
            raise StateError("Invalid legacy Blackboard synchronization record")
        _validate_record(record)
        records[key] = record
    _check_native_bindings(records)
    return records


def _advance(records, key, expected, replacement, *, merge_from=None, previous_node_uid=None):
    _validate_hash(key)
    _validate_record(replacement)
    if records is None:
        raise StateError("Blackboard synchronization state is not initialized")
    if merge_from is not None:
        other_key, prior = merge_from
        if (not isinstance(prior, SyncRecord) or other_key == key or records.get(other_key) != prior
                or not prior.native_id_hash or replacement.native_id_hash != prior.native_id_hash):
            raise StateError("The Gradebook binding changed during migration")
        observation = prior.status == "observed" and not (prior.resource or prior.qq_uid_hash)
        confirmed_move = (prior.status == replacement.status == "confirmed" and not prior.write_unconfirmed
                          and expected is None and replacement.resource and replacement.qq_uid_hash)
        if not (observation or confirmed_move):
            raise StateError("Cannot move an unresolved Blackboard binding")
        version, due = prior.latest_source()
        merged_version, merged_due = replacement.latest_source()
        if version is not None and (merged_version is None or merged_version < version
                or (merged_version == version and merged_due is not None and merged_due != due)):
            raise StateError("A Gradebook identity migration cannot discard source evidence")
        records = dict(records)
        del records[other_key]
    previous = records.get(key)
    if previous != expected:
        raise StateError("Blackboard synchronization state changed concurrently")
    if previous == replacement:
        return records
    if previous and previous.native_id_hash and previous.native_id_hash != replacement.native_id_hash:
        # Only the original, fully matched UID can prove its old and canonical hashes.
        match = SUSTECH_ID.fullmatch(previous_node_uid) if isinstance(previous_node_uid, str) else None
        if (not match or sha256(match[1].encode()).hexdigest() != previous.native_id_hash
                or sha256(stable_event_id(match[1]).encode()).hexdigest() != replacement.native_id_hash
                or replace(previous, native_id_hash=replacement.native_id_hash) != replacement):
            raise StateError("An existing Gradebook identity cannot be reassigned")
    if replacement.native_id_hash and any(
            k != key and r.native_id_hash == replacement.native_id_hash for k, r in records.items()):
        raise StateError("One Gradebook assignment has multiple Blackboard sync records")
    if previous and previous.latest_at:
        before_version, before_due = previous.latest_source()
        after_version, after_due = replacement.latest_source()
        if (after_version is None or after_version < before_version
                or (after_version == before_version and after_due is not None and after_due != before_due)):
            raise StateError("Conflicting Blackboard deadline observation")
    if previous and previous.source_at is not None:
        if replacement.source_at is None:
            raise StateError("Blackboard source revision cannot be removed")
        before = datetime.fromisoformat(previous.source_at)
        after = datetime.fromisoformat(replacement.source_at)
        if after < before:
            raise StateError("Conflicting Blackboard source revision")
        # A withdrawal or conflicting feed blocks the same revision from becoming active again.
        if after == before and replacement.source_due_at is not None:
            if (previous.source_due_at is None or datetime.fromisoformat(replacement.source_due_at)
                    != datetime.fromisoformat(previous.source_due_at)):
                raise StateError("Conflicting Blackboard source revision")
    same_binding = False
    if previous:
        # While a creation is awaiting confirmation the same QQ resource can be rescheduled.
        due = replacement.due_at if previous.status == "pending" and replacement.visible_hash else previous.due_at
        same_binding = replace(previous, due_at=due, native_id_hash=replacement.native_id_hash,
                               write_unconfirmed=replacement.write_unconfirmed,
                               visible_hash=replacement.visible_hash, source_at=replacement.source_at,
                               latest_at=replacement.latest_at, latest_due_at=replacement.latest_due_at,
                               attempted_source_at=replacement.attempted_source_at,
                               source_due_at=replacement.source_due_at) == replacement
    if not same_binding and replacement.status not in _TRANSITIONS[previous.status if previous else None]:
        raise StateError("Invalid Blackboard synchronization transition")
    return records | {key: replacement}


_thread_locks = threading.local()


@contextmanager
def _file_lock(path):
    path = path.resolve()
    key = (os.getpid(), path)
    if not hasattr(_thread_locks, "held"):
        _thread_locks.held = set()
    held = _thread_locks.held
    if key in held:
        yield
        return
    # Keep the lock file in place. Closing the descriptor releases the OS lock,
    # including when the process exits before QQ sends its acknowledgement.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno != errno.EACCES:
                        raise
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)


class FileSyncState:
    def __init__(self, path, scope):
        _validate_hash(scope)
        self.path = Path(path)
        self.scope = scope

    def writer_lock(self):
        return _file_lock(self.path.with_name(self.path.name + ".lock"))

    def snapshot(self):
        try:
            with self.path.open("rb") as source:
                return _decode(self.scope, source.read(MAX_STATE_BYTES + 1))
        except FileNotFoundError:
            return None
        except OSError:
            raise StateError("Could not read Blackboard synchronization state") from None

    def _write(self, records):
        data = _encode(self.scope, records)
        file = None
        try:
            with NamedTemporaryFile(dir=self.path.parent, prefix=".blackboard-sync-", delete=False) as temp:
                file = Path(temp.name)
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
            file.replace(self.path)
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if file is not None:
                file.unlink(missing_ok=True)

    def initialize(self, records):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.writer_lock():
                if self.snapshot() is not None:
                    raise StateError("Blackboard synchronization state is already initialized")
                self._write(records)
        except OSError:
            raise StateError("Could not persist Blackboard synchronization state") from None

    def set(self, key, expected, record, *, merge_from=None, previous_node_uid=None):
        try:
            with self.writer_lock():
                next_records = _advance(self.snapshot(), key, expected, record, merge_from=merge_from,
                                        previous_node_uid=previous_node_uid)
                if record != expected or merge_from is not None:
                    self._write(next_records)
        except OSError:
            raise StateError("Could not persist Blackboard synchronization state") from None


def _sha(value):
    if not isinstance(value, str) or not _GIT_SHA.fullmatch(value):
        raise StateError("Invalid GitHub synchronization object")
    return value


class GitHubSyncState:
    def __init__(self, repository, token, scope, *, client=None):
        _validate_hash(scope)
        if (not isinstance(repository, str) or not _REPO.fullmatch(repository)
                or repository.rsplit("/", 1)[1] in (".", "..")):
            raise StateError("Invalid GitHub synchronization repository")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,1024}", token):
            raise StateError("A GitHub synchronization token is required")
        self.repository = repository
        self.scope = scope
        self._token = token
        self._client = client or build_opener(NoRedirect())

    def writer_lock(self):
        repository_id = sha256(self.repository.casefold().encode()).hexdigest()
        return _file_lock(Path(gettempdir()) / f"sustech-ddl-github-{repository_id}.lock")

    def _request(self, method, path, data=None, *, allow_missing=False):
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode("utf-8")
        request = Request(f"https://api.github.com/repos/{self.repository}{path}", data=data,
                          headers=headers, method=method)
        try:
            with self._client.open(request, timeout=20) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            error.close()
            if error.code == 404 and allow_missing:
                return None
            raise StateError(f"GitHub synchronization state request failed (HTTP {error.code})") from None
        except (TimeoutError, URLError, OSError):
            raise StateError("GitHub synchronization state request failed") from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise StateError("GitHub synchronization state response is too large")
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            raise StateError("Invalid GitHub synchronization state response") from None
        if not isinstance(obj, dict):
            raise StateError("Invalid GitHub synchronization state response")
        return obj

    def _head(self, *, allow_missing=False):
        data = self._request("GET", f"/git/ref/heads/{STATE_BRANCH}", allow_missing=allow_missing)
        if data is None:
            return None
        reference = data.get("object")
        if (data.get("ref") != f"refs/heads/{STATE_BRANCH}" or not isinstance(reference, dict)
                or reference.get("type") != "commit"):
            raise StateError("Invalid GitHub synchronization branch")
        return _sha(reference.get("sha"))

    def _load(self):
        repo = self._request("GET", "")
        name = repo.get("full_name")
        if (repo.get("private") is not True or repo.get("visibility") != "private" or not isinstance(name, str)
                or name.casefold() != self.repository.casefold() or repo.get("default_branch") == STATE_BRANCH):
            raise StateError("Synchronization state requires a separate branch in a private repository")
        head = self._head(allow_missing=True)
        if head is None:
            return None, None
        commit = self._request("GET", f"/git/commits/{head}").get("tree")
        if not isinstance(commit, dict):
            raise StateError("Invalid GitHub synchronization commit")
        tree_sha = _sha(commit.get("sha"))
        tree = self._request("GET", f"/git/trees/{tree_sha}")
        files = tree.get("tree")
        if (tree.get("truncated") is not False or not isinstance(files, list) or len(files) != 1
                or not isinstance(files[0], dict) or files[0].get("path") != STATE_FILENAME
                or files[0].get("mode") != "100644" or files[0].get("type") != "blob"):
            raise StateError("Unexpected GitHub synchronization branch contents")
        blob_sha = _sha(files[0].get("sha"))
        blob = self._request("GET", f"/git/blobs/{blob_sha}")
        content = blob.get("content")
        if blob.get("encoding") != "base64" or not isinstance(content, str):
            raise StateError("Invalid GitHub synchronization blob")
        try:
            raw = base64.b64decode("".join(content.split()), validate=True)
        except (ValueError, binascii.Error):
            raise StateError("Invalid GitHub synchronization blob") from None
        return head, _decode(self.scope, raw)

    def snapshot(self):
        return self._load()[1]

    def _write(self, head, records):
        content = base64.b64encode(_encode(self.scope, records)).decode("ascii")
        blob = _sha(self._request("POST", "/git/blobs", {"content": content, "encoding": "base64"}).get("sha"))
        file = {"path": STATE_FILENAME, "mode": "100644", "type": "blob", "sha": blob}
        tree = _sha(self._request("POST", "/git/trees", {"tree": [file]}).get("sha"))
        # Identical writes started in the same second still need distinct sibling commits.
        commit = _sha(self._request("POST", "/git/commits", {
            "message": f"Record Blackboard synchronization state\n\n{uuid4().hex}",
            "tree": tree, "parents": [head] if head else [],
            "author": {"name": "SUSTech Deadline Assistant", "email": "blackboard-sync-state@users.noreply.github.com"},
        }).get("sha"))
        if head is None:
            self._request("POST", "/git/refs", {"ref": f"refs/heads/{STATE_BRANCH}", "sha": commit})
        else:
            self._request("PATCH", f"/git/refs/heads/{STATE_BRANCH}", {"sha": commit, "force": False})
        if self._head() != commit:
            raise StateError("Could not verify GitHub synchronization state")

    def initialize(self, records):
        with self.writer_lock():
            head, prior = self._load()
            if prior is not None:
                raise StateError("Blackboard synchronization state is already initialized")
            self._write(head, records)

    def set(self, key, expected, record, *, merge_from=None, previous_node_uid=None):
        with self.writer_lock():
            head, old = self._load()
            next_records = _advance(old, key, expected, record, merge_from=merge_from,
                                    previous_node_uid=previous_node_uid)
            if record != expected or merge_from is not None:
                self._write(head, next_records)
