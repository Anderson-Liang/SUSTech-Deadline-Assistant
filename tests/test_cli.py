import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from ddl_assistant.__main__ import main

ROOT = Path(__file__).resolve().parents[1]

class CliTests(unittest.TestCase):
    def test_demo_cli_parses_both_sources_without_credentials(self):
        p = subprocess.run([sys.executable,"-m","ddl_assistant","--demo"],cwd=ROOT,capture_output=True,text=True,check=True)
        summary = json.loads(p.stdout)
        self.assertEqual((summary["create"],summary["errors"],summary["mode"]),(2,0,"dry-run"))

    def test_demo_cannot_write(self):
        p = subprocess.run([sys.executable,"-m","ddl_assistant","--demo","--apply"],cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(p.returncode,2)
        self.assertIn("cannot write",p.stderr)

    def test_missing_config_preserves_private_path(self):
        p = subprocess.run([sys.executable,"-m","ddl_assistant","--config","do-not-log-test-value"],cwd=ROOT,capture_output=True,text=True)
        self.assertEqual(p.returncode,2)
        self.assertNotIn("do-not-log-test-value",p.stderr)

    def test_existing_blackboard_only_requires_calendar_check(self):
        p = subprocess.run([sys.executable, "-m", "ddl_assistant", "--existing-blackboard-only"],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn("requires --check-calendar", p.stderr)

    def test_blackboard_preview_uses_optional_mapping_and_survives_invalid_map(self):
        stable = "_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10"
        with TemporaryDirectory() as tmp:
            config, feed, cache = (Path(tmp) / filename for filename in ("term.toml", "feed.ics", "map.json"))
            config.write_text('''[semester]
id = "fall"
starts_on = 2099-09-01
ends_on = 2099-12-31
timezone = "Asia/Shanghai"
[[courses]]
code = "CS101"
name = "计算机科学"
''', encoding="utf-8")
            feed.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
                            f"UID:20991201T020101Z-{stable}\nSUMMARY:实验 3\n"
                            "DTSTART:20991205T120000Z\nEND:VEVENT\nEND:VCALENDAR\n", encoding="utf-8")
            args = ["--preview-blackboard", "--config", str(config), "--blackboard-file", str(feed),
                    "--blackboard-course-map", str(cache)]
            cache.write_text(json.dumps({"version": 1, "semester_id": "fall", "courses": {
                sha256(stable.encode()).hexdigest(): "计算机科学",
            }}), encoding="utf-8")
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main(args), 0)
            self.assertIn("计算机科学 ｜ 实验 3", output.getvalue())
            cache.write_text("incomplete", encoding="utf-8")
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as error:
                self.assertEqual(main(args), 0)
            self.assertIn("[待核对科目] 实验 3", output.getvalue())
            self.assertIn("course map", error.getvalue())
