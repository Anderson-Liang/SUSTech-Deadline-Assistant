import re
import tomllib
import unicodedata
from datetime import date, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .model import Course, Semester

def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()

def course_matches(text: str, semester: Semester) -> list[Course]:
    text = normalize(text)
    matches = []
    for c in semester.courses:
        for name in (c.code, c.name, *c.aliases):
            name = normalize(name)
            pattern = r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])" if name.isascii() else re.escape(name)
            if re.search(pattern, text):
                matches.append(c)
                break
    return matches

def load_semester(path: Path) -> Semester:
    def string(value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError
        return value.strip()
    def strings(values):
        if not isinstance(values, list):
            raise ValueError
        return tuple(string(v) for v in values)
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
        cfg = raw["semester"]
        name = string(cfg["id"])
        start, end = cfg["starts_on"], cfg["ends_on"]
        if type(start) is not date or type(end) is not date or start > end or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise ValueError
        legacy_terms = strings(cfg.get("legacy_semester_ids", []))
        if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", term) for term in legacy_terms):
            raise ValueError
        tzname = string(cfg["timezone"])
        tz = timezone(timedelta(hours=8), "Asia/Shanghai") if tzname == "Asia/Shanghai" else ZoneInfo(tzname)
        courses = tuple(Course(string(c["code"]).upper(), string(c["name"]), strings(c.get("aliases", [])),
                               tuple(s.lower() for s in strings(c.get("allowed_sender_addresses", []))))
                        for c in raw["courses"])
        if not courses or len({c.code for c in courses}) != len(courses) or any(not re.fullmatch(r"[A-Z0-9_-]+",c.code) for c in courses):
            raise ValueError
        overrides = raw.get("blackboard_course_overrides", {})
        codes = {c.code for c in courses}
        if not isinstance(overrides, dict) or any(
                not re.fullmatch(r"[a-f0-9]{64}", k) or not isinstance(v, str) or v not in codes
                for k, v in overrides.items()):
            raise ValueError
        return Semester(name, start, end, tz, courses, tuple(overrides.items()), legacy_terms)
    except (KeyError, TypeError, ValueError, AttributeError, ZoneInfoNotFoundError):
        raise ValueError("Invalid semester configuration") from None
