"""Persist the creation attempt before sending it and acknowledge it after QQ readback."""

from dataclasses import replace
from datetime import datetime
from hashlib import sha256
import json
import re
from urllib.parse import unquote

from sync_demo import CalendarError, stamp

from .blackboard_sync_state import StateError, SyncRecord
from .calendar_sink import BEIJING, CreationRejected, escape, identity_from_hash
from .model import Candidate
from .reconcile import Decision
from .sources.blackboard import SUSTECH_ID, gradebook_node_aliases, stable_event_id


_AWAITING_CREATION = {"pending", "retryable"}
_CAN_CREATE = {"observed", "retryable"}


def _blackboard(item):
    return item.kind == "assignment" and item.key.startswith("bb:")


def _key(item):
    return item.calendar_key_hash()


def _visible_hash(item: Candidate) -> str:
    fields = [escape(item.title), stamp(item.starts_at), stamp(item.ends_at) if item.ends_at else None,
              escape(item.location or "")]
    return sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _with_newer_revision(record, item):
    if item.source_at and (record.source_at is None or item.source_at > datetime.fromisoformat(record.source_at)):
        return replace(record, source_at=item.source_at.isoformat(), source_due_at=item.starts_at.isoformat())
    return record


def _withdrawal_probe(key, version):
    if (not isinstance(key, str) or not key.startswith("bb:")
            or not isinstance(version, datetime) or version.utcoffset() is None):
        raise StateError("Invalid Blackboard withdrawal evidence")
    # Cancellation notices need not contain a deadline. This value is used
    # only to identify the QQ resource while scanning the calendar.
    return Candidate(key, "assignment", "", "", version)


def _withdrawn_record(record, version):
    if record.source_at and version < datetime.fromisoformat(record.source_at):
        return record
    if record.status in _AWAITING_CREATION and record.source_due_at is not None:
        record = replace(record, attempted_source_at=record.source_at)
    return replace(record, source_at=version.isoformat(), source_due_at=None, write_unconfirmed=False)


def _remember(record, version, due):
    """Record a source deadline without marking it as a requested QQ write."""
    if record is None:
        return SyncRecord("observed", source_at=version.isoformat(), source_due_at=due.isoformat())
    current, current_due = record.latest_source()
    if current is None or version > current:
        return replace(record, latest_at=version.isoformat(), latest_due_at=due.isoformat())
    if version == current and current_due is not None and due != current_due:
        return _withdrawn_record(record, version)
    return record


def _belongs(appointment, key, record):
    if appointment.marker is not None:
        return appointment.marker == key
    if record and record.qq_uid_hash:
        return appointment.qq_uid_hash == record.qq_uid_hash
    resource, uid = identity_from_hash(key)
    return unquote(appointment.resource) == resource or appointment.qq_uid_hash == sha256(uid.encode("utf-8")).hexdigest()


