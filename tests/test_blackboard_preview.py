import json
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from ddl_assistant.__main__ import blackboard_items, main
from ddl_assistant.blackboard_handshake import HandshakeCalendar
from ddl_assistant.blackboard_sync_state import FileSyncState
from ddl_assistant.ical import events
from ddl_assistant.model import Candidate, Course, Semester
from ddl_assistant.pipeline import run_pipeline
from ddl_assistant.sources.blackboard import BlackboardBatch, parse_assignment_batch, parse_assignments
from tests.test_blackboard_handshake import CalendarFixture


class BlackboardRevisionEvidenceTest(unittest.TestCase):
    semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, ())
    uid = "_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10"
    key = "bb:term:" + uid
    version = datetime(2027, 1, 7, 10, tzinfo=timezone.utc)

    def row(self, detail, *, version="20270107T100000Z", title="Lab", uid=None):
        stamp = f"LAST-MODIFIED:{version}\n" if version is not None else ""
        return f"BEGIN:VEVENT\nUID:{uid or self.uid}\n{stamp}SUMMARY:{title}\n{detail}\nEND:VEVENT\n"

    def feed(self, rows, today=None):
        raw = ("BEGIN:VCALENDAR\n" + "".join(rows) + "END:VCALENDAR").encode()
        with TemporaryDirectory() as root:
            return blackboard_items(raw, self.semester, Path(root) / "missing.json", today)

    def test_export_node_changes_keep_one_key_and_the_latest_raw_source(self):
        old = self.row("DTSTART:20270110T080000Z", version="20270101T100000Z")
        raw_uid = self.uid.replace("bbapps10", "bbapps7")
        latest = self.row("DTSTART:20270120T080000Z", uid="20270107T100000Z-" + raw_uid)
        for rows in ((old, latest), (latest, old)):
            result = self.feed(rows)
            self.assertEqual([(c.key, c.source_id, c.starts_at.day) for c in result.candidates],
                             [(self.key, raw_uid, 20)])
        cancelled = self.row("STATUS:CANCELLED", uid=raw_uid)
        result = self.feed((old, cancelled))
        self.assertEqual((result.candidates, result.withdrawn), ([], {self.key: self.version}))

    def test_unreadable_version_cannot_rank_behind_an_older_active_notice(self):
        active = self.row("DTSTART:20270120T080000Z")
        for invalid in ("bad", "", "20270132T120000Z"):
            canceled = self.row("STATUS:CANCELLED", version=invalid)
            for rows in ((active, canceled), (canceled, active)):
                with self.subTest(version=invalid, rows=rows):
                    result = self.feed(rows)
                    self.assertEqual(result.review, [self.key])
                    self.assertEqual(result.candidates, [])
                    self.assertEqual(result.withdrawn, {})

    def test_undated_rows_must_agree_with_the_latest_dated_notice(self):
        active = self.row("DTSTART:20270120T080000Z")
        for fields in ("STATUS:CANCELLED", "DTSTART:20270119T080000Z"):
            undated = self.row(fields, version=None)
            for order in ((active, undated), (undated, active)):
                with self.subTest(fields=fields, order=order):
                    result = self.feed(order)
                    self.assertEqual((result.review, result.candidates), ([self.key], []))
                    self.assertEqual(result.withdrawn, {self.key: self.version})
        agreeing = self.feed((active, self.row("DTSTART:20270120T080000Z", version=None)))
        self.assertEqual([item.source_at for item in agreeing.candidates], [self.version])

    def test_replaying_dated_row_alone_after_undated_cancellation_does_not_create(self):
        with TemporaryDirectory() as directory:
            store = FileSyncState(Path(directory) / "state.json", "a" * 64)
            store.initialize({})
            calendar = CalendarFixture(store)
            due = "DTSTART:20270120T080000Z"
            active = self.row(due)
            cancelled = self.row("STATUS:CANCELLED", version=None)
            for rows, expected in (((active, cancelled), "review"), ((active,), "review"),
                                   ((self.row(due, version="20270108T100000Z"),), "create")):
                sink = HandshakeCalendar(calendar, store, apply=True)
                result = run_pipeline({"blackboard": lambda: self.feed(rows)}, sink, apply=True)
                self.assertEqual(result[expected], 1, result)
            self.assertEqual(calendar.created, 1)

    def test_a_newer_clean_row_supersedes_an_identically_repeated_old_uid(self):
        older = self.row(f"DTSTART:20270112T080000Z\nUID:{self.uid}", version="20270101T100000Z")
        newer = self.row("DTSTART:20270120T080000Z")
        for rows in ((older, newer), (newer, older)):
            result = self.feed(rows)
            self.assertEqual(result.review, [])
            self.assertEqual([item.starts_at.day for item in result.candidates], [20])

    def test_known_revision_without_a_usable_date_survives_a_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = FileSyncState(path, "a" * 64)
            store.initialize({})
            calendar = CalendarFixture(store)

            def sync(fields, version):
                sink = HandshakeCalendar(calendar, FileSyncState(path, "a" * 64), apply=True)
                batch = self.feed((self.row(fields, version=version),))
                return run_pipeline({"blackboard": lambda: batch}, sink, apply=True)

            due = "DTSTART:20270120T080000Z"
            self.assertEqual(sync("DTSTART:bad", "20270107T100000Z")["review"], 1)
            self.assertEqual(sync(due, "20270106T100000Z")["skip"], 1)
            self.assertEqual(sync(due, "20270107T100000Z")["review"], 1)
            self.assertEqual(calendar.created, 0)
            self.assertEqual(sync(due, "20270108T100000Z")["create"], 1)

    def test_calendar_unfolds_utf8_bytes_and_reads_delimiters_outside_parameters(self):
        title = "A" * 66 + "测验"
        original = ("SUMMARY:" + title).encode("utf-8")
        folded = original[:75] + b"\r\n " + original[75:]
        quoted = b'SUMMARY;ALTREP="https://example.invalid/a;b":Lab: part 1'
        for line, wanted in ((folded, title), (quoted, "Lab: part 1")):
            raw = ("BEGIN:VCALENDAR\n" + self.row("DTSTART:20270120T080000Z") + "END:VCALENDAR").encode()
            with self.subTest(line=line), TemporaryDirectory() as directory:
                batch = blackboard_items(raw.replace(b"SUMMARY:Lab", line), self.semester,
                                         Path(directory) / "missing-map", None)
                self.assertEqual([item.title for item in batch.candidates], [wanted])

    def test_quoted_parameter_text_cannot_supply_the_timezone(self):
        batch = self.feed([self.row('DTSTART;X-NOTE="a;TZID=No/Such":20270120T080000')])
        self.assertEqual([item.starts_at for item in batch.candidates],
                         [datetime(2027, 1, 20, 8, tzinfo=timezone.utc)])

    def test_independent_deadlines_prove_conflict_despite_missing_or_repeated_display_fields(self):
        first = self.row("DTSTART:20270117T080000Z")
        second_due = "DTSTART:20270118T080000Z"
        for second in (self.row(second_due, title=""),
                       self.row(second_due + "\nDESCRIPTION:one\nDESCRIPTION:two")):
            for rows in ((first, second), (second, first)):
                with self.subTest(rows=rows):
                    result = self.feed(rows)
                    self.assertEqual(result.withdrawn, {self.key: self.version})
                    self.assertEqual(result.review, [self.key])
                    self.assertEqual(result.candidates, [])

    def test_conflicting_titles_at_the_same_deadline_require_review_in_either_order(self):
        due = "DTSTART:20270117T080000Z"
        first, second = self.row(due, title="Lab A"), self.row(due, title="Lab B")
        for rows in ((first, second), (second, first)):
            with self.subTest(rows=rows):
                result = self.feed(rows)
                self.assertEqual(result.review, [self.key])
                self.assertEqual(result.candidates, [])
                self.assertEqual(result.withdrawn, {})
                self.assertEqual(result.observed_deadlines, {
                    self.key: (self.version, datetime(2027, 1, 17, 8, tzinfo=timezone.utc))
                })
        identical = self.feed((first, first))
        self.assertEqual([item.title for item in identical.candidates], ["Lab A"])

    def test_past_or_outside_term_deadline_reaches_only_the_state_observer(self):
        cutoff = date(2027, 1, 10)
        # 15:59 UTC is 23:59 Beijing. One minute later is eligible for QQ.
        for raw_due, expected in (("20270109T155900Z", datetime(2027, 1, 9, 15, 59, tzinfo=timezone.utc)),
                                  ("20270201T000000Z", datetime(2027, 2, 1, tzinfo=timezone.utc))):
            with self.subTest(due=raw_due):
                batch = self.feed([self.row("DTSTART:" + raw_due)], cutoff)
                observers = Mock(spec=["record_deadline_observation", "record_withdrawal", "get", "apply"])
                result = run_pipeline({"blackboard": lambda: batch}, observers, apply=True)
                self.assertEqual(result["errors"], 0)
                self.assertEqual(result["create"] + result["update"], 0)
                observers.record_deadline_observation.assert_called_once_with(self.key, self.version, expected)
                observers.record_withdrawal.assert_not_called()
                observers.get.assert_not_called()
                observers.apply.assert_not_called()
        midnight = self.feed([self.row("DTSTART:20270109T160000Z")], cutoff)
        self.assertEqual([item.key for item in midnight.candidates], [self.key])


