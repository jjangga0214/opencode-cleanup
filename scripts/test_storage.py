"""Temporary SQLite fixtures. No OpenCode process or real user data."""
import io
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import storage
import test_cleanup


class StorageTest(unittest.TestCase):
    def setUp(self):
        fixture = test_cleanup.CleanupTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.f.add(test_cleanup.A)
        self.f.sql("CREATE TABLE padding(content BLOB)")
        self.f.sql("INSERT INTO padding VALUES(zeroblob(524288))")
        self.f.sql("DROP TABLE padding")
        self.start = self.f.path.stat().st_size

    def run_storage(self, *args, answer=None, status=0):
        output = io.StringIO()
        with (patch.object(sys, "argv", ["storage.py", *args]),
              patch("builtins.input", return_value=answer) as confirm,
              redirect_stdout(output), redirect_stderr(output)):
            self.assertEqual(storage.main(), status, output.getvalue())
            if answer is None:
                confirm.assert_not_called()
        self.assertEqual(self.f.calls, [])
        return output.getvalue()

    def test_report_and_decline(self):
        self.assertIn("reusable_bytes=", self.run_storage())
        self.run_storage("--compact", answer="no", status=1)
        self.assertEqual(self.f.path.stat().st_size, self.start)
        self.f.command.assert_not_called()

    def test_confirmation_preserves_sessions(self):
        out = self.run_storage("--compact", answer="COMPACT LOCAL DATABASE")
        self.assertIn("preserved_sessions=1 check=ok", out)
        self.assertLess(self.f.path.stat().st_size, self.start)
        self.assertEqual(self.f.sql("SELECT id FROM session_v2"), [(test_cleanup.A,)])
        self.assertIn("Nothing to compact", self.run_storage("--compact"))

    def test_do_not_touch_live_database(self):
        with closing(sqlite3.connect(self.f.path)) as db:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
            db.execute("SELECT count(*) FROM session_v2").fetchone()
            self.assertTrue(Path(str(self.f.path) + "-shm").is_file())
            self.run_storage("--compact", status=1)
            self.f.invoke("--apply", status=1)
        self.assertTrue(all(call.args[0][0] == "/usr/sbin/lsof" for call in self.f.command.call_args_list))

    def test_inadequate_disk_space(self):
        with patch.object(storage.shutil, "disk_usage") as usage:
            usage.return_value.free = self.start
            self.run_storage("--compact", status=1)
            self.f.command.assert_not_called()

    def test_wrong_version(self):
        self.f.version = b"opencode v3.0.0"
        self.run_storage("--compact", answer="COMPACT LOCAL DATABASE", status=1)
        self.assertEqual(self.f.path.stat().st_size, self.start)


if __name__ == "__main__":
    unittest.main()
