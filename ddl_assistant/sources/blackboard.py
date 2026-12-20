import re
from dataclasses import dataclass, field
from hashlib import sha256
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from sync_demo import NoRedirect

from ..config import course_matches
from ..ical import events, timestamp, unescape, value
from ..model import Candidate, Semester

ASSIGNMENT_TITLE = re.compile(r"\u4f5c\u4e1a|\b(?:assignment|home[\s-]*work)(?![a-z])", re.I)


SUSTECH_ID = re.compile(
    r"(?:\d{8}T\d{6}Z-)?(_blackboard\.platform\.gradebook2\.GradableItem-_\d+_\d+@bbapps\d+)"
)


def stable_event_id(uid):
    match = SUSTECH_ID.fullmatch(uid)
    # The bbapps suffix identifies the exporting server. Keep the bbapps10
    # spelling used by the original deployment's QQ paths and course mappings.
    return match[1].partition("@")[0] + "@bbapps10" if match else uid


def gradebook_node_aliases(uid, *observed):
    match = SUSTECH_ID.fullmatch(uid)
    if not match:
        return {uid}
    item = match[1].partition("@")[0]
    # These three nodes appear in persisted maps from the original deployment.
    aliases = {item + suffix for suffix in ("@bbapps6", "@bbapps7", "@bbapps10")}
    aliases.add(match[1])
    for raw_uid in observed:
        other = SUSTECH_ID.fullmatch(raw_uid) if raw_uid else None
        if other and other[1].partition("@")[0] == item:
            aliases.add(other[1])
    return aliases


def strip_title_separator(title):
    return title.lstrip(" :\uff1a|\uff5c-")


def assignment_title(course, title):
    parts = sorted({course.name, course.code, *course.aliases}, key=len, reverse=True)
    prefix = r"^(?:" + "|".join(map(re.escape, parts)) + r")(?:\s+|\s*[:|\uff1a\uff5c\-]\s*)"
    shortened = strip_title_separator(re.sub(prefix, "", title, count=1, flags=re.I))
    return f"{course.name} \uff5c {shortened or title}"


@dataclass
class BlackboardBatch:
    candidates: list[Candidate] = field(default_factory=list)
    review: list[str] = field(default_factory=list)
    ignored: int = 0
    withdrawn: dict[str, datetime] = field(default_factory=dict)
    observed_deadlines: dict[str, tuple[datetime, datetime]] = field(default_factory=dict)


def _group_revisions(data, require_gradable_id):
    revisions = {}
    unknown_order = set()
    for ev in data:
        uid = value(ev, "UID")
        title = unescape(value(ev, "SUMMARY")).strip()
        if "UID" in ev.duplicates and len({stable_event_id(v) for _, v in ev.duplicates["UID"]}) > 1:
            for _, possible_uid in ev.duplicates["UID"]:
                if SUSTECH_ID.fullmatch(possible_uid) or (possible_uid and not require_gradable_id and ASSIGNMENT_TITLE.search(title)):
                    unknown_order.add(stable_event_id(possible_uid))
            continue
        gradable = SUSTECH_ID.fullmatch(uid)
        if not uid or "RECURRENCE-ID" in ev:
            continue
        if not gradable and (require_gradable_id or not ASSIGNMENT_TITLE.search(title)):
            continue
        stable = stable_event_id(uid)
        # SUSTech regenerates DTSTAMP alongside the UID prefix on each export.
        stamp_field = "LAST-MODIFIED" if gradable or "LAST-MODIFIED" in ev else "DTSTAMP"
        source_at = _read_timestamp(ev, stamp_field, timezone.utc)
        if stamp_field in ev.duplicates or (source_at is None and (stamp_field in ev or ev.duplicates)):
            # The broken row could supersede any dated copy of this assignment.
            unknown_order.add(stable)
            continue
        revisions.setdefault(stable, {}).setdefault(source_at, []).append(ev)
    for stable in unknown_order:
        revisions.pop(stable, None)
    return revisions, unknown_order


def _read_timestamp(ev, field, default_tz):
    try:
        return timestamp(ev, field, default_tz)
    except (ValueError, KeyError, OverflowError):
        return None


