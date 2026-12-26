#!/usr/bin/env python3
"""Account for OpenCode storage. Compact only on separate, explicit confirmation."""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

# Support isolated Python (-I) without resolving imports in the working directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import cleanup


def page_stats(connection):
    def value(pragma):
        return connection.execute("PRAGMA " + pragma).fetchone()[0]
    size = value("page_size")
    return size * value("page_count"), size * value("freelist_count")


def allocations(folder):
    # One filesystem walk, only when the user requests a disk report.
    wanted = ("snapshot", "log", "tool-output", "blob", "blobs", "storage", "repos")
    dirs = [folder / n for n in wanted if (folder / n).is_dir() and not (folder / n).is_symlink()]
    if not dirs:
        return {}
    result = subprocess.run(["/usr/bin/du", "-skx", *map(str, dirs)], check=True,
                            capture_output=True, timeout=90, text=True, env={"LC_ALL": "C"})
    return {Path(p).name: int(n) * 1024 for n, p in
            (row.split("\t", 1) for row in result.stdout.splitlines())}


def compact(home, dbfile, state, size, reusable):
    if not reusable:
        print("No fully free SQLite pages. Nothing to compact.")
        return
    cleanup.offline(dbfile, state)
    if shutil.disk_usage(dbfile.parent).free < 2 * size:
        raise cleanup.Stop("Insufficient working space for offline compaction.")
    phrase = "COMPACT LOCAL DATABASE"
    cleanup.confirm("This rewrites the database. Quit OpenCode and confirm a backup.", phrase)
    cleanup.offline(dbfile, state)
    executable = cleanup.checked(home / ".opencode/bin/opencode")
    if (cleanup.cli(home, executable, state, "--version") != b"opencode v2.6.7" or
            cleanup.cli(home, executable, state, "debug", "paths", "db") != os.fsencode(dbfile)
            or cleanup.fingerprint(dbfile) != state):
        raise cleanup.Stop("Version, file or location changed.")

    # The exclusive lock must survive COMMIT since VACUUM cannot run inside a transaction.
    with closing(sqlite3.connect(dbfile.as_uri() + "?mode=rw", uri=True,
                                 timeout=0, isolation_level=None)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0] != "exclusive":
            raise cleanup.Stop("Exclusive locking unavailable.")
        conn.execute("BEGIN EXCLUSIVE")
        cleanup.check_schema(conn)
        if cleanup.checked(dbfile) != state[0] or page_stats(conn) != (size, reusable):
            raise cleanup.Stop("Database changed before compaction.")
        count = conn.execute("SELECT count(*) FROM session_v2").fetchone()[0]
        if conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise cleanup.Stop("Database check failed. Compaction cancelled.")
        conn.execute("COMMIT")
        conn.execute("VACUUM")
        cleanup.check_schema(conn)
        if (conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",) or
                conn.execute("SELECT count(*) FROM session_v2").fetchone()[0] != count):
            raise cleanup.Stop("Post-compaction check failed. Stop and inspect your backup.")
    print(f"after_bytes={dbfile.stat().st_size} preserved_sessions={count} check=ok")


def main():
    parser = cleanup.Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--compact", action="store_true",
                        help="Prompt before an offline SQLite VACUUM. No sessions are selected or deleted.")
    try:
        args = parser.parse_args()
        home, dbfile = cleanup.local_paths()
        state = cleanup.fingerprint(dbfile)
        with cleanup.reading(dbfile, state) as conn:
            cleanup.check_schema(conn)
            size, reusable = page_stats(conn)
        print(f"database_bytes={state[0][2]} wal_bytes={state[1][2] if state[1] else 0} "
              f"logical_bytes={size} reusable_bytes={reusable}")
        if args.compact:
            compact(home, dbfile, state, size, reusable)
        else:
            print(" ".join(f"{name}_bytes={count}" for name, count in allocations(dbfile.parent).items()))
        return 0
    except cleanup.Stop as err:
        print(err, file=sys.stderr)
    except (EOFError, KeyboardInterrupt, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError):
        print("Storage check or maintenance interrupted. Recheck status before continuing.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
