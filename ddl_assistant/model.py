from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from hashlib import sha256

@dataclass(frozen=True)
class Course:
    code: str
    name: str
    aliases: tuple[str, ...]
    allowed_sender_addresses: tuple[str, ...]

@dataclass(frozen=True)
class Semester:
    semester_id: str
    starts_on: date
    ends_on: date
    tz: tzinfo
    courses: tuple[Course, ...]
    blackboard_course_overrides: tuple[tuple[str, str], ...] = ()
    legacy_semester_ids: tuple[str, ...] = ()

    def includes(self, dt: datetime) -> bool:
        return self.starts_on <= dt.astimezone(self.tz).date() <= self.ends_on

@dataclass(frozen=True)
class Candidate:
    key: str
    kind: str
    course_code: str
    title: str
    starts_at: datetime
    ends_at: datetime | None = None
    location: str | None = None
    source_id: str | None = None
    source_at: datetime | None = None
    explicit_revision: bool = False
    blackboard_assignment_title: str | None = None
    # Set by the durable ledger when a Gradebook ID is linked to a QQ event.
    blackboard_key_hash: str | None = None

    def calendar_key_hash(self):
        return self.blackboard_key_hash or sha256(self.key.encode("utf-8")).hexdigest()