def _deadline_evidence(ev, semester):
    if any(k in ev for k in ("RRULE", "EXRULE", "RDATE", "EXDATE")):
        return "review", None
    if len({status.upper() for _, status in ev.duplicates.get("STATUS", ())}) > 1:
        return "review", None
    if value(ev, "STATUS").upper() == "CANCELLED":
        return "withdrawn", None
    field = "DUE" if "DUE" in ev else "DTSTART"
    if field in ev.duplicates:
        dates = {_read_timestamp({field: entry}, field, semester.tz) for entry in ev.duplicates[field]}
        if len(dates) > 1:
            return "review", None
    due = _read_timestamp(ev, field, semester.tz)
    if due is None:
        return "review", None
    if not semester.includes(due):
        return "outside", due
    return "active", due


def parse_assignment_batch(raw: bytes, semester: Semester, *, include_unlabeled=False,
                           require_gradable_id=False, course_map=None) -> BlackboardBatch:
    data = events(raw, collect_duplicates=True)
    if not data:
        raise ValueError("Empty Blackboard feed; no change")
    batch = BlackboardBatch()
    overrides = dict(semester.blackboard_course_overrides)
    courses = {c.code: c for c in semester.courses}
    course_map = course_map or {}
    revisions, unknown_order = _group_revisions(data, require_gradable_id)
    batch.review.extend(f"bb:{semester.semester_id}:{stable}" for stable in sorted(unknown_order))
    for stable, versions in revisions.items():
        source_at = max((stamp for stamp in versions if stamp is not None), default=None)
        rows = versions[source_at]
        undated = versions.get(None, ()) if source_at is not None else ()
        gradable = SUSTECH_ID.fullmatch(stable)
        key = f"bb:{semester.semester_id}:{stable}"
        evidence = {_deadline_evidence(ev, semester) for ev in rows}
        # An undated row can agree with a dated notice but cannot establish
        # when a cancellation or a different deadline took effect.
        undated_disagrees = any(_deadline_evidence(ev, semester) not in evidence for ev in undated)
        duplicate_fields = any(ev.duplicates for ev in (*rows, *undated))
        if undated_disagrees or len(evidence) > 1 or ("withdrawn", None) in evidence or ("review", None) in evidence:
            if source_at:
                # This dated notice cannot be replayed until a newer revision resolves the conflict.
                batch.withdrawn[key] = source_at
            clean_cancellation = evidence == {("withdrawn", None)} and not duplicate_fields and not undated_disagrees
            if not (source_at and clean_cancellation):
                batch.review.append(key)
            continue
        (status, due), = evidence
        titles = {unescape(value(ev, "SUMMARY")).strip() for ev in (*rows, *undated)}
        review = duplicate_fields or (status == "active" and (len(titles) != 1 or "" in titles))
        if status == "outside" or review:
            if source_at:
                batch.observed_deadlines[key] = (source_at, due)
            if review or not source_at:
                batch.review.append(key)
            continue
        title, = titles
        raw_id = min(SUSTECH_ID.fullmatch(value(ev, "UID"))[1] for ev in rows) if gradable else stable
        aliases = gradebook_node_aliases(stable, *(value(ev, "UID") for group in versions.values() for ev in group))
        hashes = {sha256(alias.encode("utf-8")).hexdigest() for alias in aliases}
        matching_codes = {overrides[digest] for digest in hashes if digest in overrides}
        if gradable:
            mapped_names = {course_map[digest] for digest in hashes if digest in course_map}
            matching_codes.update(c.code for c in semester.courses if c.name in mapped_names)
        title_codes = {c.code for c in course_matches(title, semester)}
        if not matching_codes or not gradable:
            matching_codes.update(title_codes)
        course_code = next(iter(matching_codes)) if len(matching_codes) == 1 else ""
        if not course_code and not include_unlabeled:
            continue
        titled = assignment_title(courses[course_code], title) if course_code else title
        item = Candidate(key,"assignment",course_code,titled,due,source_id=raw_id,
                         source_at=source_at,explicit_revision=source_at is not None,
                         blackboard_assignment_title=title if gradable else None)
        batch.candidates.append(item)
    return batch


def parse_assignments(raw: bytes, semester: Semester, *, include_unlabeled=False,
                      require_gradable_id=False, course_map=None) -> list[Candidate]:
    return parse_assignment_batch(raw, semester, include_unlabeled=include_unlabeled,
                                  require_gradable_id=require_gradable_id, course_map=course_map).candidates

def fetch_feed(url: str, client=None) -> bytes:
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.fragment:
        raise ValueError("Use a private HTTPS subscription URL")
    opener = client or build_opener(NoRedirect())
    with opener.open(Request(url,headers={"Accept":"text/calendar"}),timeout=25) as response:
        return response.read(2_000_001)
