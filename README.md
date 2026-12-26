# opencode-cleanup

Inspect how much space OpenCode uses on macOS, preview inactive conversations across local projects, and optionally remove old session trees. A recent reply in a child session protects the entire conversation.

Both reports are read-only by default. No background job, model call, or third-party Python package is required.

## Compatibility

| Component | Tested configuration |
| --- | --- |
| Platform | macOS on Apple Silicon |
| OpenCode | 2.6.7, installed at `~/.opencode/bin/opencode` |
| Local database | `~/.local/share/opencode/opencode.db` |
| Runtime | Python 3.11 or later with SQLite 3.37 or later |

The scripts check the database layout. Changes also require the tested OpenCode version, local file ownership, and the standard profile paths. Custom profiles, remote endpoints and other versions are outside the tested scope.

## Inspect storage

Clone this repository and review the scripts before running them. The commands below assume that `python3` is a trusted Python 3.11+ interpreter.

```sh
git clone https://github.com/jjangga0214/opencode-cleanup.git
cd opencode-cleanup
python3 -I -B scripts/storage.py
python3 -I -B scripts/cleanup.py --days 30
```

The storage report separates the database file, its write-ahead log, reusable SQLite pages, snapshots, logs and other selected directories. Reusable pages are part of the database. Do not add them to the file size. Session cleanup leaves project files, snapshots and log directories alone.

The preview prints aggregate counts without titles or message bodies. For example, an isolated test with six synthetic sessions produced this result.

```text
days=7 sessions=6 roots=4 selected_roots=2 selected_sessions=3 retained_sessions=3
```

The default retention window is seven 24-hour periods. A root qualifies only if every descendant also passes. Checks cover creation, updates, recent views, message and part activity, and pending work. The tool also protects shared, archived, linked, forked, workspace and automation-related trees. Unrecognized timestamps or an inconsistent database can block cleanup.

## Remove old sessions

**This action affects all local projects and is irreversible.** Back up your data first. Quit OpenCode and its service cleanly, then run the preview again from a separate terminal. If you need project-specific exceptions, stop here.

```sh
python3 -I -B scripts/cleanup.py --days 30 --apply
```

Check the counts and type the requested confirmation in that terminal. Redirected confirmation is rejected. The script checks each root again, calls the [official session deletion command](https://opencode.ai/docs/cli/commands/) in standalone mode and verifies each removal. If any check fails, it stops. Completed removals are not rolled back. Avoid opening OpenCode while the command runs because validation and deletion are separate operations.

## Reclaim unused database pages

Deleted rows can leave space available for SQLite to reuse. To return unused pages to the filesystem, first check `reusable_bytes` in the storage report. With a current backup, OpenCode closed and at least twice the database size available as free space, you can request a separate [SQLite VACUUM](https://sqlite.org/lang_vacuum.html).

```sh
python3 -I -B scripts/storage.py --compact
```

Compaction asks for its own confirmation. It checks database integrity and session counts. Never delete WAL or SHM files by hand.

## Optional OpenCode skill

From the repository root, install only the skill and scripts. This command stops if the destination already exists.

```sh
(
  set -eu
  dest="$HOME/.config/opencode/skills/opencode-cleanup"
  mkdir -p "$(dirname "$dest")"
  mkdir "$dest"
  cp SKILL.md "$dest/"
  cp -R scripts "$dest/"
)
```

Request `/opencode-cleanup` in OpenCode for a storage report or a preview. Run any confirmed changes yourself in a separate terminal with OpenCode closed.

## Test

```sh
python3 -B -m unittest discover -s scripts -p 'test_*.py'
```

The tests use temporary SQLite fixtures and a mock CLI. They do not read your OpenCode profile. Before expanding version support, verify the new schema and lifecycle behavior against the official CLI in a disposable profile.
