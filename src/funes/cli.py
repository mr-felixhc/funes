"""Command-line entry point.

``funes sync | stats | backup | restore | demo | search | recall | refs | mem | usage | schema | sql``
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from funes.archiver import (
    _V1_COLUMNS,
    DEFAULT_DB,
    DEFAULT_ROOTS,
    VERIFY_EVERY,
    ArchiveError,
    BackupError,
    PublishedNotSynced,
    _ro_uri,
    archive_state,
    backup,
    backup_pending,
    bad_backups,
    last_verified,
    legacy_backups,
    list_backups,
    open_archive,
    recall,
    refs_lookup,
    resolve_backup_dir,
    restore,
    search,
    search_memories,
    secure_archive_files,
    sync,
    sync_curated,
    usage,
    verify_backups,
    xdg_db,
)


def _db_path() -> Path:
    return Path(_env("FUNES_DB") or DEFAULT_DB)


def _env(name: str) -> str | None:
    """A FUNES_* setting; set but empty counts as unset (``Path("")`` is the cwd),
    which is also how install.sh treats it."""
    return os.environ.get(name) or None


def _live_paths() -> tuple[Path, ...]:
    """Every path the timer could be archiving into: ``FUNES_DB`` when set, else the
    XDG default as it is now and as it was when funes was imported."""
    if _env("FUNES_DB"):
        return (Path(_env("FUNES_DB")),)
    return tuple(dict.fromkeys((xdg_db(), DEFAULT_DB)))


def _sources() -> tuple[str, ...]:
    """The profiles ``sync`` reads: ``FUNES_SOURCES`` (comma-separated), else both.

    A profile left out is not read at all, transcripts or curated notes, so one
    archive per profile cannot pick up the other's files from a default path.
    """
    raw = _env("FUNES_SOURCES")
    if raw is None:
        return tuple(DEFAULT_ROOTS)
    parts = [part.strip(" \t") for part in raw.split(",")]  # spaces and tabs only, as install.sh
    names = tuple(dict.fromkeys(parts))
    if any(name not in DEFAULT_ROOTS for name in parts):  # an empty part too, as install.sh
        sys.exit(f"FUNES_SOURCES must list personal, work or both, comma-separated (got {raw!r})")
    return names


_ROOT_VARS = {"personal": "FUNES_PERSONAL_ROOT", "work": "FUNES_WORK_ROOT"}


def _roots() -> dict[str, Path]:
    """The projects root of each profile ``sync`` reads."""
    return {name: _root(name) for name in _sources()}


def _root(name: str) -> Path:
    return Path(_env(_ROOT_VARS[name]) or DEFAULT_ROOTS[name])


def _shared_decisions(roots: dict[str, Path]) -> frozenset[str]:
    """Profiles read here whose ``decisions/`` folder another profile's root shares.

    Decision notes are read from each root's parent (``decisions/`` sits next
    to ``projects/``). Two roots with one parent would read the same notes
    under both names, or the excluded profile's under the included one's, so
    that folder is not read for either, whether it exists now or appears later.
    """
    parents = {name: _root(name).parent.resolve() for name in DEFAULT_ROOTS}
    return frozenset(
        name for name in roots
        if any(other != name and parents[other] == parents[name] for other in parents)
    )


def _at_least_one(value: str) -> int:
    """argparse type: a whole number, 1 or more."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {number}")
    return number


def _backup_keep() -> int:
    raw = _env("FUNES_BACKUP_KEEP") or "3"
    if not re.fullmatch(r"[0-9]{1,6}", raw) or int(raw) < 1:  # ASCII digits: "²".isdigit() is True
        sys.exit(f"FUNES_BACKUP_KEEP must be a whole number of at least 1 (got {raw!r})")
    return int(raw)


def _active_source() -> str:
    """The source tier the current session runs under, from CLAUDE_CONFIG_DIR.

    ``~/.claude-work`` → ``work``; anything else (including unset) → ``personal``.
    """
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")
    return "work" if "work" in Path(cfg).name else "personal"


