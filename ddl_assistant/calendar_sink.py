import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

from sync_demo import CalendarError, PROBE_DESCRIPTION, PROBE_SUMMARY, RESOURCE as PROBE_RESOURCE, transport, stamp
from .ical import events, timestamp, unescape, value
from .model import Candidate
from .reconcile import Decision, plan_change
from .sources.blackboard import strip_title_separator

FIELDS = {"UID","DTSTAMP","DTSTART","DTEND","SUMMARY","LOCATION","SEQUENCE","TRANSP",
          "X-SUSTECH-SOURCE-AT"}
DAV = "{DAV:}"
CALDAV = "{urn:ietf:params:xml:ns:caldav}"
ASSIGNMENT_MARKER = "X-SUSTECH-ASSIGNMENT-ID"
SHA256 = re.compile(r"[a-f0-9]{64}")


class CreationRejected(CalendarError):
    """QQ explicitly rejected the create request before applying it."""


@dataclass(frozen=True)
class QQAppointment:
    current: Candidate | None
    resource: str
    qq_uid_hash: str
    marker: str | None
    etag: str | None
    body: bytes


def _strong_etag(tag):
    if re.fullmatch(r"[A-Za-z0-9_.:-]+", tag or ""):
        return '"' + tag + '"'
    if re.fullmatch(r'"[!\x23-\x7e]+"', tag or ""):
        return tag
    return None


def valid_qq_resource(resource: str) -> bool:
    if not re.fullmatch(r"(?:[A-Za-z0-9._~+@-]|%[A-Fa-f0-9]{2}){1,255}\.ics", resource, re.I):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_+@~-][A-Za-z0-9._~+@-]*\.ics", unquote(resource), re.I))

def identity(key):
    return identity_from_hash(hashlib.sha256(key.encode("utf-8")).hexdigest())


def identity_from_hash(key_hash):
    token = "sustech-ddl-" + key_hash
    return token + ".ics", token + "@sustech-ddl.invalid"

def escape(text):
    return text.replace("\\","\\\\").replace("\r\n","\n").replace("\r","\n").replace("\n","\\n").replace(";","\\;").replace(",","\\,")

def fold(line):
    out, current = [], ""
    for ch in line:
        if len((current+ch).encode("utf-8"))>75:
            out.append(current)
            current = " "
        current += ch
    return "\r\n".join([*out,current])

def serialize(item, uid, prior=None, advance=False, *, marker=None):
    if advance:
        if not prior or not item.source_at:
            raise CalendarError("No metadata update target")
        text = prior.decode("utf-8-sig")
        lines = re.sub(r"\r?\n[ \t]","",text).splitlines()
        key = "X-SUSTECH-SOURCE-AT:"
        if sum(x.startswith(key) for x in lines) != 1:
            raise CalendarError("Unexpected metadata structure")
        lines = [key+stamp(item.source_at) if x.startswith(key) else x for x in lines]
        return ("\r\n".join(map(fold,lines))+"\r\n").encode("utf-8")
    kept, sequence = [], 0
    if prior:
        ev, = events(prior)
        raw = re.sub(r"\r?\n[ \t]","",prior.decode("utf-8-sig"))
        seq = value(ev,"SEQUENCE")
        sequence = (int(seq) if seq.isdecimal() else 0) + 1
        for line in raw.splitlines():
            if line.upper().startswith(("ATTENDEE","ORGANIZER:","ORGANIZER;","METHOD:")):
                raise CalendarError("Refusing to update a meeting")
        # Retain VALARM blocks verbatim after unfolding/refolding; never send invitations.
        kept = [line for block in re.findall(r"^BEGIN:VALARM\r?\n.*?^END:VALARM(?=\r?$)",raw,re.M|re.S|re.I)
                for line in block.splitlines()]
    fields = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//SUSTech Deadline Assistant//EN","BEGIN:VEVENT",
              "UID:"+uid,"DTSTAMP:"+stamp(datetime.now(timezone.utc)), "DTSTART:"+stamp(item.starts_at),
              "SUMMARY:"+escape(item.title),"SEQUENCE:"+str(sequence),"TRANSP:TRANSPARENT"]
    if item.ends_at:
        fields.append("DTEND:"+stamp(item.ends_at))
    if item.location:
        fields.append("LOCATION:"+escape(item.location))
    if item.source_at:
        fields.append("X-SUSTECH-SOURCE-AT:"+stamp(item.source_at))
    if marker is not None:
        fields.append(f"{ASSIGNMENT_MARKER}:{marker}")
    return ("\r\n".join(map(fold,[*fields,*kept,"END:VEVENT","END:VCALENDAR"]))+"\r\n").encode("utf-8")

