#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Inspect local OpenCode v2 history. Only the matching CLI may remove sessions."""

import argparse
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path


class Stop(Exception):
    """Only fixed, non-sensitive messages are safe to print."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Stop("Invalid arguments. See --help.")


def interactive():
    return (sys.stdin.isatty() and sys.stdout.isatty() and
            os.fstat(sys.stdin.fileno()).st_rdev == os.fstat(sys.stdout.fileno()).st_rdev)


def confirm(message, expected):
    if not interactive():
        raise Stop("Confirmation requires an interactive terminal without redirection.")
    if input(message + " Type " + expected + ": ") != expected:
        raise Stop("Confirmation did not match.")


def checked(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not kind or info.st_uid != os.getuid() or info.st_mode & 0o022 or path.resolve(strict=True) != path:
        raise Stop("Unsafe local file or directory.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def local_paths():
    home = Path(os.environ.get("HOME", ""))
    data = home / ".local/share"
    if (not home.is_absolute() or home == Path("/") or
            os.environ.get("XDG_DATA_HOME", str(data)) != str(data) or
            any(k.startswith(("OPENCODE_DB", "OPENCODE_DATABASE", "OPENCODE_SERVER",
                              "OPENCODE_TEST_HOME", "OPENCODE_CONFIG", "OPENCODE_ATTACH"))
                for k in os.environ)):
        raise Stop("Only a standard local OpenCode profile is supported.")
    db = data / "opencode/opencode.db"
    for directory in (home, home / ".local", data, db.parent):
        checked(directory, directory=True)
    return home, db


def fingerprint(path):
    main = checked(path)
    wal = shm = None
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            file = checked(Path(str(path) + suffix))
        except FileNotFoundError:
            continue
        if suffix == "-wal":
            wal = file
        elif suffix == "-shm":
            shm = file[:2]
        else:
            raise Stop("Database journal present. Close OpenCode and retry.")
    if wal and wal[2] and not shm:
        raise Stop("Incomplete WAL state. Close OpenCode and retry.")
    return main, wal, shm


def offline(path, state):
    """Standalone 2.6.7 can leave an empty WAL and its SHM even after clean exit."""
    _, wal, shm = state
    if not wal and not shm:
        return
    if not wal or not shm or wal[2]:
        raise Stop("Database has pending or incomplete sidecars. Close OpenCode cleanly. Never remove its files.")
    # Accept only empty, paired, unused, unchanged sidecars. Never truncate or unlink them.
    owners = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", str(path),
                             str(path) + "-wal", str(path) + "-shm"],
                            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
                            capture_output=True, timeout=8)
    if owners.returncode != 1 or owners.stdout or owners.stderr or fingerprint(path) != state:
        raise Stop("Cannot verify database is closed. Quit OpenCode cleanly and preview again.")


@contextmanager
def reading(path, expected):
    if fingerprint(path) != expected:
        raise Stop("Database changed. Preview again.")
    # Without a live WAL, immutable avoids creating SQLite sidecars on inspection.
    live = expected[1] and expected[1][2]
    uri = path.as_uri() + ("?mode=ro" if live else "?mode=ro&immutable=1")
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db
    if fingerprint(path) != expected:
        raise Stop("Concurrent database change. Preview again.")


SESSION_COLUMNS = set("""
    id project_id workspace_id parent_id fork_session_id fork_boundary slug directory path
    title version share_url summary_additions summary_deletions summary_files summary_diffs
    metadata cost tokens_input tokens_output tokens_reasoning tokens_cache_read tokens_cache_write
    revert permission agent model time_created time_updated time_busy time_idle time_viewed
    idle_outcome time_compacting time_archived time_suspended resume_attempts doorbell