_UNKNOWN = "unknown"
_UNDATED = "undated"


def _tier_last_ts(db_path: Path, source: str) -> str | None:
    """Newest last_ts for a source tier, over the sessions queries can return.

    Quarantined copies (``_quarantine/...``) are left out, as every query leaves them out.

    None if the tier is empty, ``_UNDATED`` if it has sessions but no dates,
    ``_UNKNOWN`` if the archive cannot be read.
    """
    try:
        conn = open_archive(db_path)  # read-only: a lookup never creates or changes the archive
    except ValueError:
        return _UNKNOWN  # the query itself reports what is wrong with the archive
    try:
        count, last = conn.execute(
            "SELECT COUNT(*), MAX(last_ts) FROM sessions"
            " WHERE source = ? AND substr(id, 1, 12) != '_quarantine/'",
            (source,),
        ).fetchone()
    except sqlite3.Error:
        return _UNKNOWN
    finally:
        conn.close()
    if not count:
        return None
    return last or _UNDATED


def _resolve_source(requested: str | None, db_path: Path) -> str | None:
    """Validate a requested --source against the active profile.

    The filter is always honored: an explicit filter is never widened. When it does not match the active profile, warn with the requested
    tier's last data date, so an empty or thin result is not mistaken for
    "never happened" when that tier's archive is stale.
    """
    if requested is None:
        return None
    active = _active_source()
    if requested == active:
        return requested
    last = _tier_last_ts(db_path, requested)
    if last == _UNKNOWN:
        stale = "; its last data could not be read"
    elif last == _UNDATED:
        stale = "; its sessions carry no dates"
    else:
        stale = f"; its last data is from {last[:10]}" if last else "; it has no data yet"
    logging.getLogger("funes").warning(
        "active source is '%s', searching only '%s' as asked%s",
        active,
        requested,
        stale,
    )
    return requested


def _stats(db_path: Path) -> None:
    try:
        conn = _connect_ro(db_path)
    except ValueError as exc:
        sys.exit(str(exc))
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for source, sess, msgs, first, last in conn.execute(
            """
            SELECT s.source, COUNT(DISTINCT s.id), SUM(s.message_count),
                   MIN(s.first_ts), MAX(s.last_ts)
            FROM sessions s WHERE substr(s.id, 1, 12) != '_quarantine/' GROUP BY s.source
            """
        ):
            print(f"{source}: {sess} sessions, {msgs} messages ({first} → {last})")
        try:
            present, versions = conn.execute(
                """
                SELECT COUNT(*) FILTER (
                           WHERE status = 'present' AND version = (
                               SELECT MAX(version) FROM memories m2
                               WHERE m2.source = m.source AND m2.rel_path = m.rel_path)),
                       COUNT(*)
                FROM memories m
                """
            ).fetchone()
            if versions:
                print(f"curated: {present} present, {versions} total versions")
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc) or version >= 4:
                raise  # unreadable, or missing where its schema version has it: damage
            # pre-v4 db, no curated tier yet
        size_mb = db_path.stat().st_size / 1_048_576
        print(f"db: {db_path} ({size_mb:.1f} MB)")
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta"))
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc) or version >= 7:
                raise
            meta = {}  # pre-v7 db: the next sync adds it
    finally:
        conn.close()
    _backup_status(db_path, meta)


def _mount_point(path: Path) -> Path:
    path = path.resolve()
    while not os.path.ismount(path):
        path = path.parent
    return path


def _backup_status(db_path: Path, meta: dict[str, str]) -> None:
    """Print where backups go, how old the newest verified copy is, and whether one is pending."""
    backup_dir = resolve_backup_dir()
    same = _mount_point(backup_dir) == _mount_point(db_path)  # a missing dir: its nearest existing parent
    where = "same mount as the db: does not survive a disk failure" if same else "other mount"
    print(f"backups: {backup_dir} ({where})")
    try:
        _print_backup_copies(backup_dir, meta)
    except OSError as exc:  # opened but not listable (EIO on an external disk), or unreadable
        print(f"backup: status unknown, cannot read {backup_dir}: {exc.strerror or exc}")