class BlackboardPreviewTest(unittest.TestCase):
    def test_explicit_reschedule_without_source_fails_with_mail_and_no_state(self):
        root = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as directory:
            mail = Path(directory) / "benign.eml"
            mail.write_text("Subject: hello\n\nNo exam\n", encoding="utf-8")
            for options in ([], ["--apply"]):
                args = ["--config", str(root / "config/semester.example.toml"), "--eml", str(mail),
                        "--check-calendar", "--sync-blackboard-reschedules", *options]
                env = {"CALDAV_COLLECTION_URL": "https://dav.qq.com/fake/", "CALDAV_USERNAME": "example",
                       "CALDAV_APP_PASSWORD": "example", "DDL_DEDICATED_CALENDAR_CONFIRMED": "1"}
                with (self.subTest(options=options), patch("ddl_assistant.__main__.os.getenv", side_effect=env.get),
                      patch("ddl_assistant.__main__.qq_sink"), redirect_stdout(StringIO()) as output):
                    self.assertEqual(main(args), 1)
                    self.assertEqual(json.loads(output.getvalue())["blackboard_source_missing"], 1)

    def test_duplicate_properties_are_reviewed_per_id_without_falling_back(self):
        semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, ())
        stable = "_blackboard.platform.gradebook2.GradableItem-_{n}_1@bbapps10"
        def row(n, fields, version="20270103T000000Z"):
            return (f"BEGIN:VEVENT\nUID:{stable.format(n=n)}\nSUMMARY:Lab {n}\n"
                    f"LAST-MODIFIED:{version}\n{fields}\nEND:VEVENT\n")

        due = "DTSTART:20270110T100000Z"
        rows = [row(1, due),
                row(2, due + "\nDTSTART:20270111T100000Z"),
                row(3, "DUE:20270110T100000Z\nDUE:bad"),
                row(4, due + "\nSTATUS:CONFIRMED\nSTATUS:CANCELLED"),
                row(5, due + "\nLAST-MODIFIED:20270105T000000Z"),
                row(6, due + f"\nUID:{stable.format(n=7)}"),
                row(8, due + "\n" + due),
                row(9, due + "\nSUMMARY:another label"),
                row(10, due + "\nDTSTART:20270111T100000Z"), row(10, due, "20270104T000000Z")]
        rows.extend(row(n, due, "20270101T000000Z") for n in range(2, 10))
        for ordered in (rows, list(reversed(rows))):
            raw = ("BEGIN:VCALENDAR\n" + "".join(ordered) + "END:VCALENDAR").encode()
            batch = parse_assignment_batch(raw, semester, include_unlabeled=True, require_gradable_id=True)
            self.assertEqual({x.source_id for x in batch.candidates}, {stable.format(n=1),stable.format(n=10)})
            self.assertEqual(set(batch.review), {"bb:term:" + stable.format(n=n) for n in range(2,10)})
            self.assertEqual(set(batch.withdrawn), {"bb:term:" + stable.format(n=n) for n in (2,3,4)})
            self.assertIn("bb:term:" + stable.format(n=8), batch.observed_deadlines)
            self.assertEqual(set(batch.withdrawn.values()), {datetime(2027,1,3,tzinfo=timezone.utc)})

        for fields in (due + "\n" + due, due + "\nSTATUS:CONFIRMED\nSTATUS:CANCELLED"):
            with self.assertRaises(ValueError):
                events(("BEGIN:VCALENDAR\n" + row(1, fields) + "END:VCALENDAR").encode())
        damaged = ("BEGIN:VCALENDAR\n" + row(1, due).replace("END:VEVENT", "END:VTODO") + "END:VCALENDAR").encode()
        with self.assertRaises(ValueError):
            parse_assignment_batch(damaged, semester)

    def test_batch_isolates_latest_conflicts_and_remembers_revisions_without_usable_dates(self):
        semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, ())
        version = datetime(2027, 1, 3, tzinfo=timezone.utc)
        def stable(n):
            return f"_blackboard.platform.gradebook2.GradableItem-_{n}_1@bbapps10"

        def row(n, info, stamp="20270103T000000Z"):
            revision = f"LAST-MODIFIED:{stamp}\n" if stamp else ""
            return f"BEGIN:VEVENT\nUID:{stable(n)}\n{revision}SUMMARY:Lab {n}\n{info}\nEND:VEVENT\n"

        first, other = "DTSTART:20270114T120000Z", "DTSTART:20270115T120000Z"
        rows = [row(1, first), row(2, "STATUS:CANCELLED"), row(3, "DTSTART:20270201T120000Z"),
                row(4, first), row(4, other), row(5, first, None), row(5, other, None),
                row(6, "DTSTART:20270132T120000Z"), row(7, "DTSTART:missing"),
                row(8, "RRULE:FREQ=WEEKLY\n"+first), row(9, first), row(9, "DTSTART:missing"),
                row(10, first, "20270101T000000Z"), row(10, other, "20270101T000000Z"), row(10, first),
                row(11, "STATUS:CANCELLED"), row(11, first)]
        with TemporaryDirectory() as tmp:
            for order in (rows, list(reversed(rows))):
                raw = ("BEGIN:VCALENDAR\n" + "".join(order) + "END:VCALENDAR").encode()
                batch = blackboard_items(raw, semester, Path(tmp) / "map.json", None)
                self.assertEqual({i.source_id for i in batch.candidates}, {stable(1), stable(10)})
                self.assertEqual(batch.withdrawn, {f"bb:term:{stable(n)}":version for n in (2, 4, 6, 7, 8, 9, 11)})
                self.assertEqual(batch.observed_deadlines, {f"bb:term:{stable(3)}":
                                                 (version, datetime(2027, 2, 1, 12, tzinfo=timezone.utc))})
                self.assertEqual(len(batch.review), 7)

    def test_pipeline_plans_withdrawals_and_isolates_state_failure(self):
        when = datetime(2027, 1, 3, tzinfo=timezone.utc)
        item = Candidate("bb:term:three", "assignment", "", "Independent assignment", when)
        source = BlackboardBatch(candidates=[item], review=["bb:term:one"],
                                 withdrawn={"bb:term:one":when, "bb:term:two":when})
        sink = Mock()
        sink.get.return_value = None
        sink.plan_deadline.return_value = None
        sink.record_withdrawal.side_effect = ["review", "review"]
        preview = run_pipeline({"blackboard":lambda: source}, sink)
        self.assertEqual(preview["review"], 2)
        sink.apply.assert_not_called()
        sink.record_withdrawal.reset_mock()
        sink.record_withdrawal.side_effect = [OSError("private path"), "skip"]
        result = run_pipeline({"blackboard":lambda: source}, sink, apply=True)
        self.assertEqual(sink.record_withdrawal.call_args_list, [call("bb:term:one",when), call("bb:term:two",when)])
        self.assertEqual((result["review"], result["errors"], result["create"]), (1, 1, 1))
        self.assertEqual(sink.apply.call_args.args[0].item, item)
        self.assertNotIn("private path", str(result))

    def test_latest_gradebook_revision_supersedes_older_deadline_before_filtering(self):
        semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, ())
        stable = "_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10"

        def revision(day, fields):
            return (f"BEGIN:VEVENT\nUID:2027010{day}T120000Z-{stable}\n"
                    f"LAST-MODIFIED:2027010{day}T100000Z\n{fields}\nEND:VEVENT\n")

        original = revision(1, "SUMMARY:Lab\nDTSTART:20270115T120000Z")
        restored = revision(3, "SUMMARY:Lab\nDTSTART:20270118T120000Z")
        for fields in ("STATUS:CANCELLED", "SUMMARY:Lab\nDTSTART:20270201T120000Z"):
            superseding = revision(2, fields)
            for rows, expected_days in (
                ((original, superseding), []),
                ((superseding, original), []),
                ((superseding, restored, original), [18]),
            ):
                with self.subTest(fields=fields, expected_days=expected_days, rows=rows):
                    raw = ("BEGIN:VCALENDAR\n" + "".join(rows) + "END:VCALENDAR").encode()
                    items = parse_assignments(raw, semester, include_unlabeled=True, require_gradable_id=True)
                    self.assertEqual([item.starts_at.day for item in items], expected_days)

    def test_only_out_of_semester_conflicts_do_not_block_current_assignments(self):
        semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, ())
        rows = []
        for number, day in ((1, "20261220"), (1, "20261221"), (2, "20270110")):
            rows.append(f"BEGIN:VEVENT\nUID:_blackboard.platform.gradebook2.GradableItem-_{number}_1@bbapps10\n"
                        f"SUMMARY:Lab {number}\nDTSTART:{day}T120000Z\nEND:VEVENT\n")
        raw = ("BEGIN:VCALENDAR\n" + "".join(rows) + "END:VCALENDAR").encode()
        items = parse_assignments(raw, semester, include_unlabeled=True, require_gradable_id=True)
        self.assertEqual([item.title for item in items], ["Lab 2"])

    def test_gradable_item_id_admits_lab_and_unknown_course_without_title_guess(self):
        course = Course("CS101", "Computer Science", (), ())
        semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, (course,))
        stable = "_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10"

        def event(uid, title):
            return (f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{title}\n"
                    "DTSTART:20270105T120000Z\nEND:VEVENT\n")

        raw = ("BEGIN:VCALENDAR\n" + event("20270101T020101Z-" + stable, "实验 3")
               + event("non-assignment", "CS101 Assignment") + "END:VCALENDAR\n").encode()
        bare, = parse_assignments(raw, semester, include_unlabeled=True, require_gradable_id=True)
        labeled, = parse_assignments(raw, semester, include_unlabeled=True, require_gradable_id=True,
                                     course_map={sha256(stable.encode()).hexdigest(): course.name})
        self.assertEqual((bare.course_code, bare.title), ("", "实验 3"))
        self.assertEqual((labeled.course_code, labeled.title), ("CS101", "Computer Science ｜ 实验 3"))
        self.assertEqual((labeled.key, labeled.starts_at), (bare.key, bare.starts_at))

    def test_verified_id_resolves_title_that_mentions_two_courses(self):
        courses = (Course("CS101", "Computer Science", (), ()), Course("MA101", "Mathematics", (), ()))
        semester = Semester("term", date(2027, 1, 1), date(2027, 1, 31), timezone.utc, courses)
        stable = "_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10"
        raw = ("BEGIN:VCALENDAR\nBEGIN:VEVENT\n" + f"UID:{stable}\n"
               "SUMMARY:CS101 and MA101 joint lab\nDTSTART:20270105T120000Z\nEND:VEVENT\nEND:VCALENDAR\n").encode()
        item, = parse_assignments(raw, semester, include_unlabeled=True,
                                  course_map={sha256(stable.encode()).hexdigest(): "Computer Science"})
        self.assertEqual(item.course_code, "CS101")

    def test_labeled_and_unlabeled_with_home_work_variant_only_in_opt_in_mode(self):
        sha = sha256(b"verified-course-event").hexdigest()
        course = Course("DEMO201B", "Sample Mechanics", (), ())
        semester = Semester("fall", date(2026, 9, 1), date(2027, 1, 31),
                            timezone(timedelta(hours=8)), (course,),
                            blackboard_course_overrides=((sha, course.code),))

        def event(uid, title):
            return (f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{title}\n"
                    "DTSTART;TZID=Asia/Shanghai:20261205T235900\nEND:VEVENT\n")

        raw = ("BEGIN:VCALENDAR\n"
               + event("verified-course-event", "Homework Chapter 12")
               + event("different-event", "Homework Chapter 12")
               + event("spaces", "Home work 12")
               + event("ignore", "Lecture 12")
               + event("known", "DEMO201B Assignment 12")
               + "END:VCALENDAR\n").encode()
        got = {item.source_id: item.course_code for item in
               parse_assignments(raw, semester, include_unlabeled=True)}
        self.assertEqual(got, {"verified-course-event": "DEMO201B",
                               "different-event": "", "spaces": "", "known": "DEMO201B"})
        titled = {i.source_id: i.title for i in parse_assignments(raw, semester)}
        self.assertEqual(titled["verified-course-event"], "Sample Mechanics ｜ Homework Chapter 12")
        self.assertEqual(titled["known"], "Sample Mechanics ｜ Assignment 12")
        self.assertEqual([i.source_id for i in parse_assignments(raw, semester)],
                         ["verified-course-event", "known"])

    def test_live_style_id_is_stable_and_generated_stamp_is_not_a_revision(self):
        stable = "_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10"
        course = Course("DEMO201B", "Sample Mechanics", (), ())
        semester = Semester("fall", date(2026, 9, 1), date(2027, 1, 31),
                            timezone(timedelta(hours=8)), (course,),
                            blackboard_course_overrides=((sha256(stable.encode()).hexdigest(), course.code),))
        def feed(stamp):
            return ("BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
                    f"UID:{stamp}-{stable}\nDTSTAMP:{stamp}\n"
                    "SUMMARY:Home work11\nDTSTART;TZID=Asia/Shanghai:20261205T235900\n"
                    "END:VEVENT\nEND:VCALENDAR\n").encode()
        a, = parse_assignments(feed("20261201T020101Z"), semester, include_unlabeled=True)
        b, = parse_assignments(feed("20261201T020102Z"), semester, include_unlabeled=True)
        self.assertEqual(a, b)
        self.assertEqual(a.course_code, "DEMO201B")
        self.assertIsNone(a.source_at)
        self.assertFalse(a.explicit_revision)
