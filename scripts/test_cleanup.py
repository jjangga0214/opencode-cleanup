"""Synthetic SQLite and mocked command tests. Never start OpenCode."""

import io
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cleanup


DAY = 86_400_000
NOW = 1_800_000_000_000
OLD = NOW - 30 * DAY
A, B, C, D = (f"ses_{i:012}" for i in range(4))
SCHEMA = """
CREATE TABLE session_v2(
    id TEXT PRIMARY KEY, project_id TEXT DEFAULT 'project', workspace_id TEXT,
    parent_id TEXT, fork_session_id TEXT, fork_boundary TEXT, slug TEXT, directory TEXT,
    path TEXT, title TEXT DEFAULT 'private title', version TEXT, share_url TEXT,
    summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
    summary_diffs TEXT, metadata TEXT, cost REAL, tokens_input INTEGER, tokens_output INTEGER,
    tokens_reasoning INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER,
    revert TEXT, permission TEXT, agent TEXT, model TEXT, time_created INTEGER,
    time_updated INTEGER, time_busy INTEGER, time_idle INTEGER, time_viewed INTEGER,
    idle_outcome TEXT, time_compacting INTEGER, time_archived INTEGER, time_suspended INTEGER,
    resume_attempts INTEGER DEFAULT 0, doorbell INTEGER DEFAULT 0
);
CREATE TABLE session_inbox(session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE, payload TEXT);
CREATE TABLE job(session_id TEXT, child_session_id TEXT, status TEXT);
CREATE INDEX job_session_idx ON job(session_id);
CREATE INDEX job_child_session_idx ON job(child_session_id);
CREATE TABLE automation(session_id TEXT, last_message_id TEXT);
CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE, time_created INTEGER,
                             time_updated INTEGER, data TEXT);
CREATE TABLE session_part(session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE, time_created INTEGER, time_updated INTEGER, data TEXT);
""" + "".join(f"CREATE TABLE {name}(session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE);"
              for name in ("blob_ref", "blob_ref_v2", "codemode_repl_blob_ref", "codemode_repl_session",
                           "instruction_entry", "instruction_state", "session_asset"))


class CleanupTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.home = Path(temp)
        self.enterContext(patch.dict(os.environ, {"HOME": temp, "SECRET": "private value"}, clear=True))
        self.enterContext(patch.object(cleanup.time, "time_ns", return_value=NOW * 1_000_000))
        self.command = self.enterContext(patch.object(cleanup.subprocess, "run", side_effect=self.fake))
        self.terminal = self.enterContext(patch.object(cleanup, "interactive", return_value=True))
        self.binary = self.home / ".opencode/bin/opencode"
        self.path = self.home / ".local/share/opencode/opencode.db"
        for directory in (self.binary.parent, self.path.parent):
            directory.mkdir(parents=True)
        self.binary.touch(mode=0o700)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(SCHEMA)
        self.version = b"opencode v2.6.7\n"
        self.db_reply = os.fsencode(self.path)
        self.calls = []
        self.remove = self.simulate_delete

    def sql(self, sql, *args):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(sql, args).fetchall()
            db.commit()
            return rows

    def add(self, sid, parent=None, **extra):
        fields = dict(id=sid, parent_id=parent, time_created=OLD, time_updated=OLD)
        fields.update(extra)
        self.sql(f"INSERT INTO session_v2 ({','.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                 *fields.values())

    def fake(self, argv, **kwargs):
        if argv[0] == "/usr/sbin/lsof":
            return subprocess.CompletedProcess(argv, 0, b"1234\n", b"")
        self.assertEqual(argv[0], str(self.binary))
        self.assertEqual(kwargs["cwd"], "/")
        self.assertEqual(kwargs["env"]["HOME"], str(self.home))
        self.assertNotIn("SECRET", kwargs["env"])
        self.assertNotIn("OPENCODE_SERVER", kwargs["env"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(kwargs["check"])
        if argv[1:] == ["--version"]:
            output = self.version
        elif argv[1:] == ["debug", "paths", "db"]:
            output = self.db_reply
        else:
            self.assertEqual(argv[1:-1], ["session", "delete", "--standalone"])
            self.calls.append(argv[-1])
            self.remove(argv[-1])
            output = b"private output"
        return subprocess.CompletedProcess(argv, 0, output)

    def simulate_delete(self, root):
        self.sql("""WITH RECURSIVE tree(id) AS (
                     SELECT ? UNION ALL SELECT s.id FROM session_v2 s JOIN tree t ON s.parent_id=t.id
                    ) DELETE FROM session_v2 WHERE id IN tree""", root)

    def invoke(self, *args, answer=None, status=0):
        def confirm(prompt):
            self.assertIsNotNone(answer)
            return answer() if callable(answer) else answer

        out = io.StringIO()
        with redirect_stderr(out), redirect_stdout(out), patch("builtins.input", side_effect=confirm):
            code = cleanup.main(args)
        text = out.getvalue()
        self.assertEqual(code, status, text)
        for value in (str(self.home), "private", "ses_", "project name"):
            self.assertNotIn(value, text)
        return text

    def test_default_read_only_and_strict_cutoff(self):
        self.add(A)
        self.add(B, A)
        self.add(C, time_created=NOW - 7 * DAY, time_updated=NOW - 7 * DAY)
        self.add(D, parent="ses_missing000")
        self.sql("PRAGMA journal_mode=WAL")
        before = cleanup.fingerprint(self.path)
        self.assertIn("selected_roots=1 selected_sessions=2", self.invoke())
        self.assertIn("selected_roots=2 selected_sessions=3", self.invoke("--days", "6"))
        self.assertEqual(cleanup.fingerprint(self.path), before)
        self.command.assert_not_called()

    def test_active_wal_contains_new_work(self):
        self.add(A)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE session_v2 SET doorbell=1")
            db.commit()
            self.assertIn("selected_roots=0", self.invoke("--apply"))
        self.command.assert_not_called()

    def test_descendant_blocks_entire_tree(self):
        blocked = [
            dict(time_created=NOW, time_updated=NOW), dict(time_updated=NOW), dict(time_viewed=NOW),
            dict(time_idle=NOW), dict(time_busy=OLD), dict(time_busy=OLD + 1, time_idle=OLD),
            dict(time_suspended=OLD), dict(time_compacting=OLD), dict(doorbell=1), dict(resume_attempts=1),
            dict(share_url="private URL"), dict(fork_session_id=A), dict(fork_boundary="{}"),
            dict(workspace_id="remote"), dict(time_archived=OLD), dict(revert="{}"),
            dict(project_id="project name"), dict(time_updated=None), dict(time_created=OLD // 1000),
        ]
        for index, extra in enumerate(blocked):
            root = f"ses_root{index:07}"
            self.add(root)
            self.add(root + "c", root)
            self.add(root + "g", root + "c", **extra)
        self.add("-bad-id")
        self.add(A, B)
        self.add(B, A)
        self.assertIn("selected_roots=0", self.invoke("--apply"))
        self.command.assert_not_called()

    def test_pending_related_records_and_recent_content(self):
        self.add(A)
        self.add(B, fork_session_id=A)
        cases = [
            ("INSERT INTO job(session_id,status) VALUES (?, 'running')",),
            ("INSERT INTO job(child_session_id,status) VALUES (?, 'completed')",),
            ("INSERT INTO automation(session_id) VALUES (?)",),
            ("INSERT INTO session_inbox VALUES (?, 'private payload')",),
            ("INSERT INTO session_part VALUES (?, ?, ?, 'private part')", OLD, NOW),
            ("INSERT INTO session_message VALUES ('m1', ?, ?, ?, 'private message')", NOW, NOW),
            ("INSERT INTO session_message VALUES ('m2', ?, ?, ?, 'private message')", OLD, OLD),
        ]
        for i, (sql, *values) in enumerate(cases):
            root = f"ses_related{i:04}"
            self.add(root)
            self.add(root + "c", root)
            self.sql(sql, root + "c", *values)
        self.sql("INSERT INTO automation(last_message_id) VALUES ('m2')")
        self.assertIn("selected_roots=0", self.invoke("--apply"))
        self.command.assert_not_called()

    def test_confirmed_cli_only_deletes_roots(self):
        self.add(A, time_busy=OLD, time_idle=OLD, metadata="{}")
        self.add(B, A)
        self.add(C, project_id="other")
        self.add(D, time_updated=NOW)
        text = self.invoke("--apply", answer="DELETE 2 ROOTS 3 SESSIONS")
        self.assertCountEqual(self.calls, [A, C])
        self.assertEqual(self.sql("SELECT id FROM session_v2"), [(D,)])
        self.assertIn("verified_roots=2 verified_sessions=3", text)

    def test_redirected_confirmation(self):
        self.add(A)
        self.terminal.return_value = False
        self.invoke("--apply", status=1)
        self.command.assert_not_called()

    def test_reject_surprise_trigger_and_extra_cascade(self):
        self.add(A)
        self.sql("CREATE TRIGGER unexpected AFTER DELETE ON session_v2 BEGIN SELECT 1; END")
        self.invoke("--apply", status=1)
        self.sql("DROP TRIGGER unexpected")
        self.sql("CREATE TABLE extra(session_id TEXT REFERENCES session_v2(id) ON DELETE CASCADE)")
        self.invoke("--apply", status=1)
        self.command.assert_not_called()

    def test_bad_message_dates_are_not_old(self):
        self.add(A)
        self.add(B)
        self.sql("INSERT INTO session_message VALUES ('msg', ?, 0, 1, NULL)", A)
        self.sql("INSERT INTO session_part VALUES (?, ?, ?, NULL)", B, OLD, OLD - 1)
        self.assertIn("selected_sessions=0", self.invoke("--apply"))

    def test_new_sidecars_stop_following_deletions(self):
        self.add(A)
        self.add(B)
        def open_after(root):
            self.simulate_delete(root)
            Path(str(self.path) + "-shm").touch()
        self.remove = open_after
        self.invoke("--apply", answer="DELETE 2 ROOTS 2 SESSIONS", status=1)
        self.assertEqual(len(self.calls), 1)

    def test_empty_paired_sidecars_require_verified_no_owners(self):
        for suffix in ("-wal", "-shm"):
            Path(str(self.path) + suffix).touch()
        state = cleanup.fingerprint(self.path)
        with self.assertRaises(cleanup.Stop):
            cleanup.offline(self.path, state)
        self.command.side_effect = None
        self.command.return_value = subprocess.CompletedProcess([], 1, b"", b"")
        cleanup.offline(self.path, state)
        self.command.return_value = subprocess.CompletedProcess([], 1, b"", b"cannot read")
        with self.assertRaises(cleanup.Stop):
            cleanup.offline(self.path, state)

    def test_job_lookups_use_both_v2_indexes(self):
        for scope, args in (("", ()), ("AND id = ?", (A,))):
            query = "EXPLAIN QUERY PLAN " + cleanup.ROWS.format(scope=scope)
            plan = " ".join(row[3] for row in self.sql(query, *args))
            self.assertIn("job_session_idx", plan)
            self.assertIn("job_child_session_idx", plan)

    def test_binary_replaced_between_cli_checks(self):
        self.add(A)

        def swap(argv, **kwargs):
            result = self.fake(argv, **kwargs)
            self.binary.rename(self.binary.with_name("previous"))
            self.binary.touch(mode=0o700)
            return result

        self.command.side_effect = swap
        self.invoke("--apply", answer="DELETE 1 ROOTS 1 SESSIONS", status=1)
        self.assertEqual(self.command.call_count, 1)
        self.assertFalse(self.calls)

    def test_invalid_confirmation_version_path_and_argument(self):
        self.add(A)
        for args in (("--days", "0"), ("--ap",), ("--db", "private"), ("--days", "-1")):
            self.invoke(*args, status=1)
        self.invoke("--apply", answer="DELETE 1 ROOTS 2 SESSIONS", status=1)
        self.command.assert_not_called()
        self.version = b"opencode v2.6.8"
        self.invoke("--apply", answer="DELETE 1 ROOTS 1 SESSIONS", status=1)
        self.version = b"opencode v2.6.7"
        self.db_reply = b"/other/private.db"
        self.invoke("--apply", answer="DELETE 1 ROOTS 1 SESSIONS", status=1)
        self.assertFalse(self.calls)

    def test_untrusted_environment_schema_and_file_links(self):
        self.add(A)
        for name in ("XDG_DATA_HOME", "OPENCODE_DB", "OPENCODE_SERVER_URL", "OPENCODE_TEST_HOME"):
            with patch.dict(os.environ, {name: "private"}):
                self.invoke("--apply", status=1)
        self.sql("ALTER TABLE session_v2 ADD COLUMN unexpected TEXT")
        self.invoke("--apply", status=1)
        self.sql("ALTER TABLE session_v2 DROP COLUMN unexpected")
        other = self.path.with_suffix(".other")
        self.path.rename(other)
        self.path.symlink_to(other)
        self.invoke("--apply", status=1)
        self.path.unlink()
        self.path.hardlink_to(other)
        self.invoke("--apply", status=1)
        other.unlink()
        Path(str(self.path) + "-wal").symlink_to(self.path)
        self.invoke("--apply", status=1)
        self.command.assert_not_called()

    def test_change_while_confirming(self):
        self.add(A)

        def change():
            self.add(B, A, time_updated=NOW)
            return "DELETE 1 ROOTS 1 SESSIONS"

        self.invoke("--apply", answer=change, status=1)
        self.assertFalse(self.calls)

    def test_recheck_next_tree_even_if_counts_unchanged(self):
        for root, child in ((A, B), (C, D)):
            self.add(root)
            self.add(child, root)

        def change(root):
            self.simulate_delete(root)
            self.sql("UPDATE session_v2 SET time_suspended=? WHERE parent_id IS NOT NULL", NOW)

        self.remove = change
        self.invoke("--apply", answer="DELETE 2 ROOTS 4 SESSIONS", status=1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sql("SELECT count(*) FROM session_v2"), [(2,)])

    def test_quit_on_cli_failure_partial_or_wrong_deletion(self):
        self.add(A)
        self.add(B, A)
        self.add(C, share_url="private")
        answer = "DELETE 1 ROOTS 2 SESSIONS"

        def failure(_):
            raise subprocess.CalledProcessError(1, "private")

        for handler in (failure, lambda _: None,
                        lambda _: self.sql("DELETE FROM session_v2 WHERE id IN (?,?)", A, C)):
            self.remove = handler
            self.invoke("--apply", answer=answer, status=1)
        self.assertEqual(self.sql("SELECT id FROM session_v2"), [(B,)])


if __name__ == "__main__":
    unittest.main()