def _print_backup_copies(backup_dir: Path, meta: dict[str, str]) -> None:
    try:
        names = os.listdir(backup_dir)  # list_backups would read an unreadable dir as empty
    except FileNotFoundError:
        names = []  # none made yet
    del names  # listed only to surface a directory that cannot be read
    db_id = meta.get("db_id")
    # strict: a manifest or copy that cannot be read is "unknown", not "no copy".
    copies = list_backups(backup_dir, db_id, strict=True) if db_id else []
    if not copies:
        print("backup: no verified copy of this archive yet")
    else:
        newest = copies[-1]
        taken = datetime.strptime(newest.stamp, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        hours = (datetime.now(timezone.utc) - taken).total_seconds() / 3600
        state = "up to date" if meta.get("state") in {c.state for c in copies} else "pending"
        print(f"backup: {newest.path.name}, {hours:.1f} h old, {len(copies)} kept, {state}")
        now = datetime.now(timezone.utc)
        for copy in reversed(copies):
            when = last_verified(copy.path, copy.sha256)
            if when is None:
                checked = "bytes not checked yet"
            elif when > now:
                checked = "bytes check stamped in the future; checked again next sync"
            else:
                checked = f"bytes checked {(now - when).total_seconds() / 3600:.1f} h ago"
            print(f"  {copy.path.name}  {copy.path.stat().st_size / 1_048_576:.0f} MB  {checked}")
    bad = bad_backups(backup_dir, db_id) if db_id else []
    if bad:
        print(
            f"backup: {len(bad)} copy(ies) failed verification and were set aside (manifest renamed to "
            f".ok.bad), never rotated; delete them once you have looked: {', '.join(p.name for p in bad)}"
        )
    legacy = legacy_backups(backup_dir)
    if legacy:
        size_gb = sum(p.stat().st_size for p in legacy) / 1_073_741_824
        print(f"backup: {len(legacy)} older file(s) from before verified backups ({size_gb:.1f} GB), never rotated")


def _search(args: argparse.Namespace) -> None:
    try:
        results = search(
            _db_path(), args.query, source=args.source, project=args.project, limit=args.limit
        )
    except ValueError as exc:
        sys.exit(str(exc))
    if not results:
        print("no matches")
        return
    for r in results:
        when = (r.last_ts or "?")[:10]
        kind = f" (subagent of {r.parent_session_id})" if r.is_subagent else ""
        print(f"[{r.source}] {r.project_slug}{kind}")
        print(f"  session: {r.session_id}  last: {when}  hits: {r.hits}")
        print(f"  cwd: {r.cwd or '?'}")
        print(f"  match: {(r.snippet or '').replace(chr(10), ' ')[:300]}")
        hint = _resume_hint(r.session_id, r.is_subagent, r.cwd, r.file_path)
        if hint:
            print(hint)
        print()


def _resume_hint(session_id: str, is_subagent: bool, cwd: str | None, file_path: str | None) -> str | None:
    """How to reopen a session in Claude Code, or why it cannot be."""
    if session_id.startswith("_quarantine/"):
        return "  (a copy funes kept of an earlier archived version; not a resumable session)"
    if is_subagent:
        return None
    gone = False
    if file_path:
        try:
            os.lstat(file_path)
        except (FileNotFoundError, NotADirectoryError):
            gone = True
        except OSError:  # unreadable (a permission, a stale mount): unknown, so offer the resume
            pass
    if gone:
        return "  (its transcript is gone from disk; only funes' copy remains: read it with recall, it cannot be resumed)"
    command = f"{_profile_prefix(file_path)}claude --resume {shlex.quote(session_id)}"
    if not cwd:
        return f"  resume: {command}"
    return f"  resume: cd {shlex.quote(cwd)} && {command}"


def _uv_run() -> str:
    """``uv run funes`` that works from any directory: with this checkout's path when there is one."""
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / "pyproject.toml").is_file():
        return f"uv run --project {shlex.quote(str(checkout))} funes"
    return "uv run funes"