class CalendarSink:
    def __init__(self, request):
        self.request = request

    def _read(self, item):
        resource, uid = identity(item.key)
        status, headers, body = self.request("GET",resource)
        if status == 404:
            return None, None, None
        if status != 200:
            raise CalendarError(f"CalDAV read HTTP {status}")
        try:
            ev, = events(body)
            start = timestamp(ev,"DTSTART",timezone.utc)
            if value(ev,"UID")!=uid or not start or any(k in ev for k in ("ATTENDEE","ORGANIZER","RRULE","RECURRENCE-ID")):
                raise ValueError
            old = replace(item, title=unescape(value(ev,"SUMMARY")), starts_at=start,
                          ends_at=timestamp(ev,"DTEND",timezone.utc),
                          location=unescape(value(ev,"LOCATION")) or None,
                          source_at=timestamp(ev,"X-SUSTECH-SOURCE-AT",timezone.utc))
        except (ValueError, KeyError):
            raise CalendarError("Unsafe or unrelated calendar object") from None
        return old, headers.get("ETag"), body

    def get(self, item):
        return self._read(item)[0]

    def apply(self, decision: Decision):
        item = decision.item
        old, etag, body = self._read(item)
        current = plan_change(old,item)
        if current.action != decision.action:
            raise CalendarError("Calendar changed during sync")
        if old is None:
            guard = {"If-None-Match":"*"}
        else:
            if not etag or etag.startswith("W/"):
                raise CalendarError("Missing strong ETag; refusing to overwrite")
            guard = {"If-Match":etag}
        resource, uid = identity(item.key)
        status, _, _ = self.request("PUT",resource,guard,serialize(item,uid,body,decision.action=="advance"))
        if status not in (200,201,204):
            raise CalendarError(f"CalDAV write HTTP {status}")
        actual = self.get(item)
        if not actual or (actual.title,actual.starts_at,actual.ends_at,actual.location,actual.source_at) != (
                item.title,item.starts_at,item.ends_at,item.location,
                item.source_at.replace(microsecond=0) if item.source_at else None):
            raise CalendarError("Calendar write could not be verified")

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")


def patch_appointment(body, item, *, change_start, change_title, change_version):
    """Update the requested fields on the existing QQ appointment."""
    (ev,) = events(body)
    lines = re.sub(r"\r?\n[ \t]", "", body.decode("utf-8-sig")).splitlines()
    seq = value(ev, "SEQUENCE")
    if seq and not re.fullmatch(r"[0-9]{1,9}", seq):
        raise CalendarError("Unsafe QQ sequence")
    updates = {}
    if change_start or change_title:
        updates.update(DTSTAMP=stamp(datetime.now(timezone.utc)), SEQUENCE=str(int(seq or 0) + 1))
    if change_start:
        updates["DTSTART"] = stamp(item.starts_at)
        if "DTEND" in ev:
            updates["DTEND"] = stamp(item.starts_at)
    if change_version:
        updates["X-SUSTECH-SOURCE-AT"] = stamp(item.source_at)
    if change_title:
        updates["SUMMARY"] = escape(item.title)
    seen = set()
    out = []
    stack = []
    for line in lines:
        field, _, val = line.partition(":")
        name = field.split(";", 1)[0].upper()
        if name == "METHOD":
            raise CalendarError("Refusing to update a calendar with METHOD")
        if name == "BEGIN":
            stack.append(val.upper())
        if stack == ["VCALENDAR", "VEVENT"]:
            if name == "END" and val.upper() == "VEVENT":
                out.extend(f"{k}:{v}" for k,v in updates.items() if k not in seen)
            elif name in updates:
                if name in seen:
                    raise CalendarError("Ambiguous QQ appointment property")
                seen.add(name)
                line = name + ":" + updates[name]
        if name == "END":
            stack.pop()
        out.append(line)
    return ("\r\n".join(map(fold, out)) + "\r\n").encode("utf-8")


