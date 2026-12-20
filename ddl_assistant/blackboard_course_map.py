"""Validate browser course evidence against the official Blackboard feed."""
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from .config import course_matches
from .model import Semester
from .sources.blackboard import gradebook_node_aliases, parse_assignments, stable_event_id

MAP_FILENAME = "blackboard-course-map.json"
LOCAL_MAP = Path("config/blackboard-course-map.local.json")
MAX_MAP_BYTES = 1_048_576
MAX_ROWS = 2_000
GRADEBOOK_ID = re.compile(r"_[0-9]{1,20}_[0-9]{1,20}")
SEMESTER_ID = re.compile(r"[A-Za-z0-9_-]{1,120}")
HASH = re.compile(r"[a-f0-9]{64}")


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return data


def _label(text):
    return (isinstance(text, str) and 0 < len(text) <= 200
            and text == text.strip() and text.isprintable())


def parse_message(payload):
    if (not isinstance(payload, dict) or set(payload) != {"version", "rows"}
            or type(payload["version"]) is not int or payload["version"] != 1
            or not isinstance(payload["rows"], list) or len(payload["rows"]) > MAX_ROWS):
        raise ValueError("Invalid Blackboard capture")
    rows = []
    for row in payload["rows"]:
        if (not isinstance(row, dict) or set(row) != {"id", "course"}
                or not _label(row["id"]) or not _label(row["course"])):
            raise ValueError("Invalid Blackboard capture row")
        rows.append((row["id"], row["course"]))
    return rows


def decode_message(data: bytes):
    payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    parse_message(payload)
    return payload


def unique_course_names(semester: Semester) -> set[str]:
    counts = Counter(course.name for course in semester.courses)
    return {name for name, count in counts.items() if count == 1}


@dataclass(frozen=True)
class Capture:
    courses: dict[str, str]
    unmatched: int
    conflicting: set[str]
    upcoming: set[str]

    @property
    def conflicts(self):
        return len(self.conflicting)


def capture_courses(payload, raw: bytes, semester: Semester, *, now=None) -> Capture:
    rows = parse_message(payload)
    now = now or datetime.now(timezone.utc)
    by_uid = {}
    by_gradebook_id = defaultdict(list)
    alias_ids = {}
    upcoming = set()
    for assignment in parse_assignments(raw, semester, include_unlabeled=True, require_gradable_id=True):
        uid = stable_event_id(assignment.source_id)
        alias_ids[uid] = gradebook_node_aliases(assignment.source_id)
        gradebook_id = uid.partition("GradableItem-")[2].partition("@")[0]
        digest = sha256(uid.encode("utf-8")).hexdigest()
        by_uid[uid] = digest
        by_gradebook_id[gradebook_id].append(uid)
        if assignment.starts_at >= now:
            upcoming.add(digest)

    observed = defaultdict(set)
    unmatched = 0
    for id_, label in rows:
        if GRADEBOOK_ID.fullmatch(id_):
            matches = by_gradebook_id.get(id_, ())
            id_ = matches[0] if len(matches) == 1 else ""
        else:
            browser_id = id_
            id_ = stable_event_id(browser_id)
            if id_ in alias_ids:
                alias_ids[id_].update(gradebook_node_aliases(browser_id))
        if id_ not in by_uid:
            unmatched += 1
            continue
        courses = course_matches(label, semester)
        if not courses:
            unmatched += 1
            continue
        observed[id_].update(courses)

    verified = {}
    conflicts = set()
    overrides = dict(semester.blackboard_course_overrides)
    names = unique_course_names(semester)
    for uid, courses in observed.items():
        digest = by_uid[uid]
        if len(courses) != 1:
            conflicts.add(digest)
            continue
        course, = courses
        hashes = {sha256(alias.encode("utf-8")).hexdigest() for alias in alias_ids[uid]}
        if course.name not in names or any(overrides[h] != course.code for h in hashes if h in overrides):
            conflicts.add(digest)
            continue
        if not _label(course.name):
            raise ValueError("Invalid configured course name")
        verified[digest] = course.name
    return Capture(verified, unmatched, conflicts, upcoming)


def decode_course_map(data: bytes):
    if len(data) > MAX_MAP_BYTES:
        raise ValueError("Blackboard course map is too large")
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except RecursionError:
        raise ValueError("Invalid Blackboard course map") from None
    if (not isinstance(obj, dict) or set(obj) != {"version", "semester_id", "courses"}
            or type(obj["version"]) is not int or obj["version"] != 1
            or not isinstance(obj["semester_id"], str) or not SEMESTER_ID.fullmatch(obj["semester_id"])
            or not isinstance(obj["courses"], dict)
            or any(not HASH.fullmatch(key) or not _label(label) for key, label in obj["courses"].items())):
        raise ValueError("Invalid Blackboard course map")
    return obj["semester_id"], obj["courses"]


def encode_course_map(semester: Semester, courses: dict[str, str]) -> bytes:
    data = (json.dumps({"version": 1, "semester_id": semester.semester_id, "courses": courses},
                       sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    decode_course_map(data)
    return data


def read_course_map(source: BinaryIO, semester: Semester) -> dict[str, str]:
    term, courses = decode_course_map(source.read(MAX_MAP_BYTES + 1))
    return courses if term == semester.semester_id else {}


def load_course_map(path: Path, semester: Semester) -> dict[str, str]:
    try:
        with path.open("rb") as source:
            return read_course_map(source, semester)
    except FileNotFoundError:
        return {}