def _profile_prefix(file_path: str | None) -> str:
    """Select the Claude Code profile the transcript lives in, whatever the caller's shell has.

    A transcript sits at ``<config dir>/projects/<project>/<id>.jsonl``. The
    default ``~/.claude`` is selected by unsetting ``CLAUDE_CONFIG_DIR``: setting
    it to that path moves Claude Code's global config file to another place.
    """
    if not file_path:
        return ""
    path = Path(file_path)
    if path.parent.parent.name != "projects":
        return ""
    config = path.parent.parent.parent
    if config == Path.home() / ".claude":
        return "env -u CLAUDE_CONFIG_DIR "
    return f"CLAUDE_CONFIG_DIR={shlex.quote(str(config))} "


def _mem(args: argparse.Namespace) -> None:
    try:
        results = search_memories(
            _db_path(),
            args.query,
            source=args.source,
            kind=args.kind,
            history=args.history,
            limit=args.limit,
        )
    except ValueError as exc:
        sys.exit(str(exc))
    if not results:
        print("no matches")
        return
    for r in results:
        typ = f" [{r.mem_type}]" if r.mem_type else ""
        when = f" {r.captured_at[:10]}" if args.history and r.captured_at else ""
        state = "" if not args.history else (" current" if r.current else " superseded or deleted")
        print(f"[{r.source}] {r.kind}/{r.scope or '?'} v{r.version}{typ}{when}{state}")
        if args.history and r.rel_path:
            print(f"  file: {r.rel_path}")
        head = " — ".join(p for p in (r.name, r.description) if p)
        if head:
            print(f"  {head}")
        print(f"  match: {(r.snippet or '').replace(chr(10), ' ')[:300]}")
        print()


def _clip(text: str, max_chars: int) -> str:
    """Whole text when max_chars is 0 or it fits; else the head plus a visible marker."""
    if not max_chars or len(text) <= max_chars:
        return text
    return f"{text[:max_chars]} [... {len(text) - max_chars} more chars; --max-chars 0 for whole messages]"


def _recall(args: argparse.Namespace) -> None:
    try:
        results = recall(
            _db_path(),
            args.query,
            source=args.source,
            project=args.project,
            session=args.session,
            sessions=args.sessions,
            per_session=args.k,
        )
    except ValueError as exc:
        sys.exit(str(exc))
    if not results:
        print("no matches")
        return
    for r in results:
        when = (r.last_ts or "?")[:10]
        kind = f" (subagent of {r.parent_session_id})" if r.is_subagent else ""
        print(f"[{r.source}] {r.project_slug}{kind}  {when}  hits: {r.total_hits}")
        print(f"  session: {r.session_id}")
        for m in r.messages:
            text = (m.text or "").replace("\n", " ")
            print(f"  · seq {m.seq} [{m.role}] {_clip(text, args.max_chars)}")
        hint = _resume_hint(r.session_id, r.is_subagent, r.cwd, r.file_path)
        if hint:
            print(hint)
        print()


def _refs(args: argparse.Namespace) -> None:
    try:
        results = refs_lookup(_db_path(), args.target, source=args.source, limit=args.limit)
    except ValueError as exc:
        sys.exit(str(exc))
    if not results:
        print("no sessions mention that issue/PR")
        return
    for r in results:
        when = (r.last_ts or "?")[:10]
        kind = f" (subagent of {r.parent_session_id})" if r.is_subagent else ""
        print(f"[{r.source}] {r.project_slug}{kind}")
        print(f"  session: {r.session_id}  last: {when}  mentions: {r.mentions}")
        print(f"  cwd: {r.cwd or '?'}")
        hint = _resume_hint(r.session_id, r.is_subagent, r.cwd, r.file_path)
        if hint:
            print(hint)
        print()