""".split())


def check_schema(db):
    tables = {"session_v2", "session_message", "session_part", "session_inbox", "job", "automation"}
    actual = {r[1] for r in db.execute("PRAGMA main.table_list") if r[2] == "table"}
    fields = {r[1]: r for r in db.execute("PRAGMA main.table_xinfo(session_v2)")}
    if (not tables <= actual or fields.keys() != SESSION_COLUMNS or
            fields["id"][5] != 1 or sum(field[5] for field in fields.values()) != 1 or
            any(field[6] for field in fields.values()) or
            any(fields[k][2].upper() != "TEXT" for k in ("id", "project_id", "parent_id")) or
            any(fields[k][2].upper() != "INTEGER" for k in fields if k.startswith("time_"))):
        raise Stop("Unsupported OpenCode database schema.")
    expected = set("""blob_ref blob_ref_v2 codemode_repl_blob_ref codemode_repl_session
                      instruction_entry instruction_state session_asset session_inbox
                      session_message session_part""".split())
    refs = list(db.execute("""
        SELECT s.name, f.[from], f.[to], f.on_delete FROM sqlite_schema AS s,
               pragma_foreign_key_list(s.name) AS f
         WHERE s.type='table' AND lower(f.[table])='session_v2'"""))
    if (db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' LIMIT 1").fetchone()
            or len(refs) != len(expected) or
            set(refs) != {(table, "session_id", "id", "CASCADE") for table in expected}):
        raise Stop("Unexpected triggers or session relationships.")
    return db.execute("PRAGMA schema_version").fetchone()[0]


# Traverse by parent_id, exactly as Session.remove does. Project and session IDs
# stay in memory. Sensitive columns are never returned to Python.
ROWS = """
WITH RECURSIVE tree(root, id) AS (
    SELECT id, id FROM session_v2 WHERE parent_id IS NULL {scope}
    UNION ALL
    SELECT tree.root, child.id FROM tree JOIN session_v2 child ON child.parent_id = tree.id
)
SELECT tree.root, s.id, s.parent_id, s.project_id,
       s.time_created, s.time_updated, s.time_busy, s.time_idle, s.time_viewed,
       s.workspace_id IS NOT NULL OR s.share_url IS NOT NULL OR s.time_archived IS NOT NULL
       OR s.fork_session_id IS NOT NULL OR s.fork_boundary IS NOT NULL
       OR s.id IN (SELECT fork_session_id FROM session_v2 WHERE fork_session_id IS NOT NULL)
       OR s.revert IS NOT NULL OR s.time_compacting IS NOT NULL
       OR s.time_suspended IS NOT NULL OR s.resume_attempts IS NOT 0 OR s.doorbell IS NOT 0
       OR s.id IN (SELECT session_id FROM session_inbox)
       OR s.id IN (SELECT session_id FROM job)
       OR coalesce(s.id IN (SELECT child_session_id FROM job), 0)
       OR coalesce(s.id IN (SELECT session_id FROM automation), 0)
       OR s.id IN (SELECT m.session_id FROM automation a JOIN session_message m ON m.id = a.last_message_id)
