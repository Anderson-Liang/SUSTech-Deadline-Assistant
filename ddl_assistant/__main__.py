import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from .blackboard_course_map import LOCAL_MAP, load_course_map
from .calendar_sink import BEIJING, CalendarError, qq_sink
from .config import load_semester
from .pipeline import run_pipeline
from .sources.blackboard import fetch_feed, parse_assignment_batch, parse_assignments
from .sources.mail import MailResult, extract_exams, read_recent

ROOT = Path(__file__).resolve().parents[1]

def read_limited(path):
    with path.open("rb") as f:
        return f.read(2_000_001)

def combine_mail(items, semester, cutoff=None):
    combined = MailResult()
    for raw in items:
        result = extract_exams(raw,semester)
        combined.candidates.extend(c for c in result.candidates if cutoff is None or c.starts_at >= cutoff)
        combined.review.extend(result.review)
        combined.ignored += result.ignored
    return combined


def blackboard_items(raw, semester, map_path, today):
    try:
        course_map = load_course_map(map_path or ROOT / LOCAL_MAP, semester)
    except (OSError, ValueError, RecursionError):
        print("Could not use Blackboard course map. Continuing with the ICS feed.", file=sys.stderr)
        course_map = {}
    batch = parse_assignment_batch(raw, semester, include_unlabeled=True, require_gradable_id=True,
                                   course_map=course_map)
    if today is not None:
        upcoming = []
        for item in batch.candidates:
            if item.starts_at.astimezone(BEIJING).date() >= today:
                upcoming.append(item)
            elif item.source_at:
                batch.observed_deadlines[item.key] = (item.source_at, item.starts_at)
        batch.candidates = upcoming
    return batch

def preview_blackboard(args):
    try:
        semester = load_semester(args.config or ROOT/"config/semester.local.toml")
        if args.blackboard_file:
            raw = read_limited(args.blackboard_file)
        else:
            url = os.getenv("BLACKBOARD_ICS_URL")
            if not url:
                url = (ROOT/".env.blackboard").read_text(encoding="utf-8-sig").strip()
                if url.startswith("webcal://"):
                    url = "https://" + url[9:]
                if urlsplit(url).hostname != "bb.sustech.edu.cn":
                    raise ValueError("Unexpected local subscription host")
            raw = fetch_feed(url)
        today = datetime.now(BEIJING).date()
        batch = blackboard_items(raw, semester, args.blackboard_course_map, today)
        items = sorted(batch.candidates, key=lambda x: (x.starts_at, x.title))
        pending = 0
        for item in items:
            local = item.starts_at.astimezone(semester.tz).strftime("%Y-%m-%d %H:%M")
            title = " ".join(item.title.split())
            if not item.course_code:
                pending += 1
                title = "[\u5f85\u6838\u5bf9\u79d1\u76ee] " + title
            print(f"{local} | {title}")
        print(f"Preview: {len(items) - pending} with course; {pending} pending course; "
              f"{len(batch.review)} for review; no calendar write.")
        return 0
    except Exception as error:
        print(f"Blackboard preview failed ({type(error).__name__}); no calendar write.", file=sys.stderr)
        return 1


