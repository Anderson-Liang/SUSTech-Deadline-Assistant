from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timezone

from .reconcile import apply_change, plan_change


def _record_blackboard_versions(observations, record, reviewed, totals):
    if record is None:
        return
    for key, *version in observations:
        try:
            if record(key, *version) == "review" and key not in reviewed:
                totals["review"] += 1
                reviewed.add(key)
        except Exception:
            totals["errors"] += 1
            totals["blackboard_sync_state_failed"] += 1


def _complete_decision(decision, sink, apply, totals):
    if apply:
        apply_change(decision, sink)
        if decision.action in ("create", "update") and decision.item.key.startswith("bb:"):
            totals["blackboard_qq_writes"] += 1
    totals[decision.action] += 1


def run_pipeline(sources, sink=None, apply=False):
    if apply and sink is None:
        raise ValueError("A verified calendar is required for --apply")
    totals = Counter({k:0 for k in ("create","update","advance","skip","review","ignored","errors","disabled")})
    totals.update(blackboard_source_read=0, blackboard_candidates=0, blackboard_qq_writes=0)
    found = defaultdict(list)
    for name in ("blackboard","mail"):
        source = sources.get(name)
        if source is None:
            totals["disabled"]+=1
            continue
        try:
            result = source()
            if hasattr(result,"candidates"):
                totals["review"]+=len(result.review)
                totals["ignored"]+=result.ignored
                if name == "blackboard" and sink is not None:
                    reviewed = set(result.review)
                    _record_blackboard_versions(result.withdrawn.items(), getattr(sink, "record_withdrawal", None),
                                               reviewed, totals)
                    observed = ((key, version, due) for key, (version, due) in result.observed_deadlines.items())
                    _record_blackboard_versions(observed, getattr(sink, "record_deadline_observation", None),
                                               reviewed, totals)
                result = result.candidates
            candidate_count = 0
            for candidate_count, item in enumerate(result, start=1):
                found[item.key].append(item)
            if name == "blackboard":
                totals["blackboard_source_read"] = 1
                totals["blackboard_candidates"] = candidate_count
        except Exception:
            # Exception strings may contain private URLs, sender names or other sensitive data.
            totals["errors"]+=1
            totals[name+"_failed"]+=1
    for group in found.values():
        group.sort(key=lambda item: item.source_at or datetime.min.replace(tzinfo=timezone.utc))
        try:
            baseline = sink.get(group[0]) if sink else None
            deadline_plan = getattr(sink, "plan_deadline", None)
            decision = deadline_plan(baseline, group[0]) if deadline_plan else None
            if decision is not None:
                if len(group) != 1:
                    totals["review"] += 1
                    continue
                _complete_decision(decision, sink, apply, totals)
                continue
            selected = baseline
            conflicting = 0
            for item in group:
                if selected and (item.source_at == selected.source_at and
                                 (item.starts_at,item.ends_at,item.location)!=(selected.starts_at,selected.ends_at,selected.location)):
                    conflicting += 1
                    continue
                d = plan_change(selected,item)
                if d.action in ("create","update","advance"):
                    selected = replace(item,explicit_revision=True) if d.action == "advance" and selected.explicit_revision else item
                elif d.action == "review":
                    conflicting += 1
                else:
                    totals["skip"]+=1
            totals["review"]+=conflicting
            if selected is None or (baseline is None and conflicting):
                continue
            decision = plan_change(baseline,selected)
            if decision.action=="skip" and selected is baseline:
                continue
            _complete_decision(decision, sink, apply, totals)
        except Exception:
            totals["errors"]+=1
            totals["calendar_failed"]+=1
            # A failed QQ lookup can occur before a write reserves its source revision.
            item = group[0]
            record = getattr(sink, "record_deadline_observation", None)
            if len(group) == 1 and item.kind == "assignment" and item.key.startswith("bb:") and item.source_at:
                _record_blackboard_versions([(item.key, item.source_at, item.starts_at)], record, set(), totals)
    return dict(totals)