FROM tree JOIN session_v2 s ON s.id = tree.id
"""


def eligible(db, row, project, cutoff):
    sid, _, owner, created, updated, busy, idle, viewed, protected = row
    if (protected or not owner or project != owner or not isinstance(sid, str) or
            not re.fullmatch(r"ses_[A-Za-z0-9_-]{8,96}", sid)):
        return False
    timestamps = [created, updated] + [t for t in (busy, idle, viewed) if t is not None]
    if not all(type(t) is int and 1_000_000_000_000 <= t < cutoff for t in timestamps):
        return False
    if updated < created or (busy is not None and (idle is None or busy > idle)):
        return False
    # Some lifecycle events do not advance session_v2.time_updated.
    return db.execute("""
        SELECT 1 FROM session_message WHERE session_id = ?1 AND
            (typeof(time_created) != 'integer' OR typeof(time_updated) != 'integer'
             OR time_created < 1000000000000 OR time_updated < time_created OR time_updated >= ?2)
        UNION ALL
        SELECT 1 FROM session_part WHERE session_id = ?1 AND
            (typeof(time_created) != 'integer' OR typeof(time_updated) != 'integer'
             OR time_created < 1000000000000 OR time_updated < time_created OR time_updated >= ?2)
        LIMIT 1""", (sid, cutoff)).fetchone() is None


def select(db, cutoff, root=None):
    trees = defaultdict(dict)
    scope = "" if root is None else "AND id = ?"
    for key, *row in db.execute(ROWS.format(scope=scope), () if root is None else (root,)):
        trees[key][row[0]] = row
    plan = {}
    for key, tree in trees.items():
        project = tree[key][2]
        if all(eligible(db, row, project, cutoff) for row in tree.values()):
            plan[key] = tree
    return len(trees), plan


def cli(home, executable, state, *args):
    # No inherited remote endpoints, credentials, shell, search path or project cwd.
    binary = home / ".opencode/bin/opencode"
    current, path = local_paths()
    for directory in (binary.parent.parent, binary.parent):
        checked(directory, directory=True)
    if (current != home or checked(binary) != executable or not os.access(binary, os.X_OK)
            or fingerprint(path) != state):
        raise Stop("Local OpenCode installation or database changed.")
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
           "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
           "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1"}
    result = subprocess.run([str(binary), *args], cwd="/", env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=90, check=True)
    return result.stdout.strip()


def verify(db, tree, remaining, schema):
    if (db.execute("PRAGMA schema_version").fetchone()[0] != schema or
            db.execute("SELECT count(*) FROM session_v2").fetchone()[0] != remaining):
        raise Stop("Unexpected database changes after deletion.")
    ids = list(tree)
    for start in range(0, len(ids), 300):
        batch = ids[start:start + 300]
        marks = ",".join("?" for _ in batch)
        if db.execute(f"""SELECT 1 FROM session_v2
                           WHERE id IN ({marks}) OR parent_id IN ({marks}) LIMIT 1""",
                      batch * 2).fetchone():
            raise Stop("Session tree deletion was incomplete.")


def run(args):
    home, path = local_paths()
    cutoff = time.time_ns() // 1_000_000 - args.days * 86_400_000
    state = fingerprint(path)
    with reading(path, state) as db:
        schema = check_schema(db)
        total = db.execute("SELECT count(*) FROM session_v2").fetchone()[0]
        roots, plan = select(db, cutoff)
    count = sum(map(len, plan.values()))
    print(f"days={args.days} sessions={total} roots={roots} selected_roots={len(plan)} "
          f"selected_sessions={count} retained_sessions={total - count}")
    if not args.apply or not plan:
        return
    offline(path, state)
    prompt = f"DELETE {len(plan)} ROOTS {count} SESSIONS"
    confirm(f"All local projects. Older than {args.days} days. Close OpenCode and confirm a backup first.", prompt)
    binary = home / ".opencode/bin/opencode"
    executable = checked(binary)
    if (cli(home, executable, state, "--version") != b"opencode v2.6.7" or
            cli(home, executable, state, "debug", "paths", "db") != os.fsencode(path)):
        raise Stop("OpenCode version or database path mismatch.")
    verified = 0
    for index, (root, tree) in enumerate(plan.items(), 1):
        offline(path, state)
        with reading(path, state) as db:
            if select(db, cutoff, root)[1] != {root: tree}:
                raise Stop("Selection changed. Preview again.")
        cli(home, executable, state, "session", "delete", "--standalone", root)
        after = fingerprint(path)
        if after[0][:2] != state[0][:2]:
            raise Stop("Database file was replaced.")
        offline(path, after)
        total -= len(tree)
        with reading(path, after) as db:
            verify(db, tree, total, schema)
        state = after
        verified += len(tree)
        print(f"verified_roots={index} verified_sessions={verified}", flush=True)


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--days", type=int, default=7, help="Minimum age in whole days (default 7)")
    parser.add_argument("--apply", action="store_true", help="Prompt before irreversible CLI deletion")
    try:
        args = parser.parse_args(argv)
        if args.days < 1:
            raise Stop("Days must be positive.")
        run(args)
        return 0
    except Stop as error:
        print(error, file=sys.stderr)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, EOFError, KeyboardInterrupt):
        print("Local checks or CLI failed. No further actions.", file=sys.stderr)
    print("Previous actions may have completed. Inspect again before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
