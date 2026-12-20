from dataclasses import dataclass
from datetime import datetime
from .model import Candidate

@dataclass(frozen=True)
class Decision:
    action: str
    item: Candidate
    previous_start: datetime | None = None
    previous_title: str | None = None

def plan_change(existing: Candidate | None, new: Candidate) -> Decision:
    if existing is None:
        return Decision("create",new)
    if existing.key != new.key:
        return Decision("review",new)
    if existing.source_at and new.source_at and new.source_at < existing.source_at:
        return Decision("skip",new)
    if (existing.title,existing.starts_at,existing.ends_at,existing.location) == (new.title,new.starts_at,new.ends_at,new.location):
        # Keep the latest matching notice as the replay watermark, without changing the event.
        return Decision("advance" if existing.source_at and new.source_at and new.source_at > existing.source_at else "skip",new)
    newer = bool(new.source_at and existing.source_at and new.source_at > existing.source_at)
    return Decision("update" if newer and new.explicit_revision else "review",new)

def apply_change(decision: Decision, sink) -> str:
    if decision.action in ("create","update","advance"):
        sink.apply(decision)
    return decision.action
