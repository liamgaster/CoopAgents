"""The doctor report has to be useful, and free of keys."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from coopagents import doctor
from coopagents.config import Settings


class RedactTest(unittest.TestCase):
    def test_keys_are_replaced(self):
        text = (
            "agent key sk-ag-0123456789abcdef0123456789abcdef\n"
            "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwx\n"
            "Authorization: Bearer abc.def.ghi\n"
            "GAME_SERVER_KEY=plainvalue\n"
            "postgres://user:hunter2@db.example.com/x"
        )
        cleaned = doctor.redact(text)
        for secret in (
            "0123456789abcdef", "sk-proj", "abc.def.ghi", "plainvalue", "hunter2",
        ):
            self.assertNotIn(secret, cleaned)
        self.assertIn("<redacted>", cleaned)

    def test_ordinary_text_is_untouched(self):
        line = "2026-11-28 10:00:00 INFO    coopagents: opening the window"
        self.assertEqual(doctor.redact(line), line)


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.settings = Settings(data_dir=self.data)

    def test_the_env_file_is_reported_by_name_only(self):
        env = self.data / ".env"
        env.write_text(
            "# provider keys\nOPENAI_API_KEY=sk-proj-thisisasecretvalue\n",
            encoding="utf-8",
        )
        with mock.patch("coopagents.config.env_file", lambda: env):
            text = doctor.report(self.settings, log_lines=0)
        self.assertIn("OPENAI_API_KEY", text)
        self.assertNotIn("thisisasecretvalue", text)

    def test_the_log_tail_is_redacted(self):
        logs = self.data / "logs"
        logs.mkdir()
        (logs / "coopagents.log").write_text(
            "opening the window\nmodel call with sk-ag-"
            "0123456789abcdef0123456789abcdef\n",
            encoding="utf-8",
        )
        text = doctor.report(self.settings, log_lines=10)
        self.assertIn("opening the window", text)
        self.assertNotIn("0123456789abcdef", text)

    def test_a_new_install_reports_what_it_knows(self):
        text = doctor.report(self.settings, log_lines=0)
        self.assertIn("CoopAgents doctor", text)
        self.assertIn("doctor", text)
        self.assertIn(str(self.data), text)
        self.assertIn("4 agent(s)", text)
        self.assertIn("update", text)

    def test_the_bundle_holds_the_report_and_a_redacted_log(self):
        logs = self.data / "logs"
        logs.mkdir()
        (logs / "coopagents.log").write_text(
            "x sk-cl-0123456789abcdef0123456789abcdef\n", encoding="utf-8"
        )
        path = doctor.bundle(self.settings)
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, self.data)
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            self.assertIn("doctor.txt", names)
            self.assertIn("coopagents.log", names)
            for name in names:
                body = archive.read(name).decode("utf-8")
                self.assertNotIn("0123456789abcdef", body)

    def test_a_build_record_is_described(self):
        record = {
            "version": "0.1.0",
            "built_at": "2026-01-01T00:00:00+00:00",
            "source_sha256": "a" * 64,
            "source_files": 42,
            "signing": {"status": "unsigned"},
            "artifacts": {},
        }
        folder = self.data / "build"
        folder.mkdir()
        (folder / "build-info.json").write_text(json.dumps(record), encoding="utf-8")
        with mock.patch.object(doctor, "_frozen", lambda: True), \
                mock.patch.object(doctor.sys, "executable", str(folder / "CoopAgents.exe")), \
                mock.patch.object(doctor, "_hash_matches", lambda path, expected: True):
            info = doctor.build_info()
            text = doctor.report(self.settings, log_lines=0)
        self.assertEqual(info["version"], "0.1.0")
        self.assertIn("source       aaaaaaaaaaaa", text)
        self.assertIn("signing      unsigned", text)


if __name__ == "__main__":
    unittest.main()