class QQCalendarSink(CalendarSink):
    """QQ rewrites UIDs and does not reliably support GET on event paths."""
    def __init__(self, request, collection_url, *, deadline_day=None, move_deadlines=True,
                 existing_only=False):
        super().__init__(request)
        self.path = urlsplit(collection_url).path.rstrip("/") + "/"
        self.deadline_day = deadline_day
        self.move_deadlines = move_deadlines
        self.existing_only = existing_only

    def plan_deadline(self, old, item):
        if self.deadline_day is None or item.kind != "assignment" or not item.key.startswith("bb:"):
            return None
        if old is None and self.existing_only:
            return Decision("review", item)
        if item.starts_at.astimezone(BEIJING).date() < self.deadline_day:
            return Decision("skip", item)
        if old and not self.move_deadlines and old.starts_at.astimezone(BEIJING).date() < self.deadline_day:
            return Decision("skip", item)
        if old is None:
            return plan_change(old, item)
        if (item.key != old.key or item.ends_at is not None or old.ends_at is not None or
                item.location != old.location):
            return Decision("review", item)
        if item.source_at and old.source_at and item.source_at < old.source_at:
            return Decision("skip", item)
        original = item.blackboard_assignment_title
        if old.title != item.title:
            previous_subject, _, previous_assignment = old.title.partition(" ｜ ")
            adds_course = original and item.course_code and old.title == original
            keeps_course = (original and not item.course_code and previous_subject and previous_assignment
                            and previous_assignment == strip_title_separator(original))
            if keeps_course:
                item = replace(item, title=old.title)
            elif not adds_course:
                return Decision("review", item)
        if item.starts_at != old.starts_at:
            if old.source_at and (item.source_at is None or item.source_at == old.source_at):
                return Decision("review", item)
            if not self.move_deadlines:
                # Leave this revision eligible if deadline moves are enabled later.
                item = replace(item, starts_at=old.starts_at, source_at=old.source_at)
        if item.source_at is None and old.source_at:
            item = replace(item, source_at=old.source_at)
        if old.starts_at == item.starts_at and old.title == item.title:
            if item.source_at != old.source_at:
                return Decision("advance", item, old.starts_at, old.title)
            return Decision("skip", item)
        return Decision("update", item, old.starts_at, old.title)

    def _member_path(self, row):
        href, = row.findall(DAV + "href")
        raw = href.text or ""
        if len(href) or not raw or any(not 33 <= ord(char) <= 126 for char in raw):
            raise ValueError
        parsed = urlsplit(raw)
        if (parsed.query or parsed.fragment or "?" in raw or "#" in raw
                or (parsed.scheme, parsed.netloc) not in (("", ""), ("https", "dav.qq.com"))):
            raise ValueError
        return parsed.path

    def list_resources(self) -> tuple[str, ...]:
        return tuple(self._resource_versions())

    def _resource_versions(self):
        status, _, data = self.request("PROPFIND", "", {"Depth": "1", "Content-Type": "application/xml"},
                                       b'<propfind xmlns="DAV:"><prop><resourcetype/><getetag/></prop></propfind>')
        if status != 207:
            raise CalendarError(f"QQ calendar collection HTTP {status}")
        try:
            listing = ET.fromstring(data)
            if listing.tag != DAV + "multistatus" or listing.find(DAV + "error") is not None:
                raise ValueError
            root_seen = False
            resources = {}
            for row in listing.findall(DAV + "response"):
                path = self._member_path(row)
                direct = row.findtext(DAV + "status")
                if direct is None:
                    member_present = any(
                        part.findtext(DAV + "status", default="").split()[1:2] == ["200"]
                        and part.find(DAV + "prop") is not None for part in row.findall(DAV + "propstat")
                    )
                else:
                    member_present = direct.split()[1:2] == ["200"]
                if not member_present or row.find(DAV + "error") is not None:
                    raise ValueError
                if path in (self.path, self.path.rstrip("/")):
                    if root_seen:
                        raise ValueError
                    root_seen = True
                    continue
                if not path.startswith(self.path):
                    raise ValueError
                resource = path[len(self.path):]
                if not valid_qq_resource(resource) or unquote(resource) in resources:
                    raise ValueError
                tags = [tag.text for part in row.findall(DAV + "propstat")
                        if part.findtext(DAV + "status", default="").split()[1:2] == ["200"]
                        for tag in part.findall(DAV + "prop/" + DAV + "getetag")]
                resources[unquote(resource)] = (resource, _strong_etag(tags[0]) if len(tags) == 1 else None)
            if not root_seen:
                raise ValueError
            return dict(resources.values())
        except (ValueError, ET.ParseError):
            raise CalendarError("QQ calendar collection could not be verified") from None

    def read_inventory(self, item, previous):
        """Revalidate cached members with the current Depth-1 listing before every write."""
        versions = self._resource_versions()
        members = {}
        missing = []
        for resource, tag in versions.items():
            cached = previous.get(resource)
            if tag and cached and _strong_etag(cached.etag) == tag:
                members[resource] = cached
            else:
                missing.append(resource)
        members.update(self.read_members(item, missing))
        if any(member is None for member in members.values()):
            raise CalendarError("QQ list and appointment lookup disagree")
        return members

    def read_members(self, item, resources):
        members = {}
        for offset in range(0, len(resources), 48):
            group = resources[offset:offset + 48]
            try:
                members.update(self._multiget(item, group))
            except CalendarError:
                if len(group) == 1:
                    raise
                # Older servers may return one href, or truncate a large REPORT.
                # Verify every requested path individually in that case.
                for resource in group:
                    members.update(self._multiget(item, [resource]))
        return members

    def read_appointment(self, item: Candidate, resource: str | None = None) -> QQAppointment | None:
        if resource is None:
            resource, _ = identity_from_hash(item.calendar_key_hash())
        appointment = self._multiget(item, [resource])[resource]
        if appointment and appointment.current is None:
            raise CalendarError("QQ appointment cannot be edited")
        return appointment

    def _multiget(self, item, resources):
        query = ET.Element(CALDAV + "calendar-multiget")
        props = ET.SubElement(query, DAV + "prop")
        ET.SubElement(props, DAV + "getetag")
        ET.SubElement(props, CALDAV + "calendar-data")
        requested = {}
        for resource in resources:
            if not valid_qq_resource(resource):
                raise CalendarError("Unsafe QQ appointment path")
            requested[unquote(self.path + resource)] = resource
            ET.SubElement(query, DAV + "href").text = self.path + resource
        status, _, body = self.request("REPORT", "",
                                       {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
                                       ET.tostring(query, encoding="utf-8"))
        if status != 207:
            raise CalendarError(f"QQ calendar lookup HTTP {status}; no write")
        try:
            listing = ET.fromstring(body)
            if listing.tag != DAV + "multistatus" or listing.find(DAV + "error") is not None:
                raise ValueError
            members = {}
            for row in listing.findall(DAV + "response"):
                path = self._member_path(row)
                name = path.removeprefix(self.path)
                if not path.startswith(self.path) or not valid_qq_resource(name):
                    raise ValueError
                resource = requested[unquote(path)]
                if resource in members or row.find(DAV + "error") is not None:
                    raise ValueError
                row_status = row.findtext(DAV + "status", default="").split()[1:2]
                if row_status == ["404"] and not row.findall(DAV + "propstat"):
                    members[resource] = None
                    continue
                if row_status and row_status != ["200"]:
                    raise ValueError
                props = {}
                for p in row.findall(DAV + "propstat"):
                    if p.findtext(DAV + "status", default="").split()[1:2] != ["200"]:
                        continue
                    for child in p.findall(DAV + "prop/*"):
                        if child.tag in props:
                            raise ValueError
                        props[child.tag] = child.text or ""
                data = props[CALDAV + "calendar-data"].encode("utf-8")
                members[resource] = self._parse_member(item, resource, props.get(DAV + "getetag"), data)
            if len(members) != len(resources):
                raise ValueError
            return members
        except (ValueError, KeyError, ET.ParseError):
            raise CalendarError("QQ readback could not verify the event path; no write") from None

    @staticmethod
    def _parse_member(item, resource, tag, data):
        components = events(data)
        uid, = {value(ev, "UID") for ev in components}
        if not uid:
            raise ValueError
        markers = {value(ev, ASSIGNMENT_MARKER) for ev in components if ASSIGNMENT_MARKER in ev}
        marker = next(iter(markers), None)
        unfolded = re.sub(rb"\r?\n[ \t]", b"", data)
        if marker is not None and (not SHA256.fullmatch(marker) or len(markers) != 1 or
                len(re.findall(rb"^X-SUSTECH-ASSIGNMENT-ID(?=[:;])", unfolded, re.I | re.M)) != 1):
            raise ValueError
        old = None
        # Keep the identity of meetings and recurrence sets in the inventory so
        # that matching managed paths, UIDs and markers still block the write.
        unsupported_fields = {"ATTENDEE", "ORGANIZER", "RRULE", "EXRULE", "RDATE", "EXDATE", "RECURRENCE-ID", "DURATION"}
        unsupported = any(unsupported_fields.intersection(ev) or value(ev, "STATUS").upper() == "CANCELLED"
                          or ev.get("DTSTART", ("", ""))[0].upper() in ('DTSTART;VALUE=DATE', 'DTSTART;VALUE="DATE"')
                          for ev in components)
        if not unsupported:
            ev, = components
            start = timestamp(ev, "DTSTART", timezone.utc)
            end = timestamp(ev, "DTEND", timezone.utc)
            if not start or not value(ev, "SUMMARY") or ("DTEND" in ev and end is None):
                raise ValueError
            source_at = timestamp(ev, "X-SUSTECH-SOURCE-AT", timezone.utc)
            if "X-SUSTECH-SOURCE-AT" in ev and (source_at is None or
                    len(re.findall(rb"^X-SUSTECH-SOURCE-AT(?=[:;])", unfolded, re.I | re.M)) != 1):
                raise ValueError
            title = unescape(value(ev, "SUMMARY"))
            is_probe = (unquote(resource) == PROBE_RESOURCE and marker is None and source_at is None
                        and title == PROBE_SUMMARY and unescape(value(ev, "DESCRIPTION")) == PROBE_DESCRIPTION)
            if not is_probe:
                old = replace(item, title=title, starts_at=start,
                              ends_at=None if item.ends_at is None and end == start else end,
                              location=unescape(value(ev, "LOCATION")) or None, source_at=source_at)
        return QQAppointment(old, resource, hashlib.sha256(uid.encode("utf-8")).hexdigest(), marker, tag, data)

    def _read(self, item):
        old = self.read_appointment(item)
        return (old.current, old.etag, old.body) if old else (None, None, None)

    def create_appointment(self, item: Candidate, marker: str) -> QQAppointment:
        if self.existing_only or item.kind != "assignment" or not item.key.startswith("bb:"):
            raise CalendarError("Calendar creation is not allowed for this assignment")
        if marker != item.calendar_key_hash() or not SHA256.fullmatch(marker):
            raise CalendarError("Calendar creation requires a verified assignment marker")
        resource, uid = identity_from_hash(marker)
        status, _, _ = self.request("PUT", resource, {"If-None-Match": "*"}, serialize(item, uid, marker=marker))
        if status in (401, 403, 405, 415):
            raise CreationRejected(f"QQ explicitly rejected the calendar create request HTTP {status}")
        if status not in (200, 201, 204):
            raise CalendarError(f"QQ calendar create outcome needs confirmation HTTP {status}")
        saved = self.read_appointment(item)
        if (not saved or (saved.current.title, saved.current.starts_at, saved.current.ends_at, saved.current.location)
                != (item.title, item.starts_at, item.ends_at, item.location)
                or saved.current.source_at not in (None, item.source_at)
                or saved.marker not in (None, marker)):
            raise CalendarError("QQ did not confirm the creation")
        return saved

    def update_appointment(self, decision: Decision, expected: QQAppointment) -> QQAppointment:
        item = decision.item
        if expected.current.key != item.key:
            raise CalendarError("QQ appointment identity could not be verified")
        current = self.read_appointment(item, expected.resource)
        if not current or (current.qq_uid_hash, current.marker) != (expected.qq_uid_hash, expected.marker):
            raise CalendarError("QQ appointment identity changed during sync")
        return self._update_existing(decision, current, durable_revision=True)

    def apply(self, decision):
        item = decision.item
        if decision.action == "create" and self.existing_only:
            raise CalendarError("Existing Blackboard events only; creation refused")
        if (decision.action == "create" and item.kind == "assignment" and
                (not item.source_at or item.blackboard_assignment_title is not None)):
            return super().apply(decision)
        if decision.action not in ("update", "advance"):
            raise CalendarError("QQ only writes verified Blackboard assignments")
        self._update_existing(decision, self.read_appointment(item))

    def _update_existing(self, decision: Decision, appointment: QQAppointment | None, *,
                         durable_revision=False) -> QQAppointment:
        item = decision.item
        if (not appointment or decision.action not in ("update", "advance")
                or self.plan_deadline(appointment.current, item) != decision):
            raise CalendarError("QQ deadline changed during sync; no write")
        if appointment.marker not in (None, item.calendar_key_hash()):
            raise CalendarError("QQ appointment identity could not be verified")
        old, tag = appointment.current, appointment.etag
        tag = _strong_etag(tag)
        if tag is None:
            raise CalendarError("QQ did not provide a safe version tag; no write")
        updated = patch_appointment(appointment.body, item, change_start=item.starts_at != old.starts_at,
                                    change_title=item.title != old.title, change_version=item.source_at != old.source_at)
        status, _, _ = self.request("PUT", appointment.resource, {"If-Match": tag}, updated)
        if status not in (200, 204):
            raise CalendarError(f"QQ update HTTP {status}")
        after = self.read_appointment(item, appointment.resource)
        if (not after or (after.current.title, after.current.starts_at, after.current.ends_at, after.current.location)
                != (item.title, item.starts_at, item.ends_at, item.location)
                or (after.current.source_at != item.source_at
                    and not (durable_revision and after.current.source_at is None))):
            raise CalendarError("QQ did not confirm the update")
        if after.qq_uid_hash != appointment.qq_uid_hash or after.marker not in (None, appointment.marker):
            raise CalendarError("QQ did not keep the same event")
        return after


def qq_sink(url, username, secret, *, deadline_day=None, move_deadlines=True, existing_only=False):
    from discover_qq import safe_url
    clean = safe_url(url)
    if not re.fullmatch(r"https://dav[.]qq[.]com/calendar/[A-Za-z0-9_-]+/?", clean):
        raise CalendarError("A dedicated QQ calendar URL is required")
    return QQCalendarSink(transport(clean,username,secret),clean,deadline_day=deadline_day,
                          move_deadlines=move_deadlines, existing_only=existing_only)
