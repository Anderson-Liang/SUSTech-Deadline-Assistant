import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from ddl_assistant import blackboard_publish
from ddl_assistant.blackboard_course_map import capture_courses, load_course_map
from ddl_assistant.blackboard_host import receive, save_capture
from ddl_assistant.blackboard_publish import publish_to_branch
from ddl_assistant.model import Course, Semester
from ddl_assistant.sources.blackboard import parse_assignments


MECH = Course("DEMO201B", "Sample Mechanics", (), ())
ELEC = Course("LAB202", "Sample Circuits", ("Sample Circuit Theory",), ())
SEMESTER = Semester("test-fall", date(2026, 9, 1), date(2027, 1, 31),
                    timezone.utc, (MECH, ELEC))
NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)


def stable(item, host="bbapps10"):
    return f"_blackboard.platform.gradebook2.GradableItem-{item}@{host}"


def feed(*rows):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for uid, title in rows:
        lines.extend(("BEGIN:VEVENT", f"UID:20261201T020101Z-{uid}", f"SUMMARY:{title}",
                      "DTSTART:20261205T155900Z", "END:VEVENT"))
    return ("\n".join([*lines, "END:VCALENDAR"]) + "\n").encode()


def event_hash(uid):
    return sha256(uid.encode()).hexdigest()


def capture(*rows):
    return {"version": 1, "rows": [{"id": uid, "course": course} for uid, course in rows]}