def _human(n: float) -> str:
    """Compact token count: 1234 -> 1.2k, 5_000_000_000 -> 5.0B."""
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return str(int(n))


def _usage(args: argparse.Namespace) -> None:
    try:
        rows = usage(
            _db_path(), by=args.by, since=args.since, until=args.until, source=args.source,
            project=args.project, subagents=args.subagents, limit=args.limit,
        )
    except ValueError as exc:
        sys.exit(str(exc))
    if args.json:
        print(json.dumps([
            {**dataclasses.asdict(r), "hit_rate": round(r.hit_rate, 4),
             "avg_context": round(r.avg_context), "share_ge_400k": round(r.share_ge_400k, 4)}
            for r in rows
        ], indent=2))
        return
    if not rows:
        print("no usage in that range")
        return
    width = max(40, *(len(r.key) for r in rows))  # cut keys merged look-alike projects
    print(f"{args.by:<{width}} {'calls':>7} {'output':>8} {'cache_rd':>9} {'cache_wr':>9} {'input':>8} {'hit':>6} {'avg_ctx':>8} {'>=400k':>7}")
    for r in rows:
        print(
            f"{r.key:<{width}} {r.calls:>7} {_human(r.output):>8} {_human(r.cache_read):>9} "
            f"{_human(r.cache_write):>9} {_human(r.input):>8} {r.hit_rate:>6.1%} "
            f"{_human(r.avg_context):>8} {r.share_ge_400k:>7.1%}"
        )
    print("(each API response counted once; tokens, not billing)")


_SELECT_ONLY = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """Open the archive read-only. The URI flag is the real lock, not a promise.

    Looser than ``open_archive`` on purpose (``stats``, ``schema`` and ``sql``
    still read an archive at an older schema), but it must be a funes archive:
    another SQLite file would be described as if it were one.
    """
    db_path = Path(db_path)
    # os.stat, not Path.exists(): since Python 3.14 that hides a permission error as "missing".
    try:
        mode = os.stat(db_path).st_mode
    except FileNotFoundError:
        raise ValueError(f"no archive at {db_path}; run `funes sync` first") from None
    except OSError as exc:
        raise ValueError(f"cannot open {db_path}: {exc.strerror or exc}") from None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{db_path} is not a file, so not an archive; check FUNES_DB")
    try:
        secure_archive_files(db_path.resolve())  # before SQLite can create a readable -wal/-shm
    except OSError as exc:
        raise ValueError(f"cannot open {db_path}: {exc.strerror or exc}") from None
    conn = sqlite3.connect(_ro_uri(db_path), uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise ValueError(f"{db_path} is not a readable funes archive ({exc}); check FUNES_DB") from None
    for table, wanted in _V1_COLUMNS.items():  # every funes schema has had these
        have = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}
        if table not in tables or not wanted <= have:
            conn.close()
            raise ValueError(f"{db_path} is not a funes archive; check FUNES_DB")
    return conn


def run_sql(db_path: Path, query: str) -> tuple[list[str], list[tuple]]:
    """Run one read-only query. Returns (column names, rows).

    Two independent guards: this string check gives a clear error for the
    obvious cases, and the read-only connection stops anything that slips past
    it (a write reaching sqlite raises OperationalError: readonly database).
    """
    if not _SELECT_ONLY.match(query):
        raise ValueError("only SELECT queries are allowed (or WITH ... SELECT)")
    conn = _connect_ro(db_path)
    try:
        cur = conn.execute(query)
        columns = [d[0] for d in cur.description or []]
        return columns, cur.fetchall()
    finally:
        conn.close()