class HandshakeCalendar:
    def __init__(self, calendar, store, *, apply=False, legacy_semester_ids=()):
        self.calendar = calendar
        self.store = store
        self.apply_enabled = apply
        self.legacy_semester_ids = legacy_semester_ids
        records = store.snapshot()
        self.initialized = records is not None
        self.records = dict(records or {})
        self.lookups = {}
        self.collection = None
        self.inventory_members = {}
        self.checked = set()
        self.confirmations = 0
        self.identity_conflicts = {}
        self.native_ids = {key: record.native_id_hash for key, record in self.records.items()
                           if record.native_id_hash}

    def _move_binding(self, origin, target, merged):
        if self.apply_enabled:
            self.store.set(target, self.records.get(target), merged, merge_from=(origin, self.records[origin]))
        self.records[target] = merged
        del self.records[origin]
        self.native_ids.pop(origin, None)
        self.identity_conflicts.pop(origin, None)
        self.native_ids[target] = merged.native_id_hash

    def _rebind_surviving_marker(self, item, native, origin, target):
        previous = self.records.get(origin)
        if (target in self.records or not previous or previous.native_id_hash != native
                or previous.status != "confirmed" or previous.write_unconfirmed):
            return False
        # QQ may rewrite names and UIDs. Check the saved path as well as the entire
        # listing for the old binding before transferring it to one explicit marker.
        missing, ambiguous = self._lookup(item, origin)
        if missing is not None or ambiguous:
            return False
        survivor, ambiguous = self._lookup(item, target)
        if survivor is None or ambiguous or survivor.marker != target:
            return False
        self._move_binding(origin, target, replace(previous, resource=survivor.resource,
                                                   qq_uid_hash=survivor.qq_uid_hash))
        return True

    def _bound_item(self, item, *, check_calendar=False):
        """Resolve a native Gradebook ID to its one durable QQ marker, across term changes."""
        match = SUSTECH_ID.fullmatch(item.key.rsplit(":", 1)[-1])
        if not match:
            return item
        aliases = gradebook_node_aliases(match[1], item.source_id)
        native = sha256(stable_event_id(match[1]).encode()).hexdigest()
        node_uids = {sha256(uid.encode()).hexdigest(): uid for uid in aliases}
        prefixes = {item.key.rsplit(":", 1)[0], *(f"bb:{term}" for term in self.legacy_semester_ids)}
        candidates = set(node_uids)
        candidates.update(sha256(f"{prefix}:{uid}".encode()).hexdigest() for prefix in prefixes for uid in aliases)
        bound_records = {key for key, r in self.records.items() if r.native_id_hash in node_uids}
        if len(bound_records) == 1:
            bound, = bound_records
            prior = self.records[bound]
            if prior.native_id_hash != native:
                # Keep QQ's historical marker, path and revision. Only the ledger's
                # source ID changes, so a subsequent export from any node can find it.
                canonical = replace(prior, native_id_hash=native)
                if self.apply_enabled:
                    self.store.set(bound, prior, canonical, previous_node_uid=node_uids[prior.native_id_hash])
                self.records[bound] = canonical
                self.native_ids[bound] = native
        known = set(bound_records)
        known.update(candidates.intersection(self.records))
        # Older releases stored a term-specific marker and retained no native ID.
        # Spot both known marker formats even when QQ renamed the original path.
        inventory = self._scan(item) if check_calendar else (self.collection or ())
        if check_calendar:
            listed = {unquote(a.resource) for a in inventory}
            paths = sorted({identity_from_hash(alias)[0] for alias in candidates} - listed)
            if hasattr(type(self.calendar), "read_members"):
                found = any(self.calendar.read_members(item, paths).values())
            else:
                found = any(self.calendar.read_appointment(item, path) is not None for path in paths)
            if found:
                raise CalendarError("QQ list and legacy appointment lookup disagree")
        present = {candidate for candidate in candidates | known
                   if any(_belongs(a, candidate, self.records.get(candidate)) for a in inventory)}
        # An expected old path or UID may carry a contradictory marker. Route it
        # through _lookup's ownership checks instead of treating that alias as absent.
        paths = {unquote(a.resource) for a in inventory}
        uids = {a.qq_uid_hash for a in inventory}
        for candidate in candidates:
            path, uid = identity_from_hash(candidate)
            if path in paths or sha256(uid.encode()).hexdigest() in uids:
                present.add(candidate)
        known.update(present)
        if len(bound_records) <= 1 and len(known) == 2 and native in known and native not in present:
            # QQ was offline when an observation was stored under the new stable
            # key. Once an old marker is proven, atomically move that evidence.
            observation = self.records.get(native)
            if observation and observation.status == "observed" and observation.native_id_hash == native:
                legacy, = known - {native}
                prior = self.records.get(legacy)
                version, due = observation.latest_source()
                if prior is None:
                    merged = observation
                elif due is not None:
                    merged = _remember(prior, version, due)
                elif prior.latest_source()[0] is None or version >= prior.latest_source()[0]:
                    merged = _withdrawn_record(prior, version)
                else:
                    merged = prior
                merged = replace(merged, native_id_hash=native)
                self._move_binding(native, legacy, merged)
                known = {legacy}
        if check_calendar and len(known) == 2 and len(present) == 1 and known <= candidates:
            target, = present
            origin, = known - present
            if self._rebind_surviving_marker(item, native, origin, target):
                known = {target}
        if len(known) > 1:
            # Keep source evidence on the one bound ledger record. If QQ is our
            # only evidence, retain it under the native ID until one marker survives.
            bound = next((key for key in sorted(bound_records) if self.native_ids.get(key) == native),
                         min(bound_records) if bound_records else native)
            self.identity_conflicts[bound] = known
            self.native_ids.setdefault(bound, native)
            return replace(item, blackboard_key_hash=bound)
        self.identity_conflicts.pop(native, None)
        digest = next(iter(known), native)
        self.identity_conflicts.pop(digest, None)
        self.native_ids[digest] = native
        return replace(item, blackboard_key_hash=digest)

    def _unmapped_legacy(self, item, key):
        if not item.blackboard_key_hash or self.legacy_semester_ids:
            return False
        legacy = sha256(item.key.encode("utf-8")).hexdigest()
        if key == legacy and key in self.records:
            return False
        # Other unlinked legacy hashes cannot be reversed to disprove a match.
        if any(k != key and not record.native_id_hash for k, record in self.records.items()):
            return True
        return any(a.marker and a.marker != key and a.marker not in self.records for a in self.collection or ())

    def _scan(self, item, *, refresh=False):
        if refresh:
            self.collection = None
        if self.collection is None:
            if hasattr(type(self.calendar), "read_inventory"):
                self.inventory_members = self.calendar.read_inventory(item, self.inventory_members)
                self.collection = tuple(self.inventory_members.values())
                return self.collection
            appointments = []
            for resource in self.calendar.list_resources():
                appointment = self.calendar.read_appointment(item, resource)
                if appointment is None:
                    raise CalendarError("QQ list and appointment lookup disagree")
                appointments.append(appointment)
            self.collection = tuple(appointments)
        return self.collection

    def _lookup(self, item, key, *, scan=False, refresh=False):
        record = self.records.get(key)
        primary, client_uid = identity_from_hash(key)
        saved = record.resource if record else None
        appointments = self._scan(item, refresh=refresh)
        expected_names = {name for name in (saved, primary) if name is not None}
        expected_paths = {unquote(name) for name in expected_names}
        listed_paths = {unquote(a.resource) for a in appointments}
        for name in expected_names:
            if unquote(name) not in listed_paths and self.calendar.read_appointment(item, name) is not None:
                raise CalendarError("QQ list and appointment lookup disagree")

        matches = [a for a in appointments if _belongs(a, key, record)]
        known_uids = {a.qq_uid_hash for a in matches}
        known_uids.add(sha256(client_uid.encode("utf-8")).hexdigest())
        if record and record.qq_uid_hash:
            known_uids.add(record.qq_uid_hash)
        if any((unquote(a.resource) in expected_paths or a.qq_uid_hash in known_uids)
               and not _belongs(a, key, record) for a in appointments):
            return None, True
        if len(matches) > 1:
            return None, True
        if matches:
            appointment, = matches
            if appointment.current is None:
                return None, True
            managed_path = re.fullmatch(r"sustech-ddl-([0-9a-f]{64})\.ics", unquote(appointment.resource), re.I)
            if managed_path and managed_path[1].lower() != key:
                return None, True
            if appointment.current.key != item.key:
                current = self.calendar.read_appointment(item, appointment.resource)
                if not current or (current.qq_uid_hash, current.marker) != (appointment.qq_uid_hash, appointment.marker):
                    raise CalendarError("QQ appointment changed during lookup")
                appointment = current
            return appointment, False

        linked_uids = {record.qq_uid_hash for record in self.records.values() if record.qq_uid_hash}
        linked_uids.update(a.qq_uid_hash for a in appointments if a.marker in self.records)
        ambiguous = not scan and any(a.current is not None and a.marker is None and a.qq_uid_hash not in linked_uids
                                     for a in appointments)
        return None, ambiguous

    def _set(self, key, updated, *, verify=False):
        before = self.records.get(key)
        if key in self.native_ids:
            updated = replace(updated, native_id_hash=self.native_ids[key])
        if before != updated or verify:
            if self.apply_enabled:
                self.store.set(key, before, updated)
            self.records[key] = updated

    @staticmethod
    def _confirmed(appointment, previous=None):
        record = replace(previous or SyncRecord("confirmed"), status="confirmed", due_at=None,
                         resource=appointment.resource, qq_uid_hash=appointment.qq_uid_hash, visible_hash=None,
                         attempted_source_at=None)
        if record.source_at and record.source_due_at is None:
            return record
        return _with_newer_revision(record, appointment.current)

    def _observe(self, item, key, appointment):
        if not self.initialized:
            return
        record = self.records.get(key)
        if not _belongs(appointment, key, record):
            raise CalendarError("QQ readback does not identify the Blackboard assignment")
        guarded = record and (record.write_unconfirmed or record.status in _AWAITING_CREATION)
        if record is None or (not guarded and record.status in ("confirmed", "observed")):
            self._set(key, self._confirmed(appointment, record))
            return
        if record.source_at and record.source_due_at is None:
            if record.status in _AWAITING_CREATION:
                if record.visible_hash:
                    matches_attempt = record.visible_hash == _visible_hash(appointment.current)
                else:
                    matches_attempt = appointment.current.starts_at == datetime.fromisoformat(record.due_at)
                revision = datetime.fromisoformat(record.attempted_source_at) if record.attempted_source_at else None
                if matches_attempt and appointment.current.source_at in (None, revision):
                    self._set(key, self._confirmed(appointment, record))
                    self.confirmations += 1
            return
        seen = appointment.current
        expected_due = datetime.fromisoformat(record.source_due_at or record.due_at)
        revision = datetime.fromisoformat(record.source_at) if record.source_at else None
        visible_match = (item.title, item.starts_at, item.ends_at, item.location) == (
            seen.title, seen.starts_at, seen.ends_at, seen.location)
        # Old pending records did not retain a digest. Use the current notice if available.
        fields_verified = (_visible_hash(seen) == record.visible_hash if record.visible_hash
                           else not item.title or visible_match)
        acknowledged = seen.starts_at == expected_due and seen.source_at in (None, revision) and fields_verified
        if record.write_unconfirmed and not record.visible_hash:
            acknowledged = acknowledged and item.source_at == revision and visible_match
        # Only a matching newer source notice can corroborate an unexpected higher QQ revision.
        if (visible_match and item.source_at and _key(item) == key and item.source_at == seen.source_at
                and (revision is None or item.source_at > revision)):
            acknowledged = True
        if acknowledged:
            self._set(key, self._confirmed(appointment, replace(record, write_unconfirmed=False)))
            if record.status in _AWAITING_CREATION:
                self.confirmations += 1
        elif record.status == "retryable":
            self._set(key, replace(record, status="pending", resource=appointment.resource,
                                    qq_uid_hash=appointment.qq_uid_hash))

    def record_withdrawal(self, key, version):
        probe = _withdrawal_probe(key, version)
        if not self.initialized:
            return "review"
        probe = self._bound_item(probe)
        digest = _key(probe)
        unmapped = digest not in self.records and self._unmapped_legacy(probe, digest)
        record = self.records.get(digest) or SyncRecord("observed")
        current, current_due = record.latest_source()
        if current and version < current:
            return "skip"
        conflict = version == current and current_due is not None
        self._set(digest, _withdrawn_record(record, version))
        return "review" if conflict or unmapped or digest in self.identity_conflicts else "skip"

    def record_deadline_observation(self, key, version, due):
        probe = _withdrawal_probe(key, version)
        if not self.initialized:
            return "review"
        probe = self._bound_item(probe)
        digest = _key(probe)
        unmapped = digest not in self.records and self._unmapped_legacy(probe, digest)
        record = self.records.get(digest)
        current, current_due = record.latest_source() if record else (None, None)
        self._set(digest, _remember(record, version, due))
        return "review" if unmapped or digest in self.identity_conflicts or (current == version and due != current_due) else "skip"

    def bootstrap(self, items):
        if self.initialized:
            raise StateError("The Blackboard sync state is already initialized")
        withdrawn = getattr(items, "withdrawn", {})
        observed = getattr(items, "observed_deadlines", {})
        active = tuple(getattr(items, "candidates", items))
        if not all(_blackboard(item) and item.key not in withdrawn for item in active):
            raise StateError("Invalid Blackboard baseline")
        items = (active + tuple(_withdrawal_probe(key, version) for key, version in withdrawn.items())
                 + tuple(_withdrawal_probe(key, version) for key, (version, _) in observed.items()))
        if not items:
            raise StateError("A nonempty Blackboard baseline is required")
        inventory = {unquote(a.resource): a for a in self._scan(items[0], refresh=True)}
        records = {}
        used = set()
        conflicting_paths = set()
        missing_upcoming = False
        missing_expired = []
        deadline_day = self.calendar.deadline_day
        for item in items:
            item = self._bound_item(item, check_calendar=True)
            key = _key(item)
            if key in self.identity_conflicts:
                conflicting_paths.update(path for path, a in inventory.items()
                                         if any(_belongs(a, alias, None) for alias in self.identity_conflicts[key]))
                if item.key in withdrawn:
                    records[key] = _withdrawn_record(SyncRecord("observed"), withdrawn[item.key])
                elif item.key in observed:
                    records[key] = _remember(None, *observed[item.key])
                elif item.source_at:
                    records[key] = _remember(None, item.source_at, item.starts_at)
                self.native_ids[key] = key
                continue
            primary, _ = identity_from_hash(key)
            appointment, conflict = self._lookup(item, key, scan=True)
            conflict = conflict or (appointment is not None and unquote(appointment.resource) in used)
            if conflict:
                claimed_uids = {a.qq_uid_hash for a in inventory.values() if _belongs(a, key, None)}
                conflicting_paths.update(path for path, a in inventory.items()
                                         if a.qq_uid_hash in claimed_uids and a.marker in (None, key))
            if item.key in withdrawn or item.key in observed:
                record = None
                if conflict:
                    record = SyncRecord("unverified", due_at=item.starts_at.isoformat(), resource=primary)
                elif appointment:
                    used.add(unquote(appointment.resource))
                    record = self._confirmed(appointment)
                if item.key in observed:
                    records[key] = _remember(record, *observed[item.key])
                else:
                    records[key] = _withdrawn_record(record or SyncRecord("observed"), withdrawn[item.key])
                continue
            upcoming = deadline_day is None or item.starts_at.astimezone(BEIJING).date() >= deadline_day
            if conflict:
                record = SyncRecord("unverified", due_at=item.starts_at.isoformat(), resource=primary)
                records[key] = _with_newer_revision(record, item)
                continue
            if appointment is None:
                if upcoming:
                    missing_upcoming = True
                else:
                    missing_expired.append((key, item))
                if item.source_at:
                    records[key] = _with_newer_revision(SyncRecord("observed"), item)
                continue
            used.add(unquote(appointment.resource))
            record = self._confirmed(appointment)
            if (item.source_at is not None and item.source_at == appointment.current.source_at
                    and item.starts_at != appointment.current.starts_at):
                record = _withdrawn_record(record, item.source_at)
            else:
                record = _with_newer_revision(record, item)
            records[key] = record
        # QQ may rewrite both a resource path and its UID. An unidentified legacy
        # appointment could belong to any missing assignment, even after a reschedule.
        possible_assignments = {path for path, a in inventory.items() if a.current is not None or a.marker}
        unknown = possible_assignments - used - conflicting_paths
        if (missing_upcoming or not used) and any(
                not self.legacy_semester_ids or inventory[path].marker is None for path in unknown):
            raise StateError("QQ contains an unidentified appointment for the Blackboard baseline")
        # An unclaimed old event might be the expired assignment under a rewritten UID.
        # A fully accounted-for collection can safely accept a future extension.
        if possible_assignments - used:
            for key, item in missing_expired:
                path, _ = identity_from_hash(key)
                record = SyncRecord("unverified", due_at=item.starts_at.isoformat(), resource=path)
                records[key] = _with_newer_revision(record, item)
        records = {key: replace(record, native_id_hash=self.native_ids.get(key))
                   for key, record in records.items()}
        self.store.initialize(records)
        self.records = records
        self.initialized = True
        return len(used)

    def get(self, item):
        if not _blackboard(item):
            return self.calendar.get(item)
        item = self._bound_item(item, check_calendar=True)
        key = _key(item)
        if key in self.identity_conflicts:
            return None
        if key in self.records and self.records[key].native_id_hash != self.native_ids.get(key):
            self._set(key, self.records[key])
        self.checked.add(key)
        appointment, conflict = self._lookup(item, key)
        self.lookups[key] = (appointment, conflict, item)
        if appointment:
            record = self.records.get(key)
            seen = appointment.current
            if (record and record.source_at and record.source_due_at is None
                    and item.source_at and item.source_at > datetime.fromisoformat(record.source_at)
                    and item.source_at == seen.source_at and item.starts_at == seen.starts_at):
                self._set(key, _with_newer_revision(record, item))
            self._observe(item, key, appointment)
            return appointment.current
        return None

    def plan_deadline(self, old, item):
        if _blackboard(item):
            item = self._bound_item(item)
            key = _key(item)
            if key in self.identity_conflicts:
                if self.initialized and item.source_at:
                    self._set(key, _remember(self.records.get(key), item.source_at, item.starts_at))
                return Decision("review", item)
            record = self.records.get(key)
            revision, due = record.latest_source() if record else (None, None)
            if revision:
                if item.source_at and item.source_at < revision:
                    return Decision("skip", item)
                if item.source_at == revision and item.starts_at != due:
                    if due is not None:
                        self.record_withdrawal(item.key, revision)
                    return Decision("review", item)
                if item.source_at is None and (item.starts_at != due or old is None or old.starts_at != due):
                    return Decision("review", item)
                if (old and old.source_at and (record.write_unconfirmed or record.status in _AWAITING_CREATION)
                        and old.source_at > (item.source_at or revision)):
                    raise CalendarError("QQ returned an unexpected revision for an unconfirmed write")
            if old is None:
                _, conflict, _ = self.lookups.get(key, (None, True, None))
                if (not self.initialized or conflict or self._unmapped_legacy(item, key)
                        or (record and record.status not in _CAN_CREATE)):
                    if self.initialized and item.source_at:
                        self._set(key, _remember(record, item.source_at, item.starts_at))
                    return Decision("review", item)
        decision = self.calendar.plan_deadline(old, item)
        if (decision and _blackboard(item) and self.initialized and item.source_at and
                (decision.action in ("skip", "review") or decision.item.starts_at != item.starts_at)):
            self._set(key, _remember(record, item.source_at, item.starts_at))
        if (decision and decision.action == "advance" and _blackboard(item)
                and record and record.status == "confirmed" and not record.write_unconfirmed
                and record.source_due_at and decision.item.source_at == datetime.fromisoformat(record.source_at)
                and decision.item.starts_at == datetime.fromisoformat(record.source_due_at)):
            return Decision("skip", decision.item)
        return decision

    def apply(self, decision):
        item = decision.item
        if not _blackboard(item):
            return self.calendar.apply(decision)
        if not self.apply_enabled or not self.initialized:
            raise StateError("A writable initialized Blackboard sync state is required")
        with self.store.writer_lock():
            return self._apply_blackboard(decision)

    def _apply_blackboard(self, decision):
        item = decision.item
        key = _key(item)
        appointment, conflict, source = self.lookups.get(key, (None, True, None))
        record = self.records.get(key)
        if source is None or self.plan_deadline(appointment.current if appointment else None, source) != decision:
            raise StateError("Blackboard decision no longer matches the recorded revision")
        if decision.action in ("update", "advance") and appointment and not conflict:
            fresh, conflict = self._lookup(item, key, refresh=True)
            rebound = self._bound_item(item, check_calendar=True)
            if (conflict or _key(rebound) != key or _key(rebound) in self.identity_conflicts or fresh is None
                    or (fresh.resource, fresh.qq_uid_hash, fresh.marker)
                    != (appointment.resource, appointment.qq_uid_hash, appointment.marker)):
                raise CalendarError("QQ appointment was moved or duplicated before update")
            if decision.action == "advance" and record.status == "confirmed" and not record.write_unconfirmed:
                current = self.calendar.read_appointment(item, appointment.resource)
                if (not current or (current.qq_uid_hash, current.marker) != (appointment.qq_uid_hash, appointment.marker)
                        or self.calendar.plan_deadline(current.current, item) != decision):
                    raise CalendarError("QQ changed before advancing the Blackboard revision")
                self._set(key, _with_newer_revision(record, item), verify=True)
                return
            target = _with_newer_revision(record, item)
            if (item.source_at and target.source_due_at and target.status == "confirmed"
                    and item.source_at == datetime.fromisoformat(target.source_at)
                    and item.starts_at == datetime.fromisoformat(target.source_due_at)):
                target = replace(target, write_unconfirmed=True, visible_hash=_visible_hash(item))
            elif target.status == "confirmed" and target.source_at is None and decision.action == "update":
                target = replace(target, due_at=item.starts_at.isoformat(), write_unconfirmed=True,
                                 visible_hash=_visible_hash(item))
            elif target.status in _AWAITING_CREATION:
                target = replace(target, due_at=item.starts_at.isoformat(), visible_hash=_visible_hash(item))
            self._set(key, target, verify=True)
            updated = self.calendar.update_appointment(decision, appointment)
            self.collection = None
            self._observe(item, key, updated)
            return
        if (decision.action != "create" or self.calendar.existing_only or conflict
                or (record and record.status not in _CAN_CREATE)):
            raise StateError("Blackboard creation is not eligible")
        existing, conflict = self._lookup(item, key, refresh=True)
        rebound = self._bound_item(item, check_calendar=True)
        if (conflict or _key(rebound) != key or _key(rebound) in self.identity_conflicts
                or self._unmapped_legacy(item, key) or existing is not None):
            raise CalendarError("QQ inventory changed before creation")
        due_at = item.starts_at.isoformat()
        resource, _ = identity_from_hash(key)
        pending = replace(record or SyncRecord("pending"), status="pending", due_at=due_at,
                          resource=resource, visible_hash=_visible_hash(item))
        pending = _with_newer_revision(pending, item)
        self._set(key, pending)
        self.collection = None
        try:
            created = self.calendar.create_appointment(item, key)
        except CreationRejected:
            self._set(key, replace(pending, status="retryable"))
            raise
        self._observe(item, key, created)

    def finish(self):
        errors = 0
        for key, record in tuple(self.records.items()):
            check_update = record.write_unconfirmed and record.visible_hash is not None
            if key in self.checked:
                if record.write_unconfirmed:
                    errors += 1
                continue
            if record.status not in _AWAITING_CREATION and not check_update:
                if record.write_unconfirmed:
                    errors += 1
                continue
            self.checked.add(key)
            due = datetime.fromisoformat(record.source_due_at or record.due_at)
            item = Candidate(f"bb:handshake:{key}", "assignment", "", "", due)
            try:
                appointment, conflict = self._lookup(item, key)
                if appointment and not conflict:
                    self._observe(item, key, appointment)
                if check_update and self.records[key].write_unconfirmed:
                    errors += 1
            except (CalendarError, StateError):
                errors += 1
        return {
            "creation_confirmed": self.confirmations,
            "pending_confirmation": sum(record.status in _AWAITING_CREATION for record in self.records.values()),
            "confirmation_errors": errors,
        }