class CaptureTests(unittest.TestCase):
    def test_rotated_nodes_share_course_mappings_and_disagreement_leaves_course_unlabeled(self):
        old, canonical, current = (stable("_10_1", "bbapps" + n) for n in ("6", "10", "245"))
        raw = feed((current, "Homework 12"))
        def assignment(course_map, semester=SEMESTER):
            result, = parse_assignments(raw, semester, include_unlabeled=True, course_map=course_map)
            return result
        self.assertEqual(assignment({event_hash(old): MECH.name}).course_code, MECH.code)
        conflict = {event_hash(old): MECH.name, event_hash(current): ELEC.name}
        self.assertEqual(assignment(conflict).course_code, "")
        configured = replace(SEMESTER, blackboard_course_overrides=((event_hash(current), ELEC.code),))
        self.assertEqual(assignment({event_hash(canonical): MECH.name}, configured).course_code, "")
        captured = capture_courses(capture((old, MECH.name)), raw, SEMESTER, now=NOW)
        self.assertEqual((captured.courses, captured.upcoming, captured.unmatched),
                         ({event_hash(canonical): MECH.name}, {event_hash(canonical)}, 0))
        captured = capture_courses(capture((old, MECH.name)), raw, configured)
        self.assertEqual((captured.courses, captured.conflicts), ({}, 1))

    def test_same_assignment_title_can_map_to_two_courses_by_ics_ids(self):
        raw = feed((stable("_10_1"), "Homework 12"), (stable("_11_1"), "Homework 12"))
        result = capture_courses(capture(("_10_1", "DEMO201B - Sample Mechanics"),
                                         ("20261201T030101Z-" + stable("_11_1"), "Sample Circuit Theory")),
                                 raw, SEMESTER)
        self.assertEqual(result.courses, {event_hash(stable("_10_1")): MECH.name,
                                          event_hash(stable("_11_1")): ELEC.name})

    def test_bare_id_without_exactly_one_eligible_ics_uid_stays_unmatched(self):
        raw = feed((stable("_10_1"), "Homework 12"),
                   (stable("_10_1", "bbapps11"), "Homework 13"),
                   ("announcement-_11_1", "Course announcement"))
        result = capture_courses(capture(("_10_1", "DEMO201B"), ("_11_1", "LAB202"),
                                         ("_12_1", "DEMO201B")), raw, SEMESTER)
        self.assertEqual(result.courses, {})
        self.assertEqual(result.unmatched, 3)

    def test_browser_conflicts_do_not_write_course_evidence(self):
        raw = feed((stable("_10_1"), "Homework 12"), (stable("_11_1"), "Homework 12"))
        configured = replace(SEMESTER, blackboard_course_overrides=((event_hash(stable("_11_1")), MECH.code),))
        result = capture_courses(capture(("_10_1", "DEMO201B"), ("_10_1", "LAB202"),
                                         ("_11_1", "LAB202")), raw, configured)
        self.assertEqual(result.courses, {})
        self.assertEqual(result.conflicts, 2)

    def test_validated_browser_course_takes_priority_over_title_mentions(self):
        uid = stable("_10_1")
        raw = feed((uid, "Homework about DEMO201B"))
        result = capture_courses(capture(("_10_1", "LAB202")), raw, SEMESTER)
        self.assertEqual(result.courses, {event_hash(uid): ELEC.name})

    def test_same_configured_display_name_cannot_be_saved_as_verified(self):
        uid = stable("_10_1")
        configured = replace(SEMESTER, courses=(ELEC, replace(MECH, name=ELEC.name)))
        result = capture_courses(capture(("_10_1", "LAB202")), feed((uid, "Homework 12")), configured)
        self.assertEqual(result.courses, {})
        self.assertEqual(result.conflicts, 1)

    def test_local_map_retains_previous_nonconflicting_rows(self):
        raw = feed((stable("_10_1"), "Homework 12"), (stable("_11_1"), "Homework 12"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "courses.json"
            first = save_capture(capture(("_10_1", "DEMO201B")), raw, SEMESTER, path, now=NOW)
            second = save_capture(capture(("_11_1", "LAB202")), raw, SEMESTER, path, now=NOW)
            third = save_capture(capture(("_11_1", "LAB202")), raw, SEMESTER, path, now=NOW)
            self.assertEqual((first["saved"], second["saved"], third["saved"]), (1, 1, 0))
            self.assertEqual([(result["covered"], result["upcoming"]) for result in (first, second, third)],
                             [(1, 2), (2, 2), (2, 2)])
            self.assertEqual(load_course_map(path, SEMESTER),
                             {event_hash(stable("_10_1")): MECH.name,
                              event_hash(stable("_11_1")): ELEC.name})
            self.assertNotIn(stable("_10_1"), path.read_text(encoding="utf-8"))
            self.assertNotIn("Homework", path.read_text(encoding="utf-8"))

    def test_malformed_framed_message_receives_safe_error_and_no_processing(self):
        output = BytesIO()
        with patch("ddl_assistant.blackboard_host.handle_capture") as handle:
            receive(BytesIO(struct.pack("<I", 1_048_577)), output)
        handle.assert_not_called()
        data = output.getvalue()
        self.assertEqual(struct.unpack("<I", data[:4])[0], len(data) - 4)
        self.assertEqual(json.loads(data[4:]), {"ok": False, "error": "invalid_request"})

    def test_framed_message_is_read_once_and_response_contains_only_counts(self):
        raw = feed((stable("_10_1"), "Homework 12"))
        payload = json.dumps(capture(("_10_1", MECH.name))).encode()
        output = BytesIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "courses.json"
            receive(BytesIO(struct.pack("<I", len(payload)) + payload), output,
                    lambda request: save_capture(request, raw, SEMESTER, path, now=NOW))
        data = output.getvalue()
        self.assertEqual(struct.unpack("<I", data[:4])[0], len(data) - 4)
        self.assertEqual(json.loads(data[4:]), {"ok": True, "matched": 1, "conflicts": 0,
                                                "upcoming": 1, "covered": 1,
                                                "unmatched": 0, "saved": 1, "publish": "disabled"})


@unittest.skipUnless(shutil.which("git"), "Git is needed for isolated-branch verification")
class PublishTests(unittest.TestCase):
    def git(self, repository, *args):
        return subprocess.check_output(["git", "-C", str(repository), *args],
                                       stderr=subprocess.STDOUT, text=True).strip()

    def test_branch_only_contains_course_map_and_identical_capture_makes_no_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            remote = Path(directory) / "remote"
            remote.mkdir()
            self.git(remote, "init", "--bare")
            self.git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
            probe = subprocess.run(["git", "ls-remote", str(remote)], capture_output=True, text=True)
            if "NtCreateDirectoryObject" in probe.stderr and "0xC0000022" in probe.stderr:
                self.skipTest("Windows sandbox prevents Git's local transport helper from starting")
            self.assertEqual(probe.returncode, 0, probe.stderr)
            first = {event_hash(stable("_10_1")): MECH.name}
            second = {event_hash(stable("_11_1")): ELEC.name}
            self.assertEqual(publish_to_branch(str(remote), SEMESTER, first), "published")
            self.assertEqual(publish_to_branch(str(remote), SEMESTER, second), "published")
            self.assertEqual(publish_to_branch(str(remote), SEMESTER, first), "unchanged")
            branch = "blackboard-course-map"
            self.assertEqual(self.git(remote, "for-each-ref", "--format=%(refname)"), "refs/heads/" + branch)
            self.assertEqual(self.git(remote, "ls-tree", "--name-only", branch), "blackboard-course-map.json")
            self.assertEqual(self.git(remote, "rev-list", "--count", branch), "2")
            payload = json.loads(self.git(remote, "show", f"{branch}:blackboard-course-map.json"))
            self.assertEqual(payload, {"version": 1, "semester_id": SEMESTER.semester_id,
                                       "courses": first | second})


class GitHubVisibilityTests(unittest.TestCase):
    def test_publisher_uses_registered_git_executable_for_all_operations(self):
        url = b"https://github.com/test-owner/test-repo.git\n"
        credential = b"protocol=https\nhost=github.com\nusername=test\npassword=synthetic-placeholder\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            executable = root / "Git for Edge" / "git.exe"
            executable.parent.mkdir()
            executable.touch()
            (config / "blackboard-git.local").write_text(str(executable), encoding="utf-8")

            def run_git(command, **kwargs):
                self.assertEqual(command[0], str(executable))
                if "get-url" in command:
                    return subprocess.CompletedProcess(command, 0, stdout=url)
                if "credential" in command:
                    return subprocess.CompletedProcess(command, 0, stdout=credential)
                if "ls-remote" in command:
                    return subprocess.CompletedProcess(command, 2, stdout=b"")
                return subprocess.CompletedProcess(command, 0, stdout=b"")

            opener = Mock()
            opener.open.return_value = BytesIO(json.dumps({
                "full_name": "test-owner/test-repo", "visibility": "private", "default_branch": "main",
            }).encode())
            with patch.object(blackboard_publish.subprocess, "run", side_effect=run_git), \
                    patch.object(blackboard_publish, "build_opener", return_value=opener):
                self.assertEqual(blackboard_publish.publish_course_map(
                    root, SEMESTER, {event_hash(stable("_10_1")): MECH.name}), "published")

    def test_only_private_origin_with_separate_default_branch_is_eligible(self):
        url = b"https://github.com/test-owner/test-repo.git\n"
        credential = b"protocol=https\nhost=github.com\nusername=test\npassword=synthetic-placeholder\n"

        for visibility, branch, accepted in (("private", "main", True),
                                             ("public", "main", False),
                                             ("private", "blackboard-course-map", False)):
            with self.subTest(visibility=visibility, branch=branch):
                opener = Mock()
                opener.open.return_value = BytesIO(json.dumps({
                    "full_name": "test-owner/test-repo", "visibility": visibility, "default_branch": branch,
                }).encode())
                with patch.object(blackboard_publish, "_git", side_effect=[
                    Mock(stdout=url), Mock(stdout=url), Mock(stdout=credential),
                ]), patch.object(blackboard_publish, "build_opener", return_value=opener):
                    if accepted:
                        self.assertEqual(blackboard_publish._private_origin(Path(".")), url.decode().strip())
                    else:
                        with self.assertRaises(ValueError):
                            blackboard_publish._private_origin(Path("."))
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, "https://api.github.com/repos/test-owner/test-repo")
                self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-placeholder")