def schema_text(db_path: Path) -> str:
    """Tables, real column names, and examples that run against this schema."""
    conn = _connect_ro(db_path)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts_%' ORDER BY name"
            )
        ]
        lines = [f"funes DB: {db_path}", ""]
        for t in tables:
            cols = [
                f"{name} {typ}".strip()
                for name, typ in conn.execute(
                    "SELECT name, type FROM pragma_table_info(?) ORDER BY cid", (t,)
                )
            ]
            lines.append(f"{t}({', '.join(cols)})")
    finally:
        conn.close()

    lines += [
        "",
        "Examples (SELECT only; the connection is read-only):",
        '  funes sql "SELECT source, COUNT(*) FROM sessions GROUP BY source"',
        '  funes sql "SELECT project_slug, COUNT(*) AS n FROM sessions '
        'GROUP BY project_slug ORDER BY n DESC LIMIT 10"',
        '  funes sql "SELECT seq, role, substr(text,1,200) FROM messages '
        "WHERE session_id LIKE 'abc%' ORDER BY seq\"",
    ]
    return "\n".join(lines)


def _sql(args: argparse.Namespace) -> None:
    try:
        columns, rows = run_sql(_db_path(), args.query)
    except ValueError as exc:
        sys.exit(str(exc))
    except sqlite3.Error as exc:
        sys.exit(f"sqlite: {exc}")
    if args.json:
        print(json.dumps([dict(zip(columns, r)) for r in rows], ensure_ascii=False, default=str))
        return
    print("\t".join(columns))
    for row in rows:
        print("\t".join("" if v is None else str(v) for v in row))
    sys.stdout.flush()
    print(f"-- {len(rows)} row(s)", file=sys.stderr)


_QUERIES = {"search": _search, "recall": _recall, "usage": _usage, "refs": _refs, "mem": _mem}


def _demo(keep: bool) -> None:
    from funes import demo

    workdir = Path(tempfile.mkdtemp(prefix="funes-demo-"))
    try:
        demo.run(workdir)
    except demo.DemoError as exc:
        sys.exit(str(exc))
    finally:
        if keep:
            print(f"(kept {workdir})")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def main() -> None:
    """Entry point. Output piped into ``head`` and cut short ends quietly."""
    try:
        try:
            _main()
        finally:
            sys.stdout.flush()  # also on SystemExit (argparse's --help), inside the handler below
    except BrokenPipeError:
        # Python would print a second traceback flushing stdout at exit; point it at /dev/null.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)