def main(argv=None):
    p = argparse.ArgumentParser(description="Preview or sync configured academic deadlines.")
    p.add_argument("--config",type=Path)
    p.add_argument("--demo",action="store_true")
    p.add_argument("--preview-blackboard", action="store_true", help="List upcoming Blackboard assignments without writing")
    p.add_argument("--blackboard-file",type=Path,help="An exported, locally stored calendar")
    p.add_argument("--blackboard-course-map", type=Path, help="Optional verified Blackboard course mapping")
    p.add_argument("--eml",type=Path,action="append",default=[],help="An explicitly selected local email")
    p.add_argument("--apply",action="store_true")
    p.add_argument("--sync-blackboard-reschedules", action="store_true",
                   help="Compare current and future Blackboard deadlines against QQ")
    p.add_argument("--check-calendar",action="store_true",help="Read QQ for a realistic dry run")
    p.add_argument("--existing-blackboard-only", action="store_true",
                   help="Process Blackboard only and refuse to create missing QQ events")
    state_options = p.add_mutually_exclusive_group()
    state_options.add_argument("--blackboard-sync-state", type=Path,
                               help="Local file for persistent Blackboard creation confirmations")
    state_options.add_argument("--github-blackboard-sync-state", action="store_true",
                               help="Use the repository's Blackboard sync state branch")
    p.add_argument("--initialize-blackboard-sync-state", action="store_true",
                   help="Record existing verified QQ events in an empty sync state without writing QQ")
    args = p.parse_args(argv)
    state_configured = bool(args.blackboard_sync_state or args.github_blackboard_sync_state)
    if args.initialize_blackboard_sync_state and args.apply:
        p.error("--initialize-blackboard-sync-state cannot be combined with --apply")
    if args.initialize_blackboard_sync_state and not state_configured:
        p.error("--initialize-blackboard-sync-state requires a Blackboard sync state store")
    if state_configured and not (args.check_calendar or args.apply):
        p.error("Blackboard sync state requires --check-calendar or --apply")
    if args.existing_blackboard_only and not args.check_calendar:
        p.error("--existing-blackboard-only requires --check-calendar")
    if args.existing_blackboard_only and args.eml:
        p.error("--existing-blackboard-only cannot be combined with --eml")
    if args.preview_blackboard:
        if args.apply or args.demo or args.eml or args.check_calendar:
            p.error("Blackboard preview is read-only and cannot be combined with demo or mail")
        return preview_blackboard(args)
    if args.sync_blackboard_reschedules and (args.demo or not args.check_calendar):
        p.error("reschedule comparison requires a real calendar check")
    if args.demo and args.apply:
        p.error("demo cannot write")
    if args.demo and args.check_calendar:
        p.error("demo cannot access a real calendar")
    if not args.demo and not args.config:
        p.error("--config is required")
    try:
        config = load_semester(ROOT/"config/semester.example.toml" if args.demo else args.config)
    except (OSError,ValueError):
        print("Could not load semester configuration.",file=sys.stderr)
        return 2
    deadline_day = datetime.now(BEIJING).date()
    sources = {}
    if args.demo:
        sources["blackboard"] = lambda: parse_assignments(read_limited(ROOT/"examples/blackboard.ics"),config)
        sources["mail"] = lambda: combine_mail([read_limited(ROOT/"examples/exam.eml")],config)
    else:
        now = datetime.now(timezone.utc)
        bb_url = os.getenv("BLACKBOARD_ICS_URL")
        if args.blackboard_file or bb_url:
            def bb():
                if args.apply and os.getenv("DDL_BLACKBOARD_VERIFIED") != "1":
                    raise ValueError("Validate Blackboard deadline mapping before write")
                raw = read_limited(args.blackboard_file) if args.blackboard_file else fetch_feed(bb_url)
                cutoff = None if args.initialize_blackboard_sync_state else deadline_day
                return blackboard_items(raw, config, args.blackboard_course_map, cutoff)
            sources["blackboard"] = bb
        imap = [os.getenv(k) for k in ("DDL_IMAP_HOST","DDL_IMAP_USERNAME","DDL_IMAP_SECRET","DDL_IMAP_FOLDER")]
        if not args.existing_blackboard_only and (args.eml or any(imap)):
            def mail():
                incoming = [read_limited(f) for f in args.eml]
                if any(imap):
                    if not all(imap):
                        raise ValueError("Incomplete IMAP configuration")
                    incoming.extend(read_recent(*imap,now.astimezone(config.tz)-timedelta(days=21)))
                return combine_mail(incoming,config,now)
            sources["mail"] = mail
    if args.initialize_blackboard_sync_state and "blackboard" not in sources:
        print("A Blackboard source is required to initialize sync state.", file=sys.stderr)
        return 2
    blackboard_expected = (args.sync_blackboard_reschedules or args.existing_blackboard_only
                           or os.getenv("DDL_BLACKBOARD_VERIFIED") == "1" or (state_configured and not sources))
    if not sources and not state_configured and not blackboard_expected:
        print("No sources configured.",file=sys.stderr)
        return 2
    if args.apply and "blackboard" in sources and not state_configured:
        print("Configure Blackboard sync state before writing to QQ, including existing appointments.", file=sys.stderr)
        return 2
    sink = None
    if (args.apply or args.check_calendar) and (sources or state_configured):
        cred = [os.getenv(k) for k in ("CALDAV_COLLECTION_URL","CALDAV_USERNAME","CALDAV_APP_PASSWORD")]
        if not all(cred) or os.getenv("DDL_DEDICATED_CALENDAR_CONFIRMED")!="1":
            print("Confirm a dedicated calendar and configure its credentials securely.",file=sys.stderr)
            return 2
        try:
            sink = qq_sink(*cred, deadline_day=deadline_day,
                           move_deadlines=args.sync_blackboard_reschedules,
                           existing_only=args.existing_blackboard_only)
        except Exception:
            print("Invalid QQ calendar configuration.",file=sys.stderr)
            return 2
    if state_configured:
        from .blackboard_handshake import HandshakeCalendar
        from .blackboard_sync_state import FileSyncState, GitHubSyncState, StateError

        principal = cred[1].strip().casefold()
        scope = sha256(f"https://dav.qq.com{sink.path}\n{principal}".encode("utf-8")).hexdigest()
        try:
            if args.github_blackboard_sync_state:
                store = GitHubSyncState(os.getenv("GITHUB_REPOSITORY", ""),
                                        os.getenv("DDL_SYNC_STATE_TOKEN", ""), scope)
            else:
                store = FileSyncState(args.blackboard_sync_state, scope)
            sink = HandshakeCalendar(sink, store, apply=args.apply, legacy_semester_ids=config.legacy_semester_ids)
        except (StateError, OSError, ValueError):
            print("Could not open the Blackboard sync state.", file=sys.stderr)
            return 2
        if args.initialize_blackboard_sync_state:
            try:
                confirmed = sink.bootstrap(sources["blackboard"]())
            except (CalendarError, StateError, OSError, ValueError):
                print("Could not initialize Blackboard sync state from QQ.", file=sys.stderr)
                return 1
            print(json.dumps({"mode": "initialize-blackboard-sync-state", "creation_confirmed": confirmed},
                             sort_keys=True))
            return 0
        if args.apply and not sink.initialized:
            print("Initialize Blackboard sync state from the existing QQ calendar before applying.",
                  file=sys.stderr)
            return 2
    summary = run_pipeline(sources,sink=sink,apply=args.apply and bool(sources))
    if blackboard_expected and "blackboard" not in sources:
        summary["blackboard_source_missing"] = 1
        summary["errors"] += 1
    if state_configured:
        try:
            confirmations = sink.finish()
            summary.update(confirmations)
            summary["errors"] += confirmations.get("confirmation_errors", 0)
        except (CalendarError, StateError, OSError, ValueError):
            summary["errors"] += 1
            summary["blackboard_sync_state_failed"] = 1
    print(json.dumps({"mode":"apply" if args.apply else "dry-run",**summary},sort_keys=True))
    return 1 if summary["errors"] else 0

if __name__ == "__main__":
    sys.exit(main())