def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="funes", description=__doc__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("sync", help="ingest new/changed transcripts, then back up if anything is pending")
    sub.add_parser("stats", help="per-source summary and backup status")
    p_backup = sub.add_parser("backup", help="snapshot the DB now")
    p_backup.add_argument(
        "--verify-existing",
        action="store_true",
        help="instead, hash every published copy again and set aside any that no longer matches its manifest",
    )
    p_restore = sub.add_parser(
        "restore", help="restore a verified backup copy into a new directory (never the live archive)"
    )
    p_restore.add_argument("copy", type=Path, help="funes-<db_id>-<stamp>-g<n>.db.gz, next to its .ok manifest")
    p_restore.add_argument("dest", type=Path, help="directory to restore into; gets dest/funes.db")
    p_demo = sub.add_parser("demo", help="two-minute recovery demo on synthetic data, in a temp directory")
    p_demo.add_argument("--keep", action="store_true", help="leave the demo directory in place")
    p_search = sub.add_parser("search", help="full-text search across all sessions")
    p_search.add_argument("query", help="FTS5 query (AND/OR/NOT, \"phrase\", prefix*)")
    p_search.add_argument("--source", choices=["personal", "work"])
    p_search.add_argument("--project", help="substring of the project slug")
    p_search.add_argument("--limit", type=int, default=10)
    p_recall = sub.add_parser(
        "recall", help="deep recall: top-K relevant messages per session, not one snippet"
    )
    p_recall.add_argument("query", help="FTS5 query (AND/OR/NOT, \"phrase\", prefix*)")
    p_recall.add_argument("--source", choices=["personal", "work"])
    p_recall.add_argument("--project", help="substring of the project slug")
    p_recall.add_argument("--session", help="drill into one session (id prefix)")
    p_recall.add_argument("--sessions", type=_at_least_one, default=3, help="how many top sessions")
    p_recall.add_argument("--k", type=_at_least_one, default=8, help="messages per session")
    p_recall.add_argument("--max-chars", type=int, default=1200, help="per message; 0 = whole message")
    p_refs = sub.add_parser("refs", help="sessions mentioning a GitHub issue/PR")
    p_refs.add_argument("target", help="GitHub issue/PR URL or owner/repo#N")
    p_refs.add_argument("--source", choices=["personal", "work"])
    p_refs.add_argument("--limit", type=int, default=10)
    p_mem = sub.add_parser("mem", help="search the curated tier (memories + decisions)")
    p_mem.add_argument("query", help="FTS5 query (AND/OR/NOT, \"phrase\", prefix*)")
    p_mem.add_argument("--source", choices=["personal", "work"])
    p_mem.add_argument("--kind", choices=["memory", "decision", "checkpoint"])
    p_mem.add_argument("--history", action="store_true", help="include superseded/deleted versions")
    p_mem.add_argument("--limit", type=int, default=10)
    p_usage = sub.add_parser("usage", help="token ledger, each API response counted once")
    p_usage.add_argument("--by", default="month", choices=["day", "month", "source", "project", "model", "session"])
    p_usage.add_argument("--since", help="ISO date, inclusive (e.g. 2026-09-01)")
    p_usage.add_argument("--until", help="ISO date, exclusive")
    p_usage.add_argument("--source", choices=["personal", "work"])
    p_usage.add_argument("--project", help="substring of the project slug")
    p_usage.add_argument("--subagents", default="include", choices=["include", "exclude", "only"])
    p_usage.add_argument("--limit", type=int)
    p_usage.add_argument("--json", action="store_true")
    sub.add_parser("schema", help="tables, real column names and runnable examples")
    p_sql = sub.add_parser("sql", help="run a read-only SELECT against the archive")
    p_sql.add_argument("query", help="SELECT ... (or WITH ... SELECT)")
    p_sql.add_argument("--json", action="store_true", help="emit JSON objects instead of TSV")
    args = parser.parse_args()

    if args.command is None:
        parser.print_help()  # someone exploring the tool; the timer runs `funes sync` by name
        sys.exit(2)
    command = args.command
    if command in {"search", "recall", "refs", "mem", "usage"}:
        args.source = _resolve_source(args.source, _db_path())
    if command in {"sync", "backup"}:
        _backup_keep()  # a bad value fails before any work, not after the ingest
    if command == "sync":
        roots = _roots()
        for root, path in roots.items():
            name = _ROOT_VARS[root]
            if _env(name) and not path.is_dir():
                # A default root may be missing (no second profile); one you named is a typo or a mount.
                logging.getLogger("funes").warning(
                    "%s=%s does not exist; nothing is archived from it", name, _env(name)
                )
        try:
            stats = sync(_db_path(), roots)
            shared = _shared_decisions(roots)
            for name in sorted(shared):
                logging.getLogger("funes").warning(
                    "%s shares its parent folder with another profile's root: its decisions/ is not read",
                    _ROOT_VARS[name],
                )
            curated = sync_curated(_db_path(), roots, skip_decisions=shared)
        except ArchiveError as exc:
            sys.exit(str(exc))
        log = logging.getLogger("funes")
        log.info(
            "ingested %d files, %d curated versions, %d tombstones",
            stats.ingested, curated.versioned, curated.deleted,
        )
        # Decided from the archive and the backup directory, not from this run's
        # changes: a backup that failed or never ran stays pending until one succeeds.
        backup_dir = resolve_backup_dir()
        try:
            # First, so a copy set aside here is replaced by this same run.
            checked = verify_backups(backup_dir, archive_state(_db_path()).db_id, due_after=VERIFY_EVERY)
            if backup_pending(_db_path(), backup_dir):
                backup(_db_path(), backup_dir, keep=_backup_keep(), protect=checked.unreadable)
            else:
                log.info("newest backup already holds every change, skipping")
        except (BackupError, OSError) as exc:
            log.error("backup failed, earlier copies kept: %s", exc)
            sys.exit(1)
        if checked.bad or checked.unreadable:
            log.error(
                "%d backup copy(ies) failed verification and %d could not be read; see `funes stats`",
                len(checked.bad), len(checked.unreadable),
            )
            sys.exit(1)
        failed = False
        if stats.failed_files:
            log.error("%d file(s) could not be ingested; the rest were archived", stats.failed_files)
            failed = True
        if curated.failed:
            log.error("%d curated note(s) or folder(s) could not be read; the rest were archived", curated.failed)
            failed = True
        if failed:
            sys.exit(1)
    elif command == "backup" and args.verify_existing:
        try:
            checked = verify_backups(resolve_backup_dir(), archive_state(_db_path()).db_id)
        except (BackupError, OSError) as exc:
            logging.getLogger("funes").error("verification failed: %s", exc)
            sys.exit(1)
        if not (checked.matched or checked.bad or checked.unreadable):
            print("no published copy of this archive to verify")
        for path in checked.matched:
            print(f"ok: {path.name}")
        for path in checked.bad:
            print(
                f"BAD: {path.name} no longer matches its manifest; set aside. The next sync makes a new copy "
                "unless another one already holds the archive's current state"
            )
        for path in checked.unreadable:
            print(f"UNREADABLE: {path.name} (left as it is)")
        if checked.bad or checked.unreadable:
            sys.exit(1)
    elif command == "backup":
        try:
            backup(_db_path(), keep=_backup_keep())
        except (BackupError, OSError) as exc:
            logging.getLogger("funes").error("backup failed, earlier copies kept: %s", exc)
            sys.exit(1)
    elif command == "restore":
        try:
            target = restore(args.copy, args.dest, live_db=_live_paths())
        except PublishedNotSynced as exc:
            logging.getLogger("funes").error(
                "%s was written and verified, but its directory could not be synced (%s); "
                "check it with FUNES_DB=%s %s stats before restoring again",
                exc.target, exc.reason, shlex.quote(str(exc.target)), _uv_run(),
            )
            sys.exit(1)
        except (BackupError, OSError) as exc:
            logging.getLogger("funes").error("restore failed: %s", exc)
            sys.exit(1)
        quoted = shlex.quote(str(target))
        print(f"restored and verified: {target}")
        print(f"The archive at {_db_path()} was not touched. To switch to this copy (README, Restore):")
        print("  1. stop writers:  systemctl --user stop funes.timer funes.service")
        print(f"  2. check it:      FUNES_DB={quoted} {_uv_run()} stats")
        print("  3. move the archive the timer uses (its unit's FUNES_DB, else the default path) and its")
        print("     -wal/-shm aside together")
        print("  4. move the copy to that path (a FUNES_DB in your shell does not reach the systemd unit),")
        print(f"     check it there with FUNES_DB=<that path> {_uv_run()} stats, then start the timer")
        print("  Keep the old archive and its -wal/-shm: what was archived after this copy, from transcripts")
        print("  gone since, exists only there. Delete them only once a comparison shows nothing you need")
        print("  is missing, or you accept the loss.")
    elif command == "demo":
        _demo(args.keep)
    elif command in _QUERIES:
        try:
            _QUERIES[command](args)
        except sqlite3.DatabaseError as exc:  # opened and checked, then failed to read: damage
            sys.exit(f"the archive could not be read: {exc}")
    elif command == "schema":
        try:
            print(schema_text(_db_path()))
        except ValueError as exc:
            sys.exit(str(exc))
        except sqlite3.DatabaseError as exc:
            sys.exit(f"the archive could not be read: {exc}")
    elif command == "sql":
        _sql(args)
    else:
        try:
            _stats(_db_path())
        except sqlite3.DatabaseError as exc:
            sys.exit(f"the archive could not be read: {exc}")


if __name__ == "__main__":
    main()
