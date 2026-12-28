"""Funes, el memorioso: archives Claude Code session transcripts into SQLite.

Claude Code prunes ``~/.claude/projects/**/*.jsonl`` after ~30 days. Funes
sweeps ``~/.claude`` (and a second profile such as ``~/.claude-work``, when
there is one) on a timer and keeps every line
in a local SQLite database: a corpus that never forgets, searchable now and
ready for whatever is built on top of it later.

Rows for files that disappear from disk are kept on purpose — surviving the
cleanup is the whole point.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import gzip
import hashlib
import json
import logging
import os
import re
import shlex
import sqlite3
import stat
import sys
import tempfile
import uuid
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO

log = logging.getLogger("funes")

def default_db() -> Path:
    """The archive used when ``FUNES_DB`` is not set:
    ``$XDG_DATA_HOME/funes/funes.db`` (``~/.local/share/funes/funes.db``)."""
    return xdg_db()


def xdg_db() -> Path:
    """``$XDG_DATA_HOME/funes/funes.db``, with the XDG default when the variable is unset."""
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / "funes" / "funes.db"


DEFAULT_DB = default_db()
FALLBACK_BACKUP_DIR = Path.home() / "backups" / "funes"
DEFAULT_ROOTS = {
    "personal": Path.home() / ".claude" / "projects",
    "work": Path.home() / ".claude-work" / "projects",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id                 TEXT NOT NULL,
    source             TEXT NOT NULL,
    project_slug       TEXT NOT NULL,
    cwd                TEXT,
    git_branch         TEXT,
    file_path          TEXT NOT NULL UNIQUE,
    is_subagent        INTEGER NOT NULL DEFAULT 0,
    parent_session_id  TEXT,
    file_mtime         REAL NOT NULL,
    file_size          INTEGER NOT NULL,
    first_ts           TEXT,
    last_ts            TEXT,
    message_count      INTEGER NOT NULL,
    ingested_at        TEXT NOT NULL,
    committed_offset   INTEGER,
    file_stamp         TEXT,
    PRIMARY KEY (id, source)
);

CREATE TABLE IF NOT EXISTS messages (
    session_id  TEXT NOT NULL,
    source      TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    uuid        TEXT,
    parent_uuid TEXT,
    type        TEXT,
    role        TEXT,
    timestamp   TEXT,
    text        TEXT,
    raw         TEXT NOT NULL,
    PRIMARY KEY (session_id, source, seq)
);

CREATE INDEX IF NOT EXISTS idx_messages_type ON messages (type);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions (source, project_slug);

CREATE TABLE IF NOT EXISTS refs (
    session_id TEXT NOT NULL,
    source     TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    repo       TEXT NOT NULL,
    kind       TEXT NOT NULL,
    number     INTEGER NOT NULL,
    PRIMARY KEY (session_id, source, seq, repo, kind, number)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_refs_target ON refs (repo, number);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, content='messages', content_rowid='rowid', tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts (rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, text)
    VALUES ('delete', old.rowid, old.text);
END;

-- Curated knowledge tier: hand-authored memories + decision ADRs. Unlike
-- transcripts these MUTATE and get DELETED, so we keep one row per *version*
-- (monotonic per file) plus a tombstone row when a file disappears. That
-- history — what was believed, when it changed, what was deleted — is the
-- whole reason to archive an already-on-disk file.
CREATE TABLE IF NOT EXISTS memories (
    source        TEXT NOT NULL,        -- personal | work
    rel_path      TEXT NOT NULL,        -- stable file id, relative to the source base
    version       INTEGER NOT NULL,     -- monotonic per (source, rel_path)
    kind          TEXT NOT NULL,        -- memory | checkpoint | decision
    scope         TEXT,                 -- project_slug (memory) | topic (decision)
    name          TEXT,                 -- frontmatter name, else file stem
    mem_type      TEXT,                 -- frontmatter type (user/feedback/project/reference)
    description   TEXT,
    content_hash  TEXT,                 -- NULL on a tombstone
    content       TEXT,                 -- NULL on a tombstone
    status        TEXT NOT NULL,        -- present | deleted
    file_mtime    REAL,
    captured_at   TEXT NOT NULL,
    PRIMARY KEY (source, rel_path, version)
);

CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories (kind, status);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    name, description, content, content='memories', content_rowid='rowid',
    tokenize='unicode61'
);

-- Rows are insert-only (a change is a new version), so an insert trigger alone
-- keeps the index complete.
CREATE TRIGGER IF NOT EXISTS memories_fts_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts (rowid, name, description, content)
    VALUES (new.rowid, new.name, new.description, new.content);
END;

-- Transcript lines that could not be archived as messages: not JSON, or JSON
-- that is not an object. Kept verbatim (bytes) with where they were and why,
-- so nothing a transcript held is lost silently. Each one still takes a seq,
-- the same in both ingest paths, so later messages keep stable numbers.
CREATE TABLE IF NOT EXISTS rejected_lines (
    session_id  TEXT NOT NULL,
    source      TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    byte_offset INTEGER NOT NULL,   -- where the line starts in the source file
    reason      TEXT NOT NULL,      -- invalid-json | not-an-object
    raw         BLOB NOT NULL,
    captured_at TEXT NOT NULL,
    PRIMARY KEY (session_id, source, seq)
);

-- Archive identity and change tracking for backups. db_id tells this
-- archive's backups apart from any other archive's in the same directory.
-- Every committed change, in its own transaction, bumps generation (a
-- counter, for people) and draws a new random state (what backups compare:
-- after a restore the counter can repeat, the state cannot). Every write to
-- messages also writes its sessions row in the same transaction, so the
-- triggers sit on sessions and memories (once per file) rather than on
-- messages (once per line).
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS sessions_gen_ai AFTER INSERT ON sessions BEGIN
    UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1
        ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state');
END;
CREATE TRIGGER IF NOT EXISTS sessions_gen_au AFTER UPDATE ON sessions BEGIN
    UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1
        ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state');
END;
CREATE TRIGGER IF NOT EXISTS sessions_gen_ad AFTER DELETE ON sessions BEGIN
    UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1
        ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state');
END;
CREATE TRIGGER IF NOT EXISTS memories_gen_ai AFTER INSERT ON memories BEGIN
    UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1
        ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state');
END;
CREATE TRIGGER IF NOT EXISTS memories_gen_au AFTER UPDATE ON memories BEGIN
    UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1
        ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state');
END;
CREATE TRIGGER IF NOT EXISTS memories_gen_ad AFTER DELETE ON memories BEGIN
    UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1
        ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state');
END;
"""

_SCHEMA_VERSION = 10  # v2: messages FTS; v3: refs; v4: curated memories; v5: drop harness injections from the index; v6: committed_offset; v7: meta (db_id, generation); v8: one session id per file path; v9: rejected_lines; v10: sessions.file_stamp

# GitHub issue/PR references. FTS5 shreds `#10` and `issues/10`, so these are
# extracted into the structured `refs` table at ingest time instead.
# URLs are found per token (a run without spaces, brackets or quotes). A GitHub
# URL starts either right after a scheme anywhere in the token (``key=https://...``)
# or, without one, at the token's start: a bare github.com inside another URL
# (``example.org/?q=github.com/...``) is not one. Its host is checked whole (any
# case, an optional port). Numbers are capped at 19 digits before int() and at
# SQLite's integer range after: a longer run of digits is no GitHub ref, and
# binding it would fail the whole file.
_REF_TOKEN_RE = re.compile(r"[^\s<>()\[\]{}\"'`]+")
_REF_SCHEME_RE = re.compile(r"(?i)https?://")
_REF_URL_RE = re.compile(
    r"(?P<host>[A-Za-z0-9.-]+)(?::\d{1,5})?/"
    r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?P<kind>issues|pull)/(?P<num>\d{1,19})(?!\w)"
)
# Shorthand stands on its own: a whole whitespace-separated token, once the
# punctuation around it is taken off, is owner/repo#N. Never part of a URL, a
# key=value or a file name (example.org/?q=(acme/shop#7), acme/shop#7.zip).
_REF_SHORT_RE = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,19})")
_REF_OPENERS = "([{<\"'`*_~"
_REF_CLOSERS = ")]}>\"'`*_~.,;:!?"
_REF_HOSTS = {"github.com", "www.github.com"}
_REF_MAX = 2**63 - 1


def _url_refs(text: str):
    """``(repo, kind, number)`` for each GitHub issue/PR URL in ``text``."""
    for token in _REF_TOKEN_RE.findall(text):
        starts = [m.end() for m in _REF_SCHEME_RE.finditer(token)]
        if not _REF_SCHEME_RE.match(token):
            starts.insert(0, 0)  # a bare github.com counts only at the token's start
        for start in starts:
            m = _REF_URL_RE.match(token, start)
            if not m:
                continue
            number = int(m["num"])
            if m["host"].lower() in _REF_HOSTS and number <= _REF_MAX:
                yield m["repo"].lower(), m["kind"], number


def _short_refs(text: str):
    """``(repo, number)`` for each ``owner/repo#N`` in ``text``."""
    for token in text.split():
        m = _REF_SHORT_RE.fullmatch(token.lstrip(_REF_OPENERS).rstrip(_REF_CLOSERS))
        if not m:
            continue
        number = int(m[2])
        if number <= _REF_MAX:
            yield m[1].lower(), number


def extract_refs(text: str) -> set[tuple[str, str, int]]:
    """Return ``{(repo, kind, number)}`` for every GitHub ref in ``text``.

    Two shapes: full URLs (kind ``issues``/``pull``) and ``owner/repo#N``
    shorthand (kind ``shorthand`` — issue vs PR is unknowable at parse time).
    Bare ``#N`` has no repo to attribute it to and is ignored. Repos are
    lowercased; GitHub treats them case-insensitively.
    """
    refs = set(_url_refs(text))
    refs |= {(repo, "shorthand", number) for repo, number in _short_refs(text)}
    return refs


# Bump when extract_refs changes what it accepts: connect() then rebuilds the
# refs of archives made under the old rule, whose transcripts may be gone.
_REFS_RULE = "2"


def _rebuild_refs(conn: sqlite3.Connection) -> None:
    """Recompute ``refs`` from archived text under the current rule, once per rule.

    Rows the old rule accepted and this one does not (or the other way round)
    are replaced in the same transaction; a change moves the archive to a new
    state, so it counts as pending until a backup holds it.
    """
    before = set(conn.execute("SELECT session_id, source, seq, repo, kind, number FROM refs"))
    after = set(_ref_rows(conn))
    if before != after:
        log.info("rebuilding refs under the current rule (%d rows before, %d after)", len(before), len(after))
        conn.execute("DELETE FROM refs")
        conn.executemany("INSERT INTO refs VALUES (?, ?, ?, ?, ?, ?)", sorted(after))
        conn.execute(
            "UPDATE meta SET value = CASE key WHEN 'generation' THEN CAST(value AS INTEGER) + 1 "
            "ELSE lower(hex(randomblob(8))) END WHERE key IN ('generation', 'state')"
        )
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('refs_rule', ?)", (_REFS_RULE,))


def _ref_rows(conn: sqlite3.Connection):
    """Every refs row the archived messages yield under the current rule.

    Candidates are picked in Python, on the same whole string ingest reads: a
    SQL ``LIKE`` stops at an embedded NUL and would miss refs after one.
    """
    cursor = conn.execute("SELECT session_id, source, seq, text FROM messages WHERE text IS NOT NULL")
    for session_id, source, seq, text in cursor:
        if "#" not in text and "github.com" not in text.lower():
            continue
        for repo, kind, number in extract_refs(text):
            yield (session_id, source, seq, repo, kind, number)


def _backfill_refs(conn: sqlite3.Connection) -> None:
    conn.executemany("INSERT OR IGNORE INTO refs VALUES (?, ?, ?, ?, ?, ?)", list(_ref_rows(conn)))


@dataclass
class SyncStats:
    scanned: int = 0
    ingested: int = 0
    unchanged: int = 0
    messages: int = 0
    bad_lines: int = 0
    failed_files: int = 0


# Columns every funes archive has had since its first schema: what tells an
# older archive (to migrate) from another program's database (to leave alone).
_V1_COLUMNS = {
    "sessions": {"id", "source", "project_slug", "file_path", "file_mtime", "file_size", "message_count"},
    "messages": {"session_id", "source", "seq", "text", "raw"},
}


def _check_writable_archive(conn: sqlite3.Connection, db_path: Path) -> set[str]:
    """Raise ArchiveError unless ``conn`` is empty or a funes archive this version can migrate.

    Runs before the writer changes anything, so a database that is not a funes
    archive, or one written by a newer funes, is never touched. Returns the
    tables it holds.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > _SCHEMA_VERSION:
        raise ArchiveError(
            f"{db_path} is at schema v{version}, newer than this funes (v{_SCHEMA_VERSION}); update funes"
        )
    objects = conn.execute("SELECT type, name FROM sqlite_master").fetchall()
    if not objects and version == 0:
        return set()  # a new, empty file: the writer creates the archive in it
    for table, wanted in _V1_COLUMNS.items():
        have = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        if not wanted <= have:
            raise ArchiveError(f"{db_path} is not a funes archive; refusing to change it (check FUNES_DB)")
    return {name for kind, name in objects if kind == "table"}


def _index_ddl(index: str) -> str:
    """The CREATE statement for one FTS index, as _SCHEMA writes it."""
    match = re.search(
        rf"CREATE VIRTUAL TABLE IF NOT EXISTS {index} USING fts5\(.*?\);", _SCHEMA, re.DOTALL
    )
    assert match, index
    return match.group(0)


def _fill_index(conn: sqlite3.Connection, index: str) -> None:
    """Refill an external-content FTS index from its table."""
    conn.execute(f"INSERT INTO {index} ({index}) VALUES ('rebuild')")


def _restore_index(conn: sqlite3.Connection, index: str) -> None:
    """Create and fill a missing FTS index atomically: both happen, or neither."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_index_ddl(index))
        _fill_index(conn, index)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _private_dir(path: Path) -> None:
    """Create ``path`` and any missing parent, each 0700.

    An existing directory keeps its mode: it may be shared on purpose.
    """
    missing = [p for p in (path, *path.parents) if not p.exists()]
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def _make_private(db_path: Path) -> None:
    """Make the archive file and any SQLite sidecar of it 0600.

    Runs before the writer enables WAL, so the ``-wal`` and ``-shm`` files
    SQLite creates afterwards (with the main file's mode) are private from the
    start. Transcripts carry command output and file contents.
    """
    for path in (db_path, *(Path(f"{db_path}{s}") for s in _SIDECARS)):
        try:
            os.chmod(path, 0o600)
        except FileNotFoundError:
            pass


_SIDECARS = ("-wal", "-shm", "-journal")


def _wal_mode(db_path: Path) -> bool:
    """Whether the SQLite header marks the file as WAL mode (format versions 2)."""
    try:
        with open(db_path, "rb") as f:
            header = f.read(20)
    except OSError:
        return False
    return header[:16] == b"SQLite format 3\x00" and header[18:20] == b"\x02\x02"


def secure_archive_files(db_path: Path) -> None:
    """Make an existing funes archive and its sidecars 0600 before SQLite opens it.

    SQLite gives the ``-wal`` and ``-shm`` files it creates the main file's
    mode, whatever the umask, and it creates them on the first read. So a
    0644 archive (restored by hand, copied) must be fixed before any normal
    connection. Whether the file is a funes archive is read through an
    ``immutable`` connection, which creates no sidecar; a file that is not
    one keeps its mode.

    Raises ArchiveError when the files are not private and the main file alone
    does not show what they are: a schema still in an uncheckpointed ``-wal``
    can only be read by opening that WAL, which is what must not happen first.
    """
    paths = [db_path, *(Path(f"{db_path}{s}") for s in _SIDECARS)]
    try:
        if all(stat.S_IMODE(os.stat(p).st_mode) & 0o077 == 0 for p in paths if p.exists()):
            return
        probe = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except (OSError, sqlite3.Error):
        return  # missing or unreadable: the caller's own open reports it
    try:
        funes = all(
            wanted <= {r[1] for r in probe.execute(f'PRAGMA table_info("{table}")')}
            for table, wanted in _V1_COLUMNS.items()
        )
    except sqlite3.Error:
        funes = False
    finally:
        probe.close()
    if funes:
        _make_private(db_path)
        return
    if _wal_mode(db_path):
        # Opening it would create (or read) a WAL with this mode, and its
        # schema may live only there: what it is cannot be told safely.
        unsafe = [str(p) for p in paths if p.exists() and stat.S_IMODE(os.stat(p).st_mode) & 0o077]
        raise ArchiveError(
            f"{db_path} has files other users can read ({', '.join(unsafe)}) and its schema cannot be "
            f"read without opening its WAL; if it is a funes archive, run `chmod 600` on them and retry"
        )


def connect(db_path: Path) -> sqlite3.Connection:
    # SQLite follows a link to its target and names the sidecars after it.
    db_path = Path(os.path.realpath(db_path))
    _private_dir(db_path.parent)
    try:  # a new archive is born private, never 0644 for a moment
        os.close(os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        secure_archive_files(db_path)
    conn = sqlite3.connect(db_path)
    try:
        before = _check_writable_archive(conn, db_path)
        _make_private(db_path)  # only once it is known to be a funes archive
    except BaseException:
        conn.close()
        raise
    conn.execute("PRAGMA journal_mode=WAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    # A search index lost from an archive that had its table is recreated and
    # refilled before the schema below would recreate it empty, in one
    # transaction: a failed refill leaves the index missing, so the next sync
    # tries again instead of finding an empty index and keeping it.
    for index, table, since in (("messages_fts", "messages", 2), ("memories_fts", "memories", 4)):
        if version >= since and table in before and index not in before:
            log.warning("%s was missing; rebuilding it from %s", index, table)
            try:
                _restore_index(conn, index)
            except BaseException:
                conn.close()
                raise
    conn.executescript(_SCHEMA)
    if version < 2:
        # Backfill the FTS index for rows ingested before the triggers existed.
        log.info("rebuilding FTS index (one-time migration)")
        conn.execute("INSERT INTO messages_fts (messages_fts) VALUES ('rebuild')")
    if version < 3:
        log.info("backfilling refs from existing messages (one-time migration)")
        _backfill_refs(conn)
    if version < 5:
        log.info("purging harness injections from the search index (one-time migration)")
        _purge_injections(conn)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    if "file_stamp" not in columns:
        # Device, inode and ctime (ns) at the last ingest: the unchanged check
        # trusts more than mtime and size, which a recreated file can repeat.
        # Rows from before v10 stay NULL until their file is next seen.
        log.info("adding sessions.file_stamp (one-time migration)")
        conn.execute("ALTER TABLE sessions ADD COLUMN file_stamp TEXT")
    if "committed_offset" not in columns:
        # Bytes parsed so far, separate from the observed file_size. Rows from
        # before v6 stay NULL: sync re-ingests those files whole once, which
        # also recovers records the old offset logic dropped (see _frame).
        log.info("adding sessions.committed_offset (one-time migration)")
        conn.execute("ALTER TABLE sessions ADD COLUMN committed_offset INTEGER")
    # A new archive, or one migrating from v6, gets an identity and a state no
    # backup holds yet, so it counts as pending until the first verified copy.
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('db_id', ?)", (uuid.uuid4().hex,))
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('generation', '1')")
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('state', lower(hex(randomblob(8))))")
    if conn.execute("SELECT value FROM meta WHERE key = 'refs_rule'").fetchone() != (_REFS_RULE,):
        _rebuild_refs(conn)
    if version < _SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    conn.commit()
    return conn


# Text the harness injects into a transcript: the whole SKILL.md on every skill
# invocation, slash-command echoes, resume caveats. It is not conversation, and
# indexing it makes a skill's own examples outrank the sessions they describe.
# We keep the raw line (funes archives everything) and give it no search text,
# the same treatment tool_use and thinking blocks already get.
_INJECTION_PREFIXES = (
    "Base directory for this skill:",
    "<command-name>",
    "<local-command-stdout>",
    "<local-command-caveat>",
    "Caveat: The messages below were generated by the user while running local commands",
)


def _is_harness_injection(text: str) -> bool:
    return text.lstrip().startswith(_INJECTION_PREFIXES)


def _purge_injections(conn: sqlite3.Connection) -> int:
    """Blank the searchable text of already-ingested harness injections.

    ``raw`` is untouched — funes archives everything; only the FTS view of it
    changes. The delete trigger fires off the OLD text, so the UPDATE keeps the
    index consistent without a full rebuild.
    """
    # The SQL prefilter is a cheap superset (case-insensitive LIKE anywhere in the
    # text); the Python predicate is the same one ingest uses, so leading
    # whitespace and case are judged identically on both paths.
    conn.create_function("funes_is_injection", 1, _is_harness_injection, deterministic=True)
    like = " OR ".join("text LIKE ?" for _ in _INJECTION_PREFIXES)
    params = ["%" + p + "%" for p in _INJECTION_PREFIXES]
    purged = conn.execute(
        f"UPDATE messages SET text = NULL WHERE text IS NOT NULL AND ({like}) "
        "AND funes_is_injection(text) RETURNING session_id, source, seq",
        params,
    ).fetchall()
    # Ingest takes refs from accepted text only, so a purged line keeps none.
    conn.executemany("DELETE FROM refs WHERE session_id = ? AND source = ? AND seq = ?", purged)
    conn.execute("INSERT INTO messages_fts (messages_fts) VALUES ('rebuild')")
    conn.commit()
    return len(purged)


def extract_text(obj: dict) -> str | None:
    """Pull human/model text out of a transcript line, for embedding later.

    ``message.content`` is either a plain string or a list of content blocks;
    only ``text`` blocks (and the text inside ``tool_result`` blocks) count.
    """
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        if not content or _is_harness_injection(content):
            return None
        return content
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif block.get("type") == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                parts.append(inner)
            elif isinstance(inner, list):
                parts.extend(
                    b["text"]
                    for b in inner
                    if isinstance(b, dict) and isinstance(b.get("text"), str)
                )
    joined = "\n".join(parts) or None
    if joined and _is_harness_injection(joined):
        return None
    return joined


def _transcript_files(root: Path, stats: SyncStats) -> list[Path]:
    """Every ``*.jsonl`` below ``root``, sorted; a directory that cannot be read is a failure.

    Symlinked directories are not followed. A directory that cannot be listed,
    or an entry whose type cannot be read, counts in ``stats.failed_files`` (the
    sync exits 1), so a subtree that went unreadable is reported instead of
    looking like one with nothing new. A directory removed while the sweep
    runs is skipped, as a removed file is.
    """
    found: list[Path] = []

    def lost(path: str, exc: OSError) -> None:
        stats.failed_files += 1
        log.error("cannot read %s: %s; its transcripts were not archived this sync", path, exc)

    def walk(directory: str, top: bool) -> None:
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except FileNotFoundError as exc:
            if top:
                lost(directory, exc)
            return  # removed during the sweep
        except OSError as exc:
            lost(directory, exc)
            return
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                lost(entry.path, exc)
                continue
            if is_dir:
                walk(entry.path, False)
            elif entry.name.endswith(".jsonl"):
                found.append(Path(entry.path))

    walk(str(root), True)
    return sorted(found)


def _classify(path: Path, root: Path) -> tuple[str, str, bool, str | None] | None:
    """Return (session_id, project_slug, is_subagent, parent_session_id), or None to skip.

    Claude Code names its own transcripts by session: ``<project>/<uuid>.jsonl``
    and ``agent-*.jsonl`` under ``<project>/<uuid>/subagents/`` (workflows
    included). Those keep the file stem as id. Any other ``.jsonl`` takes its
    path below the project directory as id, so two files with the same name in
    different directories (the ``journal.jsonl`` each Claude Code workflow run
    writes) never share one.
    ``<project>/checkpoints/`` holds index files that other tools may write, named
    after the session they index: they are not transcripts and are skipped.
    """
    rel = path.relative_to(root)
    return _classify_rel(rel.parts)


def _classify_rel(parts: tuple[str, ...]) -> tuple[str, str, bool, str | None] | None:
    project_slug = parts[0]
    if len(parts) > 1 and parts[1] == "checkpoints":
        return None
    is_subagent = "subagents" in parts
    parent = parts[1] if is_subagent else None
    stem = parts[-1].removesuffix(".jsonl")
    if len(parts) == 2 or stem.startswith("agent-"):
        return stem, project_slug, is_subagent, parent
    session_id = "/".join(parts[1:]).removesuffix(".jsonl")
    if session_id.startswith(_QUARANTINE):
        session_id = "_" + session_id  # quarantine ids are never file-derived
    return session_id, project_slug, is_subagent, parent


_QUARANTINE = "_quarantine/"


def _rename_session(
    conn: sqlite3.Connection, old_id: str, new_id: str, source: str, reread: bool,
    classified: tuple[str, str, bool, str | None] | None = None,
) -> None:
    """Move a session's rows to a new id; optionally force a whole re-read of its file."""
    for table, column in (("refs", "session_id"), ("messages", "session_id"), ("rejected_lines", "session_id")):
        conn.execute(
            f"UPDATE {table} SET {column} = ? WHERE {column} = ? AND source = ?",
            (new_id, old_id, source),
        )
    conn.execute("UPDATE sessions SET id = ? WHERE id = ? AND source = ?", (new_id, old_id, source))
    if classified is not None:
        _, project_slug, is_subagent, parent = classified
        conn.execute(
            "UPDATE sessions SET project_slug = ?, is_subagent = ?, parent_session_id = ? "
            "WHERE id = ? AND source = ?",
            (project_slug, int(is_subagent), parent, new_id, source),
        )
    if reread:
        conn.execute(
            "UPDATE sessions SET committed_offset = NULL WHERE id = ? AND source = ?", (new_id, source)
        )


def _preserve(conn: sqlite3.Connection, session_id: str, source: str, label: str) -> str | None:
    """Copy a session's messages, rejected lines and refs to a quarantine id before they are rebuilt.

    The copy is what the old rule left there, contamination included: if the
    re-read source is gone or another file's records were mixed in, nothing
    archived is lost. Quarantined ids are excluded from normal queries.
    """
    if not conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? AND source = ? "
        "UNION ALL SELECT 1 FROM rejected_lines WHERE session_id = ? AND source = ? LIMIT 1",
        (session_id, source, session_id, source),
    ).fetchone():
        return None
    base = target = f"{_QUARANTINE}{label}/{session_id}"
    n = 1
    while conn.execute("SELECT 1 FROM sessions WHERE id = ? AND source = ?", (target, source)).fetchone():
        n += 1  # never assume an occupied id already holds this copy
        target = f"{base}~{n}"
    conn.execute(
        "INSERT INTO messages SELECT ?, source, seq, uuid, parent_uuid, type, role, timestamp, text, raw "
        "FROM messages WHERE session_id = ? AND source = ?",
        (target, session_id, source),
    )
    conn.execute(
        "INSERT OR IGNORE INTO refs SELECT ?, source, seq, repo, kind, number "
        "FROM refs WHERE session_id = ? AND source = ?",
        (target, session_id, source),
    )
    conn.execute(
        "INSERT INTO rejected_lines SELECT ?, source, seq, byte_offset, reason, raw, captured_at "
        "FROM rejected_lines WHERE session_id = ? AND source = ?",
        (target, session_id, source),
    )
    conn.execute(
        "INSERT INTO sessions (id, source, project_slug, cwd, git_branch, file_path, is_subagent, "
        "parent_session_id, file_mtime, file_size, first_ts, last_ts, message_count, ingested_at, "
        "committed_offset) SELECT ?, source, project_slug, cwd, git_branch, ? || file_path, is_subagent, "
        "parent_session_id, file_mtime, file_size, first_ts, last_ts, message_count, ingested_at, "
        "committed_offset FROM sessions WHERE id = ? AND source = ?",
        (target, f"{target}:", session_id, source),
    )
    return target


def _repair_session_ids(conn: sqlite3.Connection, source: str, root: Path) -> bool:
    """One-time fix for session ids shared by different files, for one source.

    Deletes nothing. Every row the old rule may have mixed up is first copied
    to a quarantine id, then rebuilt from its file when the file exists:

    - Rows owned by a checkpoint index (``<project>/checkpoints/...``) move to
      ``_quarantine/<path>``, freeing the transcript's id.
    - A row whose archived records are not a prefix of its own file had
      another file's records appended onto it (the other direction, whether
      or not that file still exists): it is preserved, then re-read whole.
    - Rows whose id the path-based rule now gives differently (workflow
      ``journal.jsonl``, ``remote-control/``) are preserved, renamed and
      re-read whole.

    Returns True when every row of the source was resolved; otherwise the
    caller retries on the next sync. Runs in the caller's write transaction,
    under the writer lock.
    """
    resolved = True
    done = {
        k.split(":", 2)[2]
        for (k,) in conn.execute("SELECT key FROM meta WHERE key LIKE ?", (f"repaired:{source}:%",))
    }
    rows = conn.execute(
        "SELECT id, file_path, committed_offset, file_size FROM sessions "
        "WHERE source = ? AND substr(id, 1, 12) != ?",
        (source, _QUARANTINE),
    ).fetchall()
    counts = {"quarantined": 0, "renamed": 0, "reread": 0}
    for old_id, file_path, offset, recorded_size in rows:
        if old_id in done:
            continue
        try:
            rel = Path(file_path).relative_to(root)
        except ValueError:
            log.warning("session %s: %s is outside the %s root %s; retried next sync",
                        old_id, file_path, source, root)
            resolved = False
            continue
        classified = _classify_rel(rel.parts)
        if classified is None:
            target = _QUARANTINE + str(rel).removesuffix(".jsonl")
            if conn.execute("SELECT 1 FROM sessions WHERE id = ? AND source = ?", (target, source)).fetchone():
                log.error("session %s: %s is already taken; retried next sync", old_id, target)
                resolved = False
                continue
            _rename_session(conn, old_id, target, source, reread=False)
            counts["quarantined"] += 1
            done_id = old_id  # the freed transcript id starts clean: nothing to re-read later
        elif classified[0] != old_id:
            if conn.execute(
                "SELECT 1 FROM sessions WHERE id = ? AND source = ?", (classified[0], source)
            ).fetchone():
                log.error("session %s: %s is already taken; retried next sync", old_id, classified[0])
                resolved = False
                continue
            _preserve(conn, old_id, source, "pre-v8")
            _rename_session(conn, old_id, classified[0], source, reread=True, classified=classified)
            counts["renamed"] += 1
            done_id = classified[0]
        elif _missing(Path(file_path)):
            # Validated when the file is found again, before anything trusts the
            # row (pruned files never come back; copying them all would double
            # the archive).
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, 'path')", (f"deferred:{source}:{old_id}",))
            done_id = old_id
        elif not _archive_matches(conn, old_id, source, Path(file_path), offset, recorded_size):
            # The archive or its cursor does not match its own file: the old
            # rule mixed another file's records in (a checkpoint index, a
            # journal, a remote-control file, a transcript with the same id),
            # or moved the cursor past records it never archived, whether or
            # not that other file still exists. Keep what is there, rebuild
            # from the file.
            _preserve(conn, old_id, source, "pre-v8")
            conn.execute(
                "UPDATE sessions SET committed_offset = NULL WHERE id = ? AND source = ?", (old_id, source)
            )
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, '1')", (f"preserved:{source}:{old_id}",))
            counts["reread"] += 1
            done_id = old_id
        else:
            done_id = old_id  # verified clean: not read again on a retry
        # Done once: a retry for another unresolved row must not re-read this one again.
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?, 'path')", (f"repaired:{source}:{done_id}",))
    log.info(
        "session ids (%s): quarantined %d checkpoint index rows, renamed %d and re-read %d "
        "(copies kept in quarantine)",
        source, counts["quarantined"], counts["renamed"], counts["reread"],
    )
    return resolved


def _reread_split_records(conn: sqlite3.Connection, source: str) -> int:
    """One-time v9 fix: rebuild rows the old line splitter archived wrongly.

    The old reader split records at U+2028, U+2029 and other ``str.splitlines``
    breaks and dropped the fragments, then moved the cursor past them, so those
    records were never retried. A row whose archive no longer matches its file
    under the byte framing is copied to quarantine and re-read whole; a row
    whose file is missing, or whose check fails unexpectedly, is validated by
    ingest when its file is next seen (where one file's failure is isolated).
    """
    reread = 0
    for session_id, file_path, offset, recorded_size in conn.execute(
        "SELECT id, file_path, committed_offset, file_size FROM sessions "
        "WHERE source = ? AND substr(id, 1, 12) != ?",
        (source, _QUARANTINE),
    ).fetchall():
        deferred = f"deferred:{source}:{session_id}"
        conn.execute("SAVEPOINT v9_row")
        try:
            path = Path(file_path)
            if _missing(path):
                conn.execute("INSERT OR REPLACE INTO meta VALUES (?, 'v9')", (deferred,))
            elif not _archive_matches(conn, session_id, source, path, offset, recorded_size):
                _preserve(conn, session_id, source, "pre-v9")
                conn.execute(
                    "UPDATE sessions SET committed_offset = NULL WHERE id = ? AND source = ?",
                    (session_id, source),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta VALUES (?, '1')", (f"preserved:{source}:{session_id}",)
                )
                reread += 1
            conn.execute("RELEASE v9_row")
        except Exception:
            conn.execute("ROLLBACK TO v9_row")
            conn.execute("RELEASE v9_row")
            log.exception("session %s: byte reader check failed; validated when its file is next ingested",
                          session_id)
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, 'v9')", (deferred,))
    log.info("byte reader (%s): %d sessions re-read whole (copies kept in quarantine)", source, reread)
    return reread


@contextlib.contextmanager
def _archive_writer(db_path: Path) -> Iterator[sqlite3.Connection]:
    """A connection held under the archive's writer lock.

    Every funes write (sync, curated sync and the migrations they run) takes
    it, so a timer run and a manual run never interleave an ownership check
    with another writer's changes. Blocks until the other writer finishes.
    """
    _private_dir(db_path.parent)
    fd = os.open(f"{db_path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        conn = connect(db_path)
        try:
            yield conn
        finally:
            conn.close()
    finally:
        os.close(fd)


def _archived_records(conn: sqlite3.Connection, session_id: str, source: str) -> list[bytes]:
    """Every record archived for a session, kept or rejected, in file order, as its exact bytes."""
    rows = conn.execute(
        "SELECT seq, raw FROM messages WHERE session_id = ? AND source = ? "
        "UNION ALL SELECT seq, raw FROM rejected_lines WHERE session_id = ? AND source = ? ORDER BY seq",
        (session_id, source, session_id, source),
    )
    return [raw if isinstance(raw, bytes) else raw.encode("utf-8") for _, raw in rows]


def _missing(path: Path) -> bool:
    """True only when ``path`` does not exist; an inaccessible path is not missing."""
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False  # the read reports it: the row is kept and rebuilt
    return False


def _archive_matches(
    conn: sqlite3.Connection, session_id: str, source: str, path: Path, offset: int | None,
    recorded_size: int | None = None,
) -> bool:
    """True when the archive and its cursor are exactly what ``path`` held at the last sync.

    The unchanged check trusts the recorded size and the append path trusts the
    cursor, so framing the file's first ``recorded_size`` bytes must give exactly
    the archived records (byte for byte and seq for seq, a provisional last
    record included), the stored cursor, and the session metadata a full load
    would compute. Without a cursor or size the next sync re-reads
    the file whole, which is safe only if the archive is a prefix of it. A file
    that cannot be read counts as not matching: the caller keeps a copy.
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        log.warning("session %s: cannot read %s (%s); kept a copy, re-read later", session_id, path, exc)
        return False
    if offset is None or recorded_size is None:
        return _continues(conn, session_id, source, data)
    if recorded_size > len(data):
        return False
    records, cursor, _ = _frame(data[:recorded_size], 0)
    if offset != cursor:
        return False
    archived = conn.execute(
        "SELECT seq, raw FROM messages WHERE session_id = ? AND source = ? "
        "UNION ALL SELECT seq, raw FROM rejected_lines WHERE session_id = ? AND source = ? ORDER BY seq",
        (session_id, source, session_id, source),
    ).fetchall()
    expected = [(seq, r.raw) for seq, r in enumerate(records)]
    if [(seq, raw if isinstance(raw, bytes) else raw.encode("utf-8")) for seq, raw in archived] != expected:
        return False
    if _framed_rejected_at(records) != _rejected_at(conn, session_id, source):
        return False
    # The metadata a full load would compute (older readers counted blank lines
    # in seq and skipped metadata on append).
    meta = _SessionMeta()
    for r in records:
        if r.obj is not None:
            meta.update(r.obj)
    stored = conn.execute(
        "SELECT cwd, git_branch, first_ts, last_ts, message_count FROM sessions WHERE id = ? AND source = ?",
        (session_id, source),
    ).fetchone()
    return stored == (
        meta.cwd, meta.git_branch, meta.first_ts, meta.last_ts, sum(r.obj is not None for r in records)
    )


_EDGE_SLACK = 64 * 1024  # bytes read around an archived record to find its line


_SETTLE_TRIES = 3


def _read_settled(f: BinaryIO, offset: int, length: int) -> bytes | None:
    """``length`` bytes from ``offset`` of an open file, read while nothing wrote to it.

    Read with pread (no buffer), between two fstat calls: if mtime or ctime
    moved, a write happened during the read and the bytes may mix two versions,
    so the read is repeated (a live transcript is appended to often; one quiet
    read is enough). None after ``_SETTLE_TRIES`` busy reads or a short one.
    The fstat before the read also makes the kernel give the next write a
    fine-grained timestamp, so a write within the same clock tick still shows.
    """
    fd = f.fileno()
    for _ in range(_SETTLE_TRIES):
        before = os.fstat(fd)
        data = _pread_exact(fd, length, offset)
        if len(data) != length:
            return None  # shrank while read
        after = os.fstat(fd)
        if (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns):
            return data
    return None


def _read_whole(path: Path) -> tuple[bytes, os.stat_result] | None:
    """The whole file as read while nothing wrote to it, with the stat of that read.

    Each attempt takes the descriptor's size afresh and keeps its bytes only if
    size, mtime and ctime are the same after the read (see :func:`_read_settled`
    for why). None after ``_SETTLE_TRIES`` busy attempts: the session is left as
    archived until the next sync.
    """
    with path.open("rb") as f:
        fd = f.fileno()
        for _ in range(_SETTLE_TRIES):
            before = os.fstat(fd)
            data = _pread_exact(fd, before.st_size, 0)
            after = os.fstat(fd)
            if len(data) == before.st_size and (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
                before.st_size, before.st_mtime_ns, before.st_ctime_ns,
            ):
                return data, before
    return None


def _stamp(st: os.stat_result) -> str:
    """What identifies one version of a file beyond mtime and size: inode and ctime (ns).

    ctime cannot be set from user space, so a file recreated or rewritten with
    its old mtime and size still gets a new stamp. The device number is left
    out: btrfs hands each subvolume an anonymous one at mount time, so it can
    change on every boot, and a stamp that held it made the first sync after a
    reboot re-read every transcript.
    """
    return f"{st.st_ino}:{st.st_ctime_ns}"


def _other_inode(stored: str | None, st: os.stat_result) -> bool:
    """Whether a stored stamp names another inode than ``st`` (unknown before v10: False)."""
    return stored is not None and stored.split(":")[-2] != str(st.st_ino)


def _stamp_matches(stored: str | None, st: os.stat_result) -> bool:
    """Whether a stored stamp names this version of the file.

    Stamps written before the device number was dropped read
    ``dev:ino:ctime_ns``; only their inode and ctime are compared.
    """
    if stored is None:
        return False
    return stored.split(":")[-2:] == _stamp(st).split(":")


def _rejected_at(conn: sqlite3.Connection, session_id: str, source: str) -> list[tuple[int, int]]:
    """(seq, byte offset) of every rejected line archived for a session, in order."""
    return conn.execute(
        "SELECT seq, byte_offset FROM rejected_lines WHERE session_id = ? AND source = ? ORDER BY seq",
        (session_id, source),
    ).fetchall()


def _framed_rejected_at(records: list[_Record]) -> list[tuple[int, int]]:
    """(seq, byte offset) of the rejected records of a whole-file framing, as ingest numbers them."""
    return [(seq, r.offset) for seq, r in enumerate(records) if r.obj is None]


def _edge_record(
    conn: sqlite3.Connection, session_id: str, source: str, last: bool
) -> tuple[bytes, int | None] | None:
    """The first (or last) archived record of a session as its bytes, with its byte
    offset when it is a rejected line (kept records store no offset)."""
    order = "DESC" if last else "ASC"
    found = [
        row for table, offset in (("messages", "NULL"), ("rejected_lines", "byte_offset"))
        if (row := conn.execute(
            f"SELECT seq, raw, {offset} FROM {table} WHERE session_id = ? AND source = ? "
            f"ORDER BY seq {order} LIMIT 1",
            (session_id, source),
        ).fetchone())
    ]
    if not found:
        return None
    _, raw, offset = (max if last else min)(found)
    return (raw if isinstance(raw, bytes) else raw.encode("utf-8")), offset


def _pread_exact(fd: int, length: int, offset: int) -> bytes:
    """Up to ``length`` bytes at ``offset``, read with no buffer (shorter only at end of file)."""
    chunks, got = [], 0
    while got < length:
        chunk = os.pread(fd, length - got, offset + got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def _edges_intact(
    conn: sqlite3.Connection, session_id: str, source: str, f: BinaryIO, cursor: int
) -> bool:
    """Cheap check before an append, on the open file the append will read: its bytes
    still start with the first archived record and end, exactly at ``cursor``, with a
    newline closing the last one (blank lines after it allowed).

    This catches a recreated, rotated or rewritten file that grew past the old
    size. It does not prove the records between them are unchanged: a rewrite
    in the middle that keeps both ends and grows is archived as an append. On
    False the caller reads the file whole and checks every record.
    """
    first_edge = _edge_record(conn, session_id, source, last=False)
    if first_edge is None:
        return False  # nothing to compare against: read whole (nothing archived can be lost)
    (first, first_at), (last, last_at) = first_edge, _edge_record(conn, session_id, source, last=True)
    head_size = min(cursor, len(first) + _EDGE_SLACK)
    fd = f.fileno()  # read with pread: no buffer can hold bytes from before a write
    head = _pread_exact(fd, head_size, 0)
    start = max(0, cursor - len(last) - _EDGE_SLACK)
    tail = _pread_exact(fd, cursor - start, start)
    if len(head) != head_size or len(tail) != cursor - start or not tail.endswith(b"\n"):
        return False  # the cursor no longer sits on a line end of this file
    if not start:
        # The window holds the whole committed prefix: compare every record, and
        # where each rejected line sits.
        records = _frame(tail, 0)[0]
        return [r.raw for r in records] == _archived_records(conn, session_id, source) and (
            _framed_rejected_at(records) == _rejected_at(conn, session_id, source)
        )
    cut = tail.find(b"\n")
    tail_records = _frame(tail[cut + 1 :], start + cut + 1)[0]
    head_records = _frame(head[: head.rfind(b"\n") + 1], 0)[0]
    if not (head_records and tail_records):
        return False
    one = conn.execute(
        "SELECT (SELECT COUNT(*) FROM messages WHERE session_id = ? AND source = ?) "
        "+ (SELECT COUNT(*) FROM rejected_lines WHERE session_id = ? AND source = ?)",
        (session_id, source, session_id, source),
    ).fetchone()[0] == 1
    head_at, tail_at = head_records[0].offset, tail_records[-1].offset
    # Two archived records must be two records of the file, not one seen twice.
    distinct = head_at == tail_at if one else head_at < tail_at
    # A rejected edge record must also sit where it was archived.
    if (first_at is not None and first_at != head_at) or (last_at is not None and last_at != tail_at):
        return False
    return distinct and head_records[0].raw == first and tail_records[-1].raw == last


def _awaiting_provisional(conn: sqlite3.Connection, session_id: str, source: str, data: bytes) -> bool:
    """True when the archived provisional record has no record in ``data`` to take its place yet.

    The file carries the provisional bytes forward but they no longer form a
    record (more bytes joined them and the line is not terminated, so they do
    not parse). Replacing the session now would drop the only archived copy of
    that record; the caller waits for the line to end.
    """
    held = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (f"provisional:{source}:{session_id}",)
    ).fetchone()
    return held is not None and len(_frame(data, 0)[0]) <= int(held[0])


def _continues(conn: sqlite3.Connection, session_id: str, source: str, data: bytes) -> bool:
    """True when ``data`` carries the archived session forward without losing any of it.

    The evidence that a file is the archived session (moved, or grown after a
    provisional record) rather than another one with the same name: its
    terminated records start with every committed archived record, byte for
    byte, and the bytes after them start with the archived provisional record,
    if there is one (more bytes may have joined it, parsed yet or not). A record the file
    has not terminated yet never stands in for a committed one. ``data`` is the
    one read of the file that will also be ingested.
    """
    archived = conn.execute(
        "SELECT seq, raw FROM messages WHERE session_id = ? AND source = ? "
        "UNION ALL SELECT seq, raw FROM rejected_lines WHERE session_id = ? AND source = ? ORDER BY seq",
        (session_id, source, session_id, source),
    ).fetchall()
    held = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (f"provisional:{source}:{session_id}",)
    ).fetchone()
    first_provisional = int(held[0]) if held else None
    as_bytes = lambda raw: raw if isinstance(raw, bytes) else raw.encode("utf-8")  # noqa: E731
    committed = [as_bytes(raw) for seq, raw in archived if first_provisional is None or seq < first_provisional]
    pending = [as_bytes(raw) for seq, raw in archived if first_provisional is not None and seq >= first_provisional]
    records, cursor, provisional = _frame(data, 0)
    durable = [r.raw for r in (records[:-1] if provisional else records)]
    if durable[: len(committed)] != committed:
        return False
    if pending:
        if len(records) > len(committed):
            # The record that replaces it, as framed: it must keep every archived byte.
            return records[len(committed)].raw.startswith(pending[0])
        # No record yet: the bytes after the committed ones, as they stand.
        return data[cursor:].startswith(pending[0])
    return True


def _parse_line(
    obj: dict, line: str, session_id: str, source: str, seq: int
) -> tuple[tuple, list]:
    """Build the messages row and any ref rows for one parsed transcript line.

    ``raw`` keeps the original ``line`` verbatim — funes is lossless, so never
    re-serialize it.
    """
    message = obj.get("message")
    if not isinstance(message, dict):
        message = {}
    text = extract_text(obj)
    ref_rows = [
        (session_id, source, seq, repo, kind, number)
        for repo, kind, number in extract_refs(text or "")
    ]
    row = (
        session_id,
        source,
        seq,
        obj.get("uuid"),
        obj.get("parentUuid"),
        obj.get("type"),
        message.get("role"),
        obj.get("timestamp"),
        text,
        line,
    )
    return row, ref_rows


@dataclass(frozen=True)
class _Record:
    """One non-blank jsonl record: where it starts, its bytes, and what it parsed to."""

    offset: int  # byte offset in the source file
    raw: bytes  # without the line terminator
    obj: dict | None  # None when rejected
    reason: str | None  # invalid-utf8 | invalid-json | not-an-object | unsupported-field


def _parse_record(raw: bytes) -> tuple[dict | None, str | None]:
    """Parse one record's bytes strictly: an object, or why it is rejected."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "invalid-utf8"  # kept as bytes, never stored with replacement characters
    try:
        obj = json.loads(text, parse_int=_parse_int)
    except (ValueError, RecursionError):
        return None, "invalid-json"
    if not isinstance(obj, dict):
        return None, "not-an-object"
    message = obj.get("message")
    role = message.get("role") if isinstance(message, dict) else None
    if not all(_bindable(v) for v in (*(obj.get(k) for k in _STORED_FIELDS), role)):
        # Valid JSON, but a field funes stores in its own column is an object or a
        # list: kept as a rejected line, the rest of the file is archived.
        return None, "unsupported-field"
    if _SURROGATE_ESCAPE_RE.search(raw) and not _encodable_text(text):
        # A \ud800-style escape with no pair decodes to text SQLite cannot store.
        return None, "unsupported-field"
    return obj, None


# A JSON escape of a UTF-16 surrogate; only these can decode to unstorable text.
_SURROGATE_ESCAPE_RE = re.compile(rb"\\u[dD][89a-fA-F]")


def _encodable_text(text: str) -> bool:
    """True if every string in the JSON ``text`` encodes as UTF-8, duplicate keys included.

    Parsed again keeping every key/value pair: ``json.loads`` keeps a repeated
    key's last value, while SQLite's JSON functions read its first.
    """
    try:
        # Objects come back as lists of (key, value) tuples, so no duplicate is dropped.
        parsed = json.loads(text, parse_int=_parse_int, object_pairs_hook=list)
    except RecursionError:
        return False
    stack: list[object] = [parsed]
    while stack:  # iterative: a nesting depth json.loads accepted is never an error here
        value = stack.pop()
        if isinstance(value, str):
            if not _utf8(value):
                return False
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
    return True


def _utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# Top-level fields that get a column of their own in ``messages``.
_STORED_FIELDS = ("uuid", "parentUuid", "type", "timestamp")


class _HugeInt(str):
    """An integer literal too long to convert (Python's 4300-digit limit); kept as its digits."""


def _parse_int(digits: str) -> int | _HugeInt:
    limit = sys.get_int_max_str_digits()  # 0 means no limit; PYTHONINTMAXSTRDIGITS can lower it
    return _HugeInt(digits) if limit and len(digits.lstrip("-")) > limit else int(digits)


def _bindable(value: object) -> bool:
    """A value SQLite stores as it is: text, a number or nothing (never a dict or a list)."""
    if isinstance(value, _HugeInt):
        return False
    if isinstance(value, int):
        return -(2**63) <= value < 2**63  # SQLite's integer range; a larger one fails to bind
    return value is None or isinstance(value, (str, float))


def _frame(data: bytes, base_offset: int) -> tuple[list[_Record], int, bool]:
    """Split jsonl bytes into records: the single framing for ingest and every check.

    A record ends at ``\\n`` in the bytes, never at what ``str.splitlines``
    treats as a line break (Claude Code writes U+2028 and U+2029 unescaped
    inside JSON strings); one ``\\r`` before it is dropped; blank records are
    skipped. Returns the records, the cursor (bytes through the last ``\\n``:
    the only durable position) and whether the last record is provisional: an
    unterminated tail that already parses as a JSON object (kept, or rejected
    for an unstorable field), archived so a
    finished file's last record is visible, and replaced on the next append
    because more bytes may still belong to it.
    """
    cursor = data.rfind(b"\n") + 1
    records: list[_Record] = []
    pos = 0
    while pos < cursor:
        end = data.index(b"\n", pos)
        raw = data[pos:end]
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if raw.strip():
            obj, reason = _parse_record(raw)
            records.append(_Record(base_offset + pos, raw, obj, reason))
        pos = end + 1
    provisional = False
    tail = data[cursor:]
    if tail.strip():
        raw = tail[:-1] if tail.endswith(b"\r") else tail
        obj, reason = _parse_record(raw)
        if obj is not None or reason == "unsupported-field":
            # A whole JSON object, kept or rejected: visible now, replaced on the next append.
            records.append(_Record(base_offset + cursor, raw, obj, reason))
            provisional = True
    return records, cursor, provisional


@dataclass
class _SessionMeta:
    """Session metadata accumulated record by record, the same way in both paths."""

    cwd: str | None = None
    git_branch: str | None = None
    first_ts: str | None = None
    last_ts: str | None = None

    def update(self, obj: dict) -> None:
        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts:
            self.first_ts = self.first_ts or ts
            self.last_ts = ts
        cwd, branch = obj.get("cwd"), obj.get("gitBranch")
        if isinstance(cwd, str) and cwd:
            self.cwd = self.cwd or cwd
        if isinstance(branch, str) and branch:
            self.git_branch = self.git_branch or branch


@dataclass
class _Batch:
    """Rows built from a run of records, ready to insert in one transaction."""

    messages: list[tuple]
    refs: list[tuple]
    rejected: list[tuple]
    next_seq: int


def _build_rows(
    records: list[_Record], session_id: str, source: str, first_seq: int,
    meta: _SessionMeta, path: Path, stats: SyncStats,
) -> _Batch:
    """Turn records into message, ref and rejected rows; every record takes one seq."""
    batch = _Batch([], [], [], first_seq)
    captured = datetime.now(timezone.utc).isoformat()
    for record in records:
        seq = batch.next_seq
        batch.next_seq += 1
        if record.obj is None:
            stats.bad_lines += 1
            log.warning("kept %s line at byte %d of %s as rejected", record.reason, record.offset, path)
            batch.rejected.append(
                (session_id, source, seq, record.offset, record.reason, record.raw, captured)
            )
            continue
        meta.update(record.obj)
        line = record.raw.decode("utf-8", errors="replace")
        row, refs = _parse_line(record.obj, line, session_id, source, seq)
        batch.messages.append(row)
        batch.refs.extend(refs)
    return batch


def _append_file(
    conn: sqlite3.Connection, f: BinaryIO, path: Path, source: str, session_id: str,
    st: os.stat_result, prior: tuple, stats: SyncStats,
) -> bool:
    """Fast path: ingest only the bytes appended since the last sync.

    jsonl is append-only, so we seek past what we already have and parse just the
    tail, continuing ``seq`` past the last one used (by a message or a rejected
    line). Existing rows are never touched; metadata the earlier records lacked
    is filled in from the new ones.
    """
    _old_size, committed_before, old_count, first_ts, last_ts, cwd, git_branch = prior
    last_seq = conn.execute(
        "SELECT MAX(seq) FROM (SELECT seq FROM messages WHERE session_id = ? AND source = ? "
        "UNION ALL SELECT seq FROM rejected_lines WHERE session_id = ? AND source = ?)",
        (session_id, source, session_id, source),
    ).fetchone()[0]
    appended = _read_settled(f, committed_before, st.st_size - committed_before)
    if appended is None:
        return False  # changed under the read: nothing stored, the caller reads it whole
    after = os.fstat(f.fileno())
    if (after.st_mtime_ns, after.st_ctime_ns) != (st.st_mtime_ns, st.st_ctime_ns):
        # Written to since the edge check (``st`` is the descriptor's stat from
        # before it): the appended bytes may not belong to the checked prefix.
        # Nothing is stored; the caller takes a settled snapshot of the whole file.
        return False
    records, cursor, provisional = _frame(appended, committed_before)
    meta = _SessionMeta(cwd, git_branch, first_ts, last_ts)
    marker = f"provisional:{source}:{session_id}"
    first_seq = 0 if last_seq is None else last_seq + 1
    batch = _build_rows(records, session_id, source, first_seq, meta, path, stats)

    with conn:
        if provisional:
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (marker, str(batch.next_seq - 1)))
        conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)", batch.messages)
        conn.executemany("INSERT OR IGNORE INTO refs VALUES (?,?,?,?,?,?)", batch.refs)
        conn.executemany("INSERT INTO rejected_lines VALUES (?,?,?,?,?,?,?)", batch.rejected)
        conn.execute(
            """UPDATE sessions SET file_size = ?, committed_offset = ?, file_mtime = ?, file_stamp = ?,
                   message_count = ?, cwd = ?, git_branch = ?, first_ts = ?, last_ts = ?,
                   ingested_at = ? WHERE id = ? AND source = ?""",
            (
                st.st_size, committed_before + cursor, st.st_mtime, _stamp(st),
                old_count + len(batch.messages), meta.cwd, meta.git_branch,
                meta.first_ts, meta.last_ts,
                datetime.now(timezone.utc).isoformat(), session_id, source,
            ),
        )
    stats.ingested += 1
    stats.messages += len(batch.messages)
    return True


def _ingest_file(
    conn: sqlite3.Connection, path: Path, source: str, root: Path, stats: SyncStats
) -> None:
    """Ingest one transcript; name any archived version it kept, once that is committed."""
    kept: list[str] = []
    _ingest_one(conn, path, source, root, stats, kept)
    if conn.in_transaction:
        return  # not committed here: the caller rolls back or commits it, and the copy with it
    for qid in kept:
        log.warning(
            "%s no longer holds its archived records; the archived version is kept as %s (%s): "
            "read it with funes recall <query> --session %s --source %s",
            path, qid, source, shlex.quote(qid), source,
        )


def _ingest_one(
    conn: sqlite3.Connection, path: Path, source: str, root: Path, stats: SyncStats, kept: list[str]
) -> None:
    classified = _classify(path, root)
    if classified is None:
        return
    session_id, project_slug, is_subagent, parent_id = classified
    st = path.stat()

    row = conn.execute(
        "SELECT file_path, file_size, committed_offset, message_count, first_ts, last_ts, cwd, git_branch, "
        "file_stamp FROM sessions WHERE id = ? AND source = ?",
        (session_id, source),
    ).fetchone()
    prior = row[1:8] if row else None
    stored_stamp = row[8] if row else None
    snapshot: bytes | None = None
    # Set once the archive was checked against the file or copied (here, or by a
    # repair that left a "preserved" marker): the full read below replaces the
    # session, so it must never run unchecked.
    preserved = f"preserved:{source}:{session_id}"
    checked = bool(conn.execute("SELECT 1 FROM meta WHERE key = ?", (preserved,)).fetchone())
    if row is None or row[0] != str(path):
        # file_path is unique across sources: whoever archived this path owns it.
        owner = conn.execute(
            "SELECT id, source FROM sessions WHERE file_path = ?", (str(path),)
        ).fetchone()
        if owner and tuple(owner) != (session_id, source):
            stats.failed_files += 1
            log.error(
                "%s is archived as %s (%s), not %s (%s); skipped", path, owner[0], owner[1],
                session_id, source,
            )
            return
    if row and row[0] != str(path):
        # Another file owns this id. It is the same session moved only if the
        # archived file is gone AND this file holds every archived record in
        # order; a pruned original alone proves nothing. The file is read
        # once: the bytes validated are the bytes ingested.
        whole = _read_whole(path)
        if whole is None:
            log.info("%s changed while read; tried again next sync", path)
            return
        snapshot, st = whole
        moved = not Path(row[0]).exists() and _continues(conn, session_id, source, snapshot)
        if moved and _awaiting_provisional(conn, session_id, source, snapshot):
            log.info("%s: moved, its last record is still being written; read when it ends", path)
            conn.commit()
            return
        if not moved:
            stats.failed_files += 1
            log.error(
                "%s has the same session id (%s) as the archived %s; skipped, both left intact",
                path, session_id, row[0],
            )
            return
        log.info("%s moved to %s; reading it whole", row[0], path)
        checked = True
        conn.execute("DELETE FROM meta WHERE key = ?", (f"deferred:{source}:{session_id}",))
        prior = None
    elif row:
        deferred = f"deferred:{source}:{session_id}"
        held = conn.execute("SELECT value FROM meta WHERE key = ?", (deferred,)).fetchone()
        if held:
            # Absent during the v8 repair: validate it now, before the cursor is trusted.
            if not _archive_matches(conn, session_id, source, path, row[2], row[1]):
                log.info("%s: archive does not match the file; kept a copy, reading it whole", path)
                _preserve(conn, session_id, source, "pre-v9" if held[0] == "v9" else "pre-v8")
                conn.execute(
                    "UPDATE sessions SET committed_offset = NULL WHERE id = ? AND source = ?",
                    (session_id, source),
                )
                # If the read below has to wait for a later sync, the copy made here still counts.
                conn.execute("INSERT OR REPLACE INTO meta VALUES (?, '1')", (preserved,))
                prior = None
                checked = True
            conn.execute("DELETE FROM meta WHERE key = ?", (deferred,))
    if prior and conn.execute(
        "SELECT 1 FROM meta WHERE key = ?", (f"provisional:{source}:{session_id}",)
    ).fetchone():
        # The last sync archived a provisional record (and its metadata): read the
        # file whole so it is replaced exactly as a full load would. That full
        # read replaces the session, so if the file no longer carries what was
        # archived (rewritten in place), the archive is copied first.
        whole = _read_whole(path)
        if whole is None:
            conn.commit()  # a deferred check that passed above stays done
            log.info("%s changed while read; tried again next sync", path)
            return
        snapshot, st = whole
        if not _continues(conn, session_id, source, snapshot):
            if qid := _preserve(conn, session_id, source, "replaced"):
                kept.append(qid)
        elif _awaiting_provisional(conn, session_id, source, snapshot):
            log.info("%s: its last record is still being written; read when it ends", path)
            conn.commit()  # a deferred check that passed above stays done
            return
        prior = None
        checked = True
    # Append-only fast path: the file only grew past what we last observed, so its
    # prefix is unchanged; parse from the committed offset (a pending tail is
    # re-read whole). A shrink, a same-size rewrite, a pre-v6 row (no committed
    # offset) or nothing committed yet (session metadata never captured) takes
    # the full path.
    # A file on another inode than the one archived was recreated, not appended
    # to, whatever its edges say; a row with no stamp (before v10) cannot vouch
    # for its inode, so it is read whole once and stamped.
    if (
        prior and prior[0] and prior[1] and st.st_size > prior[0]
        and stored_stamp is not None and not _other_inode(stored_stamp, st)
    ):
        # One descriptor for the check and the read: a file replaced in between
        # is not the file that was checked.
        with path.open("rb") as f:
            fst = os.fstat(f.fileno())
            same_file = (fst.st_dev, fst.st_ino) == (st.st_dev, st.st_ino) and fst.st_size > prior[0]
            if same_file and _edges_intact(conn, session_id, source, f, prior[1]):
                if _append_file(conn, f, path, source, session_id, fst, prior, stats):
                    return
        log.info("%s grew but did not pass the append check; reading it whole", path)

    if snapshot is None:
        whole = _read_whole(path)
        if whole is None:
            conn.commit()  # a deferred check that passed above stays done
            log.info("%s changed while read; tried again next sync", path)
            return
        snapshot, st = whole
    raw_bytes = snapshot
    observed_size = len(raw_bytes)
    if row and not checked and not _continues(conn, session_id, source, raw_bytes):
        # Shrunk, truncated, recreated or rewritten in place: the file is
        # mirrored as it is now, and the archived version is kept as a copy.
        if qid := _preserve(conn, session_id, source, "replaced"):
            kept.append(qid)
    records, cursor, provisional = _frame(raw_bytes, 0)
    meta = _SessionMeta()
    batch = _build_rows(records, session_id, source, 0, meta, path, stats)

    with conn:
        conn.execute("DELETE FROM meta WHERE key = ?", (preserved,))
        for table in ("messages", "refs", "rejected_lines"):
            conn.execute(
                f"DELETE FROM {table} WHERE session_id = ? AND source = ?", (session_id, source)
            )
        conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", batch.messages)
        conn.executemany("INSERT OR IGNORE INTO refs VALUES (?, ?, ?, ?, ?, ?)", batch.refs)
        conn.executemany("INSERT INTO rejected_lines VALUES (?, ?, ?, ?, ?, ?, ?)", batch.rejected)
        marker = f"provisional:{source}:{session_id}"
        conn.execute("DELETE FROM meta WHERE key = ?", (marker,))
        if provisional:
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (marker, str(batch.next_seq - 1)))
        conn.execute(
            """
            INSERT INTO sessions (id, source, project_slug, cwd, git_branch, file_path,
                is_subagent, parent_session_id, file_mtime, file_size, first_ts, last_ts,
                message_count, ingested_at, committed_offset, file_stamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id, source) DO UPDATE SET
                committed_offset = excluded.committed_offset,
                file_stamp = excluded.file_stamp,
                project_slug = excluded.project_slug,
                is_subagent = excluded.is_subagent,
                parent_session_id = excluded.parent_session_id,
                cwd = excluded.cwd,
                git_branch = excluded.git_branch,
                file_path = excluded.file_path,
                file_mtime = excluded.file_mtime,
                file_size = excluded.file_size,
                first_ts = excluded.first_ts,
                last_ts = excluded.last_ts,
                message_count = excluded.message_count,
                ingested_at = excluded.ingested_at
            """,
            (
                session_id,
                source,
                project_slug,
                meta.cwd,
                meta.git_branch,
                str(path),
                int(is_subagent),
                parent_id,
                st.st_mtime,
                observed_size,
                meta.first_ts,
                meta.last_ts,
                len(batch.messages),
                datetime.now(timezone.utc).isoformat(),
                cursor,  # through the last newline: a tail is re-read next sync
                _stamp(st),
            ),
        )
    stats.ingested += 1
    stats.messages += len(batch.messages)


def sync(db_path: Path = DEFAULT_DB, roots: dict[str, Path] | None = None) -> SyncStats:
    """Sweep all roots and ingest new or changed transcript files."""
    roots = roots if roots is not None else DEFAULT_ROOTS
    stats = SyncStats()
    with _archive_writer(db_path) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        for source, root in roots.items():
            key = f"session_ids:{source}"
            if meta.get(key) == "path" or not Path(root).is_dir():
                continue  # repaired already, or not configured here: retried when it is
            conn.execute("BEGIN IMMEDIATE")
            if _repair_session_ids(conn, source, Path(root)):
                conn.execute("INSERT OR REPLACE INTO meta VALUES (?, 'path')", (key,))
            conn.commit()
        for source, root in roots.items():
            key = f"records:{source}"
            if meta.get(key) == "bytes" or not Path(root).is_dir():
                continue
            conn.execute("BEGIN IMMEDIATE")
            _reread_split_records(conn, source)
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, 'bytes')", (key,))
            conn.commit()
        known = {
            (row[0], row[1]): (row[2], row[3], row[4], row[5], row[6])
            for row in conn.execute(
                "SELECT source, file_path, file_mtime, file_size, file_stamp, id, committed_offset "
                "FROM sessions s "
                "WHERE committed_offset IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM meta WHERE key = 'deferred:' || s.source || ':' || s.id)"
            )
        }
        if not any(Path(root).is_dir() for root in roots.values()):
            # One missing root is normal (most people have no second profile); none at all is not.
            log.warning("no transcript root exists (%s); nothing to archive",
                        ", ".join(f"{source}: {root}" for source, root in roots.items()))
        for source, root in roots.items():
            if not root.is_dir():
                log.info("root %s (%s) does not exist, skipping", root, source)
                continue
            for path in _transcript_files(root, stats):
                if _classify(path, root) is None:
                    continue
                stats.scanned += 1
                try:
                    st = path.stat()
                    seen = known.get((source, str(path)))
                    if seen and seen[:2] == (st.st_mtime, st.st_size):
                        if _stamp_matches(seen[2], st):
                            stats.unchanged += 1
                            continue
                        if seen[2] is None and _archive_matches(
                            conn, seen[3], source, path, seen[4], seen[1]
                        ):
                            # Archived before v10 and still exactly what the file holds:
                            # stamp it. Otherwise it is ingested (and checked) below.
                            conn.execute(
                                "UPDATE sessions SET file_stamp = ? WHERE id = ? AND source = ?",
                                (_stamp(st), seen[3], source),
                            )
                            conn.commit()
                            stats.unchanged += 1
                            continue
                    _ingest_file(conn, path, source, root, stats)
                except FileNotFoundError:
                    conn.rollback()  # nothing half-done for this file is kept
                    log.info("%s disappeared during the sweep, skipped", path)
                except Exception:
                    # One bad file must not stop the sweep; the caller reports it.
                    conn.rollback()
                    stats.failed_files += 1
                    log.exception("failed to ingest %s", path)
    log.info(
        "sync done: %d scanned, %d ingested (%d messages), %d unchanged, %d rejected lines, %d failed files",
        stats.scanned,
        stats.ingested,
        stats.messages,
        stats.unchanged,
        stats.bad_lines,
        stats.failed_files,
    )
    return stats


# --------------------------------------------------------------------------
# Curated knowledge tier: memories + decision ADRs
# --------------------------------------------------------------------------


def parse_frontmatter(text: str) -> dict[str, str]:
    """Pull ``name``/``description``/``type`` out of a leading ``---`` block.

    Tolerant by design: memory files nest ``type`` under a ``metadata:`` map,
    decision ADRs carry no frontmatter at all, and anything unrecognised is
    ignored. A missing or unterminated block yields ``{}``.
    """
    if not text.startswith("---"):
        return {}
    lines = text.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}
    fm: dict[str, str] = {}
    in_metadata = False
    for line in lines[1:end]:
        if not line.strip():
            continue
        indented = line[:1].isspace()
        key, sep, val = line.strip().partition(":")
        if not sep:
            continue
        key, val = key.strip(), val.strip()
        if key == "metadata" and not val:
            in_metadata = True
            continue
        if in_metadata and indented:
            if key == "type":
                fm["type"] = val
            continue
        in_metadata = False
        if key in ("name", "description") or (key == "type" and val):
            fm[key] = val
    return fm


def _list_dir(path: Path) -> list[os.DirEntry]:
    """The entries of a directory, sorted by name. Raises OSError if it cannot be listed."""
    with os.scandir(path) as it:
        return sorted(it, key=lambda e: e.name)


def _dir_state(path: Path) -> str:
    """``"present"``, ``"absent"`` (nothing there, or not a directory) or ``"unknown"``.

    ``"unknown"`` covers a link whose target is gone or unreadable and any
    error while checking: what such a path holds cannot be told from here.
    """
    try:
        st = os.stat(path)
    except FileNotFoundError:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unknown"
        return "unknown"  # the name exists but its target does not: a dangling link
    except NotADirectoryError:
        return "absent"
    except OSError:
        return "unknown"
    return "present" if stat.S_ISDIR(st.st_mode) else "absent"


class _Walk:
    """One tree's walk: the ``*.md`` files it found and whether it saw everything."""

    def __init__(self, errors: list[str] | None = None) -> None:
        self.complete = True
        self.errors = errors if errors is not None else []

    def lost(self, path: Path | str, why: object) -> None:
        log.error("cannot read %s: %s; no deletions inferred in its tree this sync", path, why)
        self.complete = False
        self.errors.append(str(path))

    def md_files(self, directory: Path, recursive: bool) -> list[Path]:
        """The ``*.md`` files in ``directory`` (and below it if ``recursive``).

        Whatever cannot be listed or classified marks the walk incomplete and
        is skipped; everything readable around it is still returned.
        """
        try:
            entries = _list_dir(directory)
        except OSError as exc:
            self.lost(directory, exc)
            return []
        found: list[Path] = []
        for entry in entries:
            is_md = entry.name.endswith(".md")
            try:
                if entry.is_symlink():
                    # Linked directories are not followed and other links are not
                    # archived; a linked .md file is, so its target must answer.
                    if is_md:
                        os.stat(entry.path)  # a dangling or unreadable target raises
                        if entry.is_file():
                            found.append(Path(entry.path))
                elif entry.is_dir(follow_symlinks=False):
                    if recursive:
                        found.extend(self.md_files(Path(entry.path), recursive))
                elif is_md and entry.is_file(follow_symlinks=False):
                    found.append(Path(entry.path))
            except OSError as exc:
                self.lost(entry.path, exc)
        return found

    def enter(self, path: Path) -> tuple[int, int] | None:
        """The (device, inode) of ``path`` if it is a directory to read, else None.

        A path that cannot be classified marks the walk incomplete.
        """
        state = _dir_state(path)
        if state == "unknown":
            self.lost(path, "cannot tell whether it is a directory")
        if state != "present":
            return None
        try:
            st = os.stat(path)
        except OSError as exc:
            self.lost(path, exc)
            return None
        return (st.st_dev, st.st_ino)

    def still(self, path: Path, identity: tuple[int, int]) -> None:
        """Mark the walk incomplete unless ``path`` is still the directory that was entered.

        Absences seen inside a directory that vanished or was replaced while it
        was walked are not deletions.
        """
        try:
            st = os.stat(path)
        except OSError as exc:
            self.lost(path, exc)
            return
        if (st.st_dev, st.st_ino) != identity:
            self.lost(path, "replaced while it was read")


@dataclass
class CuratedFile:
    source: str
    kind: str
    scope: str | None
    rel_path: str
    path: Path


def iter_curated_files(
    roots: dict[str, Path], complete: set[tuple[str, str]] | None = None, errors: list[str] | None = None,
    *, skip_decisions: frozenset[str] = frozenset(),
):
    """Yield every memory, checkpoint and decision markdown file under each source.

    ``roots`` maps source -> the sessions projects-root (``…/projects``). The
    curated base is its parent (``…/.claude``), which holds both
    ``projects/<slug>/{memory,checkpoints}/*.md`` and ``decisions/<topic>/**/*.md``.

    Each tree (``(source, "projects")``, ``(source, "decisions")``) that was
    there and read entirely is added to ``complete`` once its files are
    yielded. Only those trees can show that a file is gone: a tree that was
    away, or that hit any error, yields what it could read and nothing more.
    """
    complete = complete if complete is not None else set()
    errors = errors if errors is not None else []  # every path that could not be read
    # A decisions/ two of these roots share would be read as both: read it for neither.
    bases = [Path(root).parent.resolve() for root in roots.values()]
    skip_decisions = frozenset(skip_decisions) | {
        source for source, root in roots.items() if bases.count(Path(root).parent.resolve()) > 1
    }
    for source, projects_root in roots.items():
        proj = Path(projects_root)
        base = proj.parent
        walk = _Walk(errors)
        root_id = walk.enter(proj)
        if root_id is not None:
            try:
                slugs = _list_dir(proj)
            except OSError as exc:
                walk.lost(proj, exc)
                slugs = []
            for slug in slugs:
                slug_dir = Path(slug.path)
                slug_id = walk.enter(slug_dir)
                if slug_id is None:
                    # Listed as a directory, gone now: it vanished mid-walk.
                    try:
                        if slug.is_dir(follow_symlinks=False) and _dir_state(slug_dir) == "absent":
                            walk.lost(slug_dir, "gone after its parent was listed")
                    except OSError as exc:
                        walk.lost(slug_dir, exc)
                    continue
                for sub, kind in (("memory", "memory"), ("checkpoints", "checkpoint")):
                    directory = slug_dir / sub
                    sub_id = walk.enter(directory)
                    if sub_id is None:
                        continue
                    for path in walk.md_files(directory, recursive=False):
                        if kind == "memory" and path.name == "MEMORY.md":
                            continue  # the pointer index — its evolution derives from the memories
                        yield CuratedFile(source, kind, slug.name, str(path.relative_to(base)), path)
                    walk.still(directory, sub_id)
                walk.still(slug_dir, slug_id)
            walk.still(proj, root_id)
            if walk.complete:
                complete.add((source, "projects"))
        if source in skip_decisions:
            continue  # shared with another profile: never read, never marked complete
        dec = base / "decisions"
        walk = _Walk(errors)
        dec_id = walk.enter(dec)
        if dec_id is not None:
            for path in walk.md_files(dec, recursive=True):
                topic = path.relative_to(dec).parts[0]
                yield CuratedFile(source, "decision", topic, str(path.relative_to(base)), path)
            walk.still(dec, dec_id)
            if walk.complete:
                complete.add((source, "decisions"))


@dataclass
class CuratedStats:
    scanned: int = 0
    versioned: int = 0
    unchanged: int = 0
    deleted: int = 0
    failed: int = 0  # files or folders that could not be read; the sync exits 1


def sync_curated(
    db_path: Path = DEFAULT_DB, roots: dict[str, Path] | None = None,
    *, skip_decisions: frozenset[str] = frozenset(),
) -> CuratedStats:
    """Version-archive the curated tier: new content → new version, gone → tombstone.

    ``skip_decisions``: profiles whose ``decisions/`` folder is not read (it is
    shared with another profile's root); their archived decision notes stay as
    they are, with no tombstones.
    """
    roots = roots if roots is not None else DEFAULT_ROOTS
    stats = CuratedStats()
    with _archive_writer(db_path) as conn:
        seen: dict[str, set[str]] = {}
        # Deletions are inferred per tree: a file is gone only if its own tree
        # (projects or decisions) was read entirely in this very walk. A tree
        # that was away (an unmounted disk, a moved folder) or hit any error
        # says nothing about the files it did not show.
        complete: set[tuple[str, str]] = set()
        errors: list[str] = []

        for cf in iter_curated_files(roots, complete, errors, skip_decisions=skip_decisions):
            stats.scanned += 1
            seen.setdefault(cf.source, set()).add(cf.rel_path)
            try:
                with open(cf.path, errors="replace") as f:  # content and mtime from one open file
                    text = f.read()  # text mode, as read_text: the same digest for an unchanged note
                    mtime = os.fstat(f.fileno()).st_mtime
            except OSError as exc:
                log.error("failed to read %s: %s", cf.path, exc)
                stats.failed += 1
                continue
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            latest = conn.execute(
                "SELECT version, content_hash, status FROM memories "
                "WHERE source = ? AND rel_path = ? ORDER BY version DESC LIMIT 1",
                (cf.source, cf.rel_path),
            ).fetchone()
            if latest and latest[2] == "present" and latest[1] == digest:
                stats.unchanged += 1
                continue
            fm = parse_frontmatter(text)
            with conn:
                conn.execute(
                    "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cf.source,
                        cf.rel_path,
                        (latest[0] + 1) if latest else 1,
                        cf.kind,
                        cf.scope,
                        fm.get("name") or cf.path.stem,
                        fm.get("type"),
                        fm.get("description"),
                        digest,
                        text,
                        "present",
                        mtime,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            stats.versioned += 1

        # Tombstone files that were present but have vanished from a scanned source.
        present = conn.execute(
            "SELECT source, rel_path, kind, scope, version FROM memories m "
            "WHERE status = 'present' AND version = "
            "(SELECT MAX(version) FROM memories m2 "
            " WHERE m2.source = m.source AND m2.rel_path = m.rel_path)"
        ).fetchall()
        for source, rel_path, kind, scope, version in present:
            tree = "decisions" if kind == "decision" else "projects"
            if (source, tree) not in complete or rel_path in seen.get(source, set()):
                continue
            with conn:
                conn.execute(
                    "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        source, rel_path, version + 1, kind, scope,
                        None, None, None, None, None, "deleted", None,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            stats.deleted += 1
    stats.failed += len(set(errors))  # a folder lost while listed and re-checked counts once
    log.info(
        "curated sync: %d scanned, %d versioned, %d unchanged, %d tombstoned, %d unreadable",
        stats.scanned, stats.versioned, stats.unchanged, stats.deleted, stats.failed,
    )
    return stats


@dataclass
class MemoryHit:
    source: str
    kind: str
    scope: str | None
    name: str | None
    mem_type: str | None
    description: str | None
    version: int
    snippet: str
    rel_path: str = ""
    captured_at: str | None = None
    current: bool = True  # the latest version of a file that still exists


def _like(value: str | None) -> str | None:
    """Escape a user's substring for ``LIKE ... ESCAPE '\\'``: ``_`` and ``%`` are literal."""
    if value is None:
        return None
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _one_session(
    conn: sqlite3.Connection, prefix: str, source: str | None, project: str | None
) -> tuple[str, str] | None:
    """The one ``(id, source)`` a ``--session`` prefix names within the other filters, or None.

    Sessions are keyed by id and source, so one id in both profiles is two
    sessions. An exact id wins over the longer ids it prefixes
    (``_quarantine/replaced/x`` and ``..._x~2``). Raises ArchiveError when the
    prefix is empty or still names several.
    """
    if not prefix:
        raise ArchiveError("--session needs the start of a session id")
    rows = conn.execute(
        "SELECT id, source FROM sessions WHERE id LIKE ? || '%' ESCAPE '\\' "
        "AND (? IS NULL OR source = ?) "
        "AND (? IS NULL OR project_slug LIKE '%' || ? || '%' ESCAPE '\\') "
        "ORDER BY id, source LIMIT 50",
        (_like(prefix), source, source, project, _like(project)),
    ).fetchall()
    exact = [r for r in rows if r[0] == prefix]
    candidates = exact or rows
    if len(candidates) > 1:
        shown = ", ".join(f"{sid} ({src})" for sid, src in candidates[:5])
        more = ", …" if len(candidates) > 5 else ""
        hint = "; add --source" if len({sid for sid, _ in candidates}) == 1 else "; give more of the id"
        raise ArchiveError(f"--session {prefix!r} matches several sessions ({shown}{more}){hint}")
    return tuple(candidates[0]) if candidates else None


def search_memories(
    db_path: Path = DEFAULT_DB,
    query: str = "",
    source: str | None = None,
    kind: str | None = None,
    history: bool = False,
    limit: int = 10,
) -> list[MemoryHit]:
    """FTS5 search over the curated tier. Latest present version only, unless ``history``."""
    conn = open_archive(db_path)
    sql = """
        WITH fts AS MATERIALIZED (
            SELECT rowid, rank,
                   snippet(memories_fts, 2, '>>>', '<<<', ' … ', 16) AS snip
            FROM memories_fts WHERE memories_fts MATCH ?
        )
        SELECT m.source, m.kind, m.scope, m.name, m.mem_type, m.description,
               m.version, fts.snip, m.rel_path, m.captured_at,
               m.status = 'present' AND m.version = (
                   SELECT MAX(version) FROM memories m3
                   WHERE m3.source = m.source AND m3.rel_path = m.rel_path)
        FROM fts JOIN memories m ON m.rowid = fts.rowid
        WHERE (? OR (m.status = 'present' AND m.version =
                (SELECT MAX(version) FROM memories m2
                 WHERE m2.source = m.source AND m2.rel_path = m.rel_path)))
          AND (? IS NULL OR m.source = ?)
          AND (? IS NULL OR m.kind = ?)
        ORDER BY fts.rank
        LIMIT ?
    """
    params = (1 if history else 0, source, source, kind, kind, limit)
    try:
        rows = _fts_rows(conn, sql, query, params)
    finally:
        conn.close()
    return [MemoryHit(*r[:8], rel_path=r[8], captured_at=r[9], current=bool(r[10])) for r in rows]


@dataclass
class SearchHit:
    session_id: str
    source: str
    project_slug: str
    cwd: str | None
    first_ts: str | None
    last_ts: str | None
    is_subagent: bool
    parent_session_id: str | None
    hits: int
    snippet: str
    file_path: str | None = None  # the transcript on disk when it was last archived


# FTS5 barewords are alphanumerics only. A term like ``read-only`` parses as an
# operator soup and raises, so callers writing natural keywords get a silent
# zero unless we quote the offending token. We quote it and KEEP the boolean
# structure — collapsing to a literal phrase would search for the whole query
# as one string, so `replica AND (read-only OR readonly)` would return "no
# matches" while the quoted variant finds the session.
_FTS_OPERATORS = {"AND", "OR", "NOT", "NEAR"}
# Parentheses are tokens of their own even when written against a word, so
# `(foo` and `rep*)` split into the group and the term before anything else.
_FTS_TOKEN_RE = re.compile(r'"[^"]*"|\(|\)|[^\s()]+')
_FTS_BAREWORD_RE = re.compile(r"^\w+$", re.UNICODE)


def sanitize_fts_query(query: str) -> str:
    """Quote bare terms FTS5 can't parse, preserving operators and grouping."""
    # An odd number of quotes is a typo, not an unanswerable query. Drop the
    # dangling one so the surrounding terms still get searched.
    if query.count('"') % 2:
        query = query.replace('"', " ")
    out: list[str] = []
    for tok in _FTS_TOKEN_RE.findall(query):
        if tok.startswith('"') or tok in ("(", ")") or tok.upper() in _FTS_OPERATORS:
            out.append(tok)
            continue
        # Keep a trailing prefix-star outside the quotes so `foo-bar*` still
        # means "prefix", not a literal asterisk.
        star = "*" if tok.endswith("*") else ""
        core = tok[: -1] if star else tok
        if core and not _FTS_BAREWORD_RE.match(core):
            core = '"' + core.replace('"', '""') + '"'
        out.append(core + star)
    return " ".join(out)


class ArchiveError(ValueError):
    """The archive cannot be queried: missing, not a funes archive, or not migrated."""


_QUERIED_TABLES = ("sessions", "messages", "messages_fts", "refs", "memories", "memories_fts")
_expected_columns: dict[str, set[str]] | None = None


def _schema_columns() -> dict[str, set[str]]:
    """Columns of each queried table as the current schema creates them."""
    global _expected_columns
    if _expected_columns is None:
        mem = sqlite3.connect(":memory:")
        mem.executescript(_SCHEMA)
        _expected_columns = {
            t: {r[1] for r in mem.execute(f'PRAGMA table_info("{t}")')} for t in _QUERIED_TABLES
        }
        mem.close()
    return _expected_columns


def open_archive(db_path: Path) -> sqlite3.Connection:
    """Open the archive read-only for a query. Never creates or changes it.

    Raises :class:`ArchiveError` (a ValueError) when the file is missing, is
    not a funes archive, is a funes archive at another schema version (a
    migration not run yet, or a newer funes), or lacks a column the queries
    read, so callers never report those as a bad query or as zero matches.
    """
    db_path = Path(db_path)
    if not db_path.is_file():
        raise ArchiveError(f"no archive at {db_path}; run `funes sync` first")
    secure_archive_files(db_path.resolve())
    conn = None
    is_funes = False  # past this point a read error is damage, not the wrong file
    try:
        conn = sqlite3.connect(_ro_uri(db_path), uri=True)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        is_funes = {"sessions", "messages"} <= tables
        if not is_funes:
            raise ArchiveError(f"{db_path} is not a funes archive; check FUNES_DB")
        if version < _SCHEMA_VERSION:
            raise ArchiveError(
                f"{db_path} is a funes archive at schema v{version}; run `funes sync` to migrate it to "
                f"v{_SCHEMA_VERSION}"
            )
        if version > _SCHEMA_VERSION:
            raise ArchiveError(
                f"{db_path} is at schema v{version}, newer than this funes (v{_SCHEMA_VERSION}); update funes"
            )
        for table in ("messages_fts", "memories_fts"):
            row = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()
            sql = (row[0] or "") if row else ""
            if "VIRTUAL TABLE" not in sql.upper() or "FTS5" not in sql.upper():
                raise ArchiveError(
                    f"{db_path} does not match the v{_SCHEMA_VERSION} schema ({table} is not an FTS5 index)"
                )
        for table, wanted in _schema_columns().items():
            have = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            if not wanted <= have:
                missing = ", ".join(sorted(wanted - have)) or table
                raise ArchiveError(f"{db_path} does not match the v{_SCHEMA_VERSION} schema ({table}: {missing})")
    except ArchiveError:
        if conn is not None:
            conn.close()
        raise
    except sqlite3.DatabaseError as exc:
        if conn is not None:
            conn.close()
        if is_funes:
            # Some SQLite builds fail here, when the schema check reads a damaged
            # FTS index, instead of at the first query; same report either way.
            raise ArchiveError(f"the archive could not be read: {db_path}: {exc}") from exc
        raise ArchiveError(f"{db_path} is not a readable SQLite database: {exc}") from exc
    return conn


# What SQLite says when an FTS5 query does not parse (checked against SQLite 3.4x).
_FTS_PARSE_ERROR = re.compile(
    r"fts5: syntax error|unterminated string|no such column|unknown special query|expected integer, got"
)


def _fts_rows(conn: sqlite3.Connection, sql: str, query: str, params: tuple) -> list:
    """Run an FTS5 query as typed; if it does not parse, retry it sanitized.

    Shared by search, recall and mem so the same query means the same thing in
    each. Raises ValueError when even the sanitized form does not parse, so an
    invalid query is never mistaken for zero matches.
    """
    try:
        return conn.execute(sql, (query, *params)).fetchall()
    except sqlite3.OperationalError as first:
        if not _FTS_PARSE_ERROR.search(str(first)):
            raise  # locked, interrupted, I/O: the archive's trouble, not the query's
        sanitized = sanitize_fts_query(query)
        try:
            return conn.execute(sql, (sanitized, *params)).fetchall()
        except sqlite3.OperationalError as second:
            if not _FTS_PARSE_ERROR.search(str(second)):
                raise
            raise ValueError(
                f"invalid FTS5 query: {query!r} ({first}); "
                f"it does not parse sanitized as {sanitized!r} either ({second})"
            ) from second


def search(
    db_path: Path = DEFAULT_DB,
    query: str = "",
    source: str | None = None,
    project: str | None = None,
    limit: int = 10,
) -> list[SearchHit]:
    """FTS5 search over message text, one row per session, best match first.

    ``query`` accepts FTS5 syntax (AND/OR/NOT, "phrases", prefix*). If it
    doesn't parse (stray quotes, hyphens), the offending tokens are quoted and the
    boolean structure is kept (``sanitize_fts_query``).
    The bare ``snippet`` column rides along with ``MIN(bm25(...))``, so SQLite
    takes it from each session's best-ranked message.
    """
    conn = open_archive(db_path)
    # rank/snippet must be computed in a query that hits the FTS table alone;
    # mixing MATCH with joins+aggregation makes sqlite refuse bm25()/snippet().
    # MATERIALIZED stops the optimizer from flattening the CTE back into the join.
    sql = """
        WITH fts AS MATERIALIZED (
            SELECT rowid, rank,
                   snippet(messages_fts, 0, '>>>', '<<<', ' … ', 16) AS snip
            FROM messages_fts
            WHERE messages_fts MATCH ?
        )
        SELECT m.session_id, m.source, s.project_slug, s.cwd,
               s.first_ts, s.last_ts, s.is_subagent, s.parent_session_id,
               COUNT(*),
               MIN(fts.rank),
               fts.snip,
               s.file_path
        FROM fts
        JOIN messages m ON m.rowid = fts.rowid
        JOIN sessions s ON s.id = m.session_id AND s.source = m.source
        WHERE (? IS NULL OR s.source = ?)
          AND (? IS NULL OR s.project_slug LIKE '%' || ? || '%' ESCAPE '\\')
          AND substr(s.id, 1, 12) != '_quarantine/'
        GROUP BY m.session_id, m.source
        ORDER BY 10
        LIMIT ?
    """
    params = (source, source, project, _like(project), limit)
    try:
        rows = _fts_rows(conn, sql, query, params)
    finally:
        conn.close()
    return [
        SearchHit(
            session_id=r[0],
            source=r[1],
            project_slug=r[2],
            cwd=r[3],
            first_ts=r[4],
            last_ts=r[5],
            is_subagent=bool(r[6]),
            parent_session_id=r[7],
            hits=r[8],
            snippet=r[10],
            file_path=r[11],
        )
        for r in rows
    ]


# Machine-generated dumps (tool-result JSON, board snapshots, memory indexes)
# are short and term-dense, so bm25 ranks them above sparse human narrative. We
# push them down when picking the top-K messages so the story surfaces instead.
_DUMP_RE = re.compile(r'^\s*[\[{]|##########|"fields"|PVTI_|itemId')
_DUMP_PENALTY = 5.0


def _is_dump(text: str | None) -> bool:
    return bool(text and _DUMP_RE.search(text))


# _is_dump as SQL, so recall classifies every match inside SQLite: no Python call
# and no text crossing into Python per candidate. It holds one ``?``: bind
# _SPACE there. Same answer as _is_dump for every text: tests/test_recall_cost.py.
# Every character where str.isspace() is true, which is what \s matches
# (tests/test_recall_cost.py checks it against all of Unicode).
_SPACE = (
    "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004"
    "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
_DUMP_SQL = (
    "(substr(ltrim({t}, ?), 1, 1) IN ('[', '{{')"
    " OR instr({t}, '##########') > 0 OR instr({t}, '\"fields\"') > 0"
    " OR instr({t}, 'PVTI_') > 0 OR instr({t}, 'itemId') > 0)"
)
_SQLITE_MAX_INT = 2**63 - 1


@dataclass
class RecallMessage:
    seq: int
    role: str | None
    text: str


@dataclass
class RecallSession:
    session_id: str
    source: str
    project_slug: str
    cwd: str | None
    last_ts: str | None
    is_subagent: bool
    parent_session_id: str | None
    total_hits: int
    messages: list[RecallMessage]
    file_path: str | None = None


def recall(
    db_path: Path = DEFAULT_DB,
    query: str = "",
    source: str | None = None,
    project: str | None = None,
    session: str | None = None,
    sessions: int = 3,
    per_session: int = 8,
) -> list[RecallSession]:
    """Deep recall: for the best-matching sessions, the top-K relevant messages.

    Unlike :func:`search` (one bm25 snippet per session), this returns several
    full messages per session — dumps de-ranked, then ordered by ``seq`` so the
    result reads as narrative. ``session`` (a prefix) drills into one session;
    copies in quarantine (replaced versions) are reached only that way.
    """
    if sessions < 1 or per_session < 1:
        raise ValueError("sessions and per_session must be 1 or more")
    conn = open_archive(db_path)
    try:
        # One read transaction, so the prefix and the query see the same archive
        # even when a sync commits in between.
        conn.execute("BEGIN")
        if session is not None:
            resolved = _one_session(conn, session, source, project)
            if resolved is None:
                _check_fts_query(conn, query)
                return []
            session, source = resolved
        rows = _fts_rows(conn, _RECALL_SQL, query, (  # in the order the ? appear
            _SPACE, source, source, project, _like(project), session, session, session,
            min(sessions, _SQLITE_MAX_INT), min(per_session, _SQLITE_MAX_INT),
        ))
        if not rows:
            _check_fts_query(conn, query)
            return []
    finally:
        conn.close()

    result: list[RecallSession] = []
    for sid, src, proj, cwd, last_ts, is_sub, parent, file_path, hits, seq, role, text in rows:
        if not result or (result[-1].session_id, result[-1].source) != (sid, src):
            result.append(RecallSession(
                session_id=sid,
                source=src,
                project_slug=proj,
                cwd=cwd,
                last_ts=last_ts,
                is_subagent=bool(is_sub),
                parent_session_id=parent,
                total_hits=hits,
                messages=[],
                file_path=file_path,
            ))
        result[-1].messages.append(RecallMessage(seq, role, text))
    return result


def _check_fts_query(conn: sqlite3.Connection, query: str) -> None:
    """Raise ValueError if ``query`` does not parse, even when nothing could match.

    On its own, since SQLite may skip a MATCH joined to a filter that keeps no
    rows, and then an invalid query would read as "no matches".
    """
    _fts_rows(conn, "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? LIMIT 1", query, ())


# recall in one statement, so it reads one snapshot of the archive and binds a
# fixed number of values. `hits` holds every match with its dump flag (classified
# in SQL; the text stays in SQLite); `chosen` puts sessions with at least one
# match that is not a dump before sessions whose matches are all dumps, so a
# session of repeated tool output cannot outrank the one human answer, and keeps
# the old order inside each group: matches, then recency, then id and source
# (rules compared in eval/variants.py);
# `ranked` orders each chosen session's matches by bm25 with dumps pushed down,
# then seq. Only the rows returned reach Python.
_RECALL_SQL = f"""
    WITH fts AS MATERIALIZED (
        SELECT rowid, bm25(messages_fts) AS rank
        FROM messages_fts WHERE messages_fts MATCH ?
    ),
    hits AS MATERIALIZED (
        SELECT m.session_id AS sid, m.source AS src, m.seq, fts.rank,
               {_DUMP_SQL.format(t="m.text")} AS dump
        FROM fts
        JOIN messages m ON m.rowid = fts.rowid
        JOIN sessions s ON s.id = m.session_id AND s.source = m.source
        WHERE (? IS NULL OR s.source = ?)
          AND (? IS NULL OR s.project_slug LIKE '%' || ? || '%' ESCAPE '\\')
          AND (? IS NULL OR m.session_id = ?)
          AND (substr(s.id, 1, 12) != '_quarantine/' OR substr(?, 1, 12) = '_quarantine/')
    ),
    chosen AS MATERIALIZED (
        SELECT h.sid, h.src, s.project_slug, s.cwd, s.last_ts, s.is_subagent,
               s.parent_session_id, s.file_path, COUNT(*) AS hits,
               ROW_NUMBER() OVER (
                   ORDER BY MAX(NOT h.dump) DESC, COUNT(*) DESC, COALESCE(s.last_ts, '') DESC,
                            h.sid, h.src
               ) AS pos
        FROM hits h JOIN sessions s ON s.id = h.sid AND s.source = h.src
        GROUP BY h.sid, h.src
        ORDER BY pos
        LIMIT ?
    ),
    ranked AS (
        SELECT h.sid, h.src, h.seq,
               ROW_NUMBER() OVER (
                   PARTITION BY h.sid, h.src
                   ORDER BY h.rank + CASE WHEN h.dump THEN {_DUMP_PENALTY} ELSE 0 END, h.seq
               ) AS n
        FROM hits h JOIN chosen c ON c.sid = h.sid AND c.src = h.src
    )
    SELECT c.sid, c.src, c.project_slug, c.cwd, c.last_ts, c.is_subagent,
           c.parent_session_id, c.file_path, c.hits, r.seq, m.role, m.text
    FROM chosen c
    JOIN ranked r ON r.sid = c.sid AND r.src = c.src
    JOIN messages m ON m.session_id = r.sid AND m.source = r.src AND m.seq = r.seq
    WHERE r.n <= ?
    ORDER BY c.pos, r.seq
"""


@dataclass
class RefHit:
    session_id: str
    source: str
    project_slug: str
    cwd: str | None
    first_ts: str | None
    last_ts: str | None
    is_subagent: bool
    parent_session_id: str | None
    mentions: int
    file_path: str | None = None


def parse_ref_target(target: str) -> tuple[str, int]:
    """Parse a GitHub issue/PR URL or ``owner/repo#N`` into ``(repo, number)``,
    by the same rules as :func:`extract_refs`."""
    for repo, _kind, number in _url_refs(target):
        return repo, number
    for repo, number in _short_refs(target):
        return repo, number
    raise ValueError(
        f"can't parse {target!r} — expected a GitHub issue/PR URL or owner/repo#N"
    )


def refs_lookup(
    db_path: Path = DEFAULT_DB,
    target: str = "",
    source: str | None = None,
    limit: int = 10,
) -> list[RefHit]:
    """Sessions that mention a GitHub issue/PR, most recently active first.

    Matches on (repo, number) only: issues and PRs share one number space on
    GitHub, and shorthand refs can't tell them apart anyway.
    """
    repo, number = parse_ref_target(target)
    conn = open_archive(db_path)
    try:
        rows = conn.execute(
            """
            SELECT r.session_id, r.source, s.project_slug, s.cwd,
                   s.first_ts, s.last_ts, s.is_subagent, s.parent_session_id,
                   COUNT(*), s.file_path
            FROM refs r
            JOIN sessions s ON s.id = r.session_id AND s.source = r.source
            WHERE r.repo = ? AND r.number = ?
              AND (? IS NULL OR r.source = ?)
              AND substr(s.id, 1, 12) != '_quarantine/'
            GROUP BY r.session_id, r.source
            ORDER BY s.last_ts DESC
            LIMIT ?
            """,
            (repo, number, source, source, limit),
        ).fetchall()
    finally:
        conn.close()
    return [
        RefHit(
            session_id=r[0],
            source=r[1],
            project_slug=r[2],
            cwd=r[3],
            first_ts=r[4],
            last_ts=r[5],
            is_subagent=bool(r[6]),
            parent_session_id=r[7],
            mentions=r[8],
            file_path=r[9],
        )
        for r in rows
    ]


@dataclass
class UsageRow:
    """Token usage of one group of API responses, each response counted once."""

    key: str
    calls: int
    input: int
    cache_read: int
    cache_write: int
    output: int
    calls_ge_400k: int

    @property
    def hit_rate(self) -> float:
        """Share of prompt tokens served from the cache."""
        prompt = self.input + self.cache_read + self.cache_write
        return self.cache_read / prompt if prompt else 0.0

    @property
    def avg_context(self) -> float:
        """Mean prompt size per call (input + cache read + cache write)."""
        return (self.input + self.cache_read + self.cache_write) / self.calls if self.calls else 0.0

    @property
    def share_ge_400k(self) -> float:
        """Share of calls whose prompt was 400k tokens or more."""
        return self.calls_ge_400k / self.calls if self.calls else 0.0


_USAGE_KEYS = {
    "day": "substr(cts, 1, 10)",
    "month": "substr(cts, 1, 7)",
    "source": "src",
    "project": "proj",
    "model": "model",
    "session": "sid",
}


def usage(
    db_path: Path = DEFAULT_DB,
    by: str = "month",
    since: str | None = None,
    until: str | None = None,
    source: str | None = None,
    project: str | None = None,
    subagents: str = "include",
    limit: int | None = None,
) -> list[UsageRow]:
    """Token ledger grouped by ``by``; each API response counted once.

    Claude Code writes one jsonl line per content block and repeats the
    response's ``usage`` on each, and resumed sessions or forked subagents copy
    earlier responses into their own files. A response (by ``message.id``,
    else the record ``uuid``) is counted once per source, owned by a main-thread
    session before a subagent and then by the earliest session; its timestamp is
    its first line. Known limit: a resumed session copies history with the
    original timestamps and rewrites ``sessionId``, so when two main-thread
    sessions tie on ``first_ts`` the owner is the smaller session id; the
    response is still counted once, only its project/session attribution is
    arbitrary. Filters apply after that: ``since`` / ``until`` (ISO dates,
    ``until`` exclusive) on the canonical timestamp, ``project`` and
    ``subagents`` (``include`` / ``exclude`` / ``only``) on the owner. Day/month
    groups sort chronologically, the rest by cache read, largest first.
    """
    if by not in _USAGE_KEYS:
        raise ValueError(f"unknown grouping {by!r}; use one of {', '.join(_USAGE_KEYS)}")
    if subagents not in {"include", "exclude", "only"}:
        raise ValueError("subagents must be include, exclude or only")
    key = _USAGE_KEYS[by]
    order = "key" if by in {"day", "month"} else "cache_read DESC"
    sub_filter = {"include": "", "exclude": "AND sub = 0", "only": "AND sub = 1"}[subagents]
    sql = f"""
        WITH lines AS (
            SELECT m.session_id AS sid, m.source AS src, m.timestamp AS ts,
                   COALESCE(json_extract(m.raw, '$.message.id'), 'uuid:' || m.uuid,
                            m.session_id || ':' || m.seq) AS mid,
                   json_extract(m.raw, '$.message.model') AS model,
                   COALESCE(json_extract(m.raw, '$.message.usage.input_tokens'), 0) AS i,
                   COALESCE(json_extract(m.raw, '$.message.usage.cache_read_input_tokens'), 0) AS cr,
                   COALESCE(json_extract(m.raw, '$.message.usage.cache_creation_input_tokens'), 0) AS cw,
                   COALESCE(json_extract(m.raw, '$.message.usage.output_tokens'), 0) AS o,
                   s.is_subagent AS sub, s.first_ts AS sfirst, s.project_slug AS proj
            FROM messages m JOIN sessions s ON s.id = m.session_id AND s.source = m.source
            WHERE m.type = 'assistant'
              AND json_extract(m.raw, '$.message.usage') IS NOT NULL
              -- no date prefilter: a response's lines can span any time, and its
              -- owner, canonical ts and final counts need all of them
              AND (:source IS NULL OR m.source = :source)
              AND substr(s.id, 1, 12) != '_quarantine/'
        ),
        ranked AS (
            SELECT *,
                   ROW_NUMBER() OVER (PARTITION BY mid, src ORDER BY sub, sfirst, sid, ts) AS rn,
                   MIN(ts) OVER (PARTITION BY mid, src) AS cts,
                   -- streamed blocks carry partial counts: the response's is the largest
                   MAX(i) OVER (PARTITION BY mid, src) AS ri,
                   MAX(cr) OVER (PARTITION BY mid, src) AS rcr,
                   MAX(cw) OVER (PARTITION BY mid, src) AS rcw,
                   MAX(o) OVER (PARTITION BY mid, src) AS ro
            FROM lines
        )
        SELECT {key} AS key, COUNT(*), SUM(ri), SUM(rcr) AS cache_read, SUM(rcw), SUM(ro),
               SUM(CASE WHEN ri + rcr + rcw >= 400000 THEN 1 ELSE 0 END)
        FROM ranked
        WHERE rn = 1
          AND (:since IS NULL OR cts >= :since)
          AND (:until IS NULL OR cts < :until)
          AND (:project IS NULL OR proj LIKE '%' || :project || '%' ESCAPE '\\') {sub_filter}
        GROUP BY key ORDER BY {order}
        {"LIMIT :limit" if limit else ""}
    """
    conn = open_archive(db_path)
    # A model name archived with a lone surrogate (accepted before such records
    # were rejected, and still in raw JSON) must not stop the whole ledger.
    conn.text_factory = lambda b: b.decode("utf-8", errors="replace")
    try:
        rows = conn.execute(
            sql,
            {"since": since, "until": until, "source": source, "project": _like(project), "limit": limit},
        ).fetchall()
    finally:
        conn.close()
    return [UsageRow(str(r[0]), r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows]


def resolve_backup_dir() -> Path:
    """Where backups go: ``FUNES_BACKUP_DIR``, else an external disk if one is configured, else ``~/backups/funes``.

    ``FUNES_BACKUP_MOUNT`` names an external disk's mount point (opt-in). When it
    is set but not mounted, the same-disk fallback is used with a warning: it
    still protects against accidental deletion and corruption, not against the
    disk dying.
    """
    env = os.environ.get("FUNES_BACKUP_DIR")
    if env:
        return Path(env)
    mount = os.environ.get("FUNES_BACKUP_MOUNT")
    if not mount:  # unset or empty
        return FALLBACK_BACKUP_DIR
    if os.path.ismount(mount):
        return Path(mount) / "funes"
    log.warning("%s (FUNES_BACKUP_MOUNT) is not mounted; backups go to %s", mount, FALLBACK_BACKUP_DIR)
    return FALLBACK_BACKUP_DIR


class BackupError(RuntimeError):
    """A backup could not be made or verified. The previous copies are untouched."""


# A published copy is two files: funes-<db_id>-<UTC stamp to the µs>-g<generation>.db.gz
# and, next to it, <that name>.ok, a manifest written only after the gzip is
# verified and durably in place. A gzip without a valid manifest, or whose size
# no longer matches it, is not a copy: it never satisfies the pending check and
# rotation never counts or deletes it.
_BACKUP_RE = re.compile(
    r"^funes-(?P<db_id>[0-9a-f]{32})-(?P<stamp>\d{8}T\d{12}Z)-g(?P<generation>\d+)\.db\.gz$"
)
_MANIFEST_SUFFIX = ".ok"
# A copy whose bytes no longer hash to its manifest: the manifest is renamed to
# <name>.ok.bad, so the copy stops counting and is never rotated or deleted.
_BAD_SUFFIX = ".bad"
# When a copy's bytes were last hashed in full and matched: <name>.verified, JSON
# {"verified_at": <UTC>, "sha256": <the manifest's>}. Written at publish and by
# verify_backups; rotation deletes it with the copy. Never part of the manifest,
# which stays the certificate written when the copy was made.
_VERIFIED_SUFFIX = ".verified"
_VERIFIED_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# `funes sync` re-hashes each copy at most once per this interval.
VERIFY_EVERY = timedelta(hours=24)
# Copies written before db_id and manifests existed: kept, never rotated.
_LEGACY_BACKUP_RE = re.compile(r"^\.?funes-\d{8}T\d{6}Z\.db(\.gz)?$")
_DB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_STATE_RE = re.compile(r"^[0-9a-f]{16}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_TABLES = (
    "sessions", "messages", "messages_fts", "refs", "rejected_lines", "memories", "memories_fts", "meta",
)
_CHUNK = 1 << 20


@dataclass(frozen=True)
class ArchiveState:
    """Who an archive is and which committed state it is in."""

    db_id: str
    generation: int
    state: str


@dataclass(frozen=True)
class BackupCopy:
    """A published copy whose manifest is present and matches the file on disk."""

    path: Path
    db_id: str
    stamp: str
    generation: int
    state: str
    sha256: str = ""


def _ro_uri(path: Path) -> str:
    """Read-only SQLite URI for ``path``, with ``?``, ``#``, ``%`` and spaces escaped."""
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def _open_archive_ro(path: Path) -> sqlite3.Connection:
    """Open an existing archive read-only. Never creates a file at ``path``."""
    if not path.is_file():
        raise BackupError(f"no archive at {path}")
    try:
        secure_archive_files(path.resolve())
    except ArchiveError as exc:
        raise BackupError(str(exc)) from exc
    try:
        return sqlite3.connect(_ro_uri(path), uri=True)
    except sqlite3.Error as exc:
        raise BackupError(f"cannot open {path} read-only: {exc}") from exc


def _archive_state(conn: sqlite3.Connection, label: str) -> ArchiveState:
    """Check that ``conn`` is a current funes archive and read its identity and state."""
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"{label} is not a readable SQLite database: {exc}") from exc
    missing = [t for t in _REQUIRED_TABLES if t not in tables]
    if missing:
        raise BackupError(f"{label} is not a funes archive (missing {', '.join(missing)})")
    if version != _SCHEMA_VERSION:
        hint = "run `funes sync` first" if version < _SCHEMA_VERSION else "update funes"
        raise BackupError(f"{label} has schema version {version}, expected {_SCHEMA_VERSION}: {hint}")
    meta = dict(conn.execute("SELECT key, value FROM meta"))
    db_id, state = meta.get("db_id", ""), meta.get("state", "")
    try:
        generation = int(meta.get("generation", ""))
    except ValueError:
        generation = 0
    if not _DB_ID_RE.match(db_id) or not _STATE_RE.match(state) or generation < 1:
        raise BackupError(f"{label} has invalid meta (db_id, generation or state)")
    return ArchiveState(db_id, generation, state)


def _manifest_path(copy: Path) -> Path:
    return copy.with_name(copy.name + _MANIFEST_SUFFIX)


def _verified_path(copy: Path) -> Path:
    return copy.with_name(copy.name + _VERIFIED_SUFFIX)


def _read_manifest(gz: Path, db_id: str, *, strict: bool = False) -> dict | None:
    """The manifest of ``gz`` if it is valid and still matches the file, else None.

    ``strict``: a read error other than a missing file is raised, not taken as
    "no valid manifest" (``stats`` must not report a failing disk as no copy).
    """
    return _load_manifest(gz, db_id, strict=strict)[0]


def _load_manifest(gz: Path, db_id: str, *, strict: bool = False) -> tuple[dict | None, bytes | None]:
    """:func:`_read_manifest`, with the exact bytes it was parsed from (None when unread)."""
    try:
        data = _manifest_path(gz).read_bytes()
        size = gz.stat().st_size
    except FileNotFoundError:
        return None, None
    except OSError:
        if strict:
            raise
        return None, None
    try:
        manifest = json.loads(data)
    except ValueError:
        return None, data
    if (
        not isinstance(manifest, dict)
        or manifest.get("db_id") != db_id
        or manifest.get("size") != size
        or not _STATE_RE.match(str(manifest.get("state", "")))
        or not _SHA256_RE.match(str(manifest.get("sha256", "")))
        or not _SHA256_RE.match(str(manifest.get("snapshot_sha256", "")))
        or not isinstance(manifest.get("generation"), int)
    ):
        return None, data
    named = _BACKUP_RE.match(gz.name)
    if named and int(named["generation"]) != manifest["generation"]:
        # backup() names a copy after the generation its manifest records; a pair
        # that disagrees was renamed or rewritten since, so it does not count.
        return None, data
    return manifest, data


def list_backups(backup_dir: Path, db_id: str | None = None, *, strict: bool = False) -> list[BackupCopy]:
    """Acknowledged copies in ``backup_dir``, oldest stamp first; only ``db_id``'s if given.

    ``strict`` raises read errors (see :func:`_read_manifest`); rotation and the
    pending check keep the default, where an unreadable copy simply does not count.
    """
    if not backup_dir.is_dir():
        return []
    copies = []
    for path in backup_dir.iterdir():
        m = _BACKUP_RE.match(path.name)
        if not m or (db_id is not None and m["db_id"] != db_id):
            continue
        manifest = _read_manifest(path, m["db_id"], strict=strict)
        if manifest is None:
            continue
        copies.append(
            BackupCopy(
                path, m["db_id"], m["stamp"], int(m["generation"]), manifest["state"], manifest["sha256"]
            )
        )
    return sorted(copies, key=lambda c: c.stamp)


def legacy_backups(backup_dir: Path) -> list[Path]:
    """Copies and leftovers from before verified backups; rotation never touches them."""
    if not backup_dir.is_dir():
        return []
    return sorted(p for p in backup_dir.iterdir() if _LEGACY_BACKUP_RE.match(p.name))


def archive_state(db_path: Path) -> ArchiveState:
    """Read an archive's identity and current state without writing to it."""
    conn = _open_archive_ro(db_path)
    try:
        return _archive_state(conn, str(db_path))
    finally:
        conn.close()


def backup_pending(db_path: Path, backup_dir: Path) -> bool:
    """True when no acknowledged copy in ``backup_dir`` holds the archive's current state.

    Compared by the random state token, not by the generation counter: a
    restored archive repeats generations, never states. Read from the archive
    and the directory every time, so a failed or interrupted backup stays
    pending until one succeeds.
    """
    current = archive_state(db_path)
    return current.state not in {c.state for c in list_backups(backup_dir, current.db_id)}


@contextlib.contextmanager
def _backup_lock(backup_dir: Path) -> Iterator[None]:
    """One backup at a time per directory (timer and a manual run can overlap)."""
    fd = os.open(backup_dir / ".funes-backup.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError(f"another backup is running in {backup_dir}") from exc
        yield
    finally:
        os.close(fd)


def _private_temp(backup_dir: Path, db_id: str, suffix: str) -> Path:
    """An empty 0600 file with a unique name, in the destination directory."""
    fd, name = tempfile.mkstemp(prefix=f".funes-{db_id}-", suffix=suffix, dir=backup_dir)
    os.close(fd)
    return Path(name)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_snapshot(raw: Path, db_id: str) -> ArchiveState:
    """Check an uncompressed snapshot is a whole, usable archive; return its state."""
    try:
        conn = sqlite3.connect(_ro_uri(raw), uri=True)
    except sqlite3.Error as exc:
        raise BackupError(f"snapshot cannot be opened: {exc}") from exc
    try:
        try:
            result = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"snapshot failed integrity_check: {exc}") from exc
        if result != [("ok",)]:
            raise BackupError(f"snapshot failed integrity_check: {result[:3]}")
        snapshot = _archive_state(conn, "snapshot")
        if snapshot.db_id != db_id:
            raise BackupError(f"snapshot db_id {snapshot.db_id} does not match the source {db_id}")
        try:
            for table in ("messages_fts", "memories_fts"):
                conn.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH 'funes' LIMIT 1").fetchall()
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"snapshot full-text index is unusable: {exc}") from exc
        return snapshot
    finally:
        conn.close()


@dataclass(frozen=True)
class _Compressed:
    size: int
    sha256: str


def _compress_verified(raw: Path, gz_tmp: Path, verified_sha256: str) -> _Compressed:
    """gzip ``raw`` into ``gz_tmp`` and prove it holds exactly the verified bytes.

    ``verified_sha256`` is the raw snapshot's digest taken *before*
    verification, so a snapshot that changed after it was checked fails here
    instead of being certified. The gzip is then read once: the same bytes are
    hashed, counted and decompressed, so the size and digest that go into the
    manifest are those of the file that was proven to decompress correctly.
    """
    digest_in = hashlib.sha256()
    with open(gz_tmp, "wb") as out:
        with open(raw, "rb") as fin, gzip.GzipFile(fileobj=out, mode="wb", compresslevel=6) as fout:
            for chunk in iter(lambda: fin.read(_CHUNK), b""):
                digest_in.update(chunk)
                fout.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    if digest_in.hexdigest() != verified_sha256:
        raise BackupError("snapshot changed between verification and compression")
    size, gz_sha256, raw_sha256 = _gz_digests(gz_tmp)
    if raw_sha256 != verified_sha256:
        raise BackupError("compressed copy does not decompress to the verified snapshot")
    return _Compressed(size, gz_sha256)


def _gz_digests(gz: Path, out: BinaryIO | None = None) -> tuple[int, str, str]:
    """Read ``gz`` once: its size, its sha256 and the sha256 of what it decompresses to.

    The decompressed bytes go to ``out`` when given, at most ``_CHUNK`` at a
    time (a highly compressible copy never inflates into memory at once).
    Raises :class:`BackupError` when the stream is not exactly one whole gzip
    member (corrupt, truncated, or with data after its end), and ``OSError``
    when the file cannot be read or ``out`` written.
    """
    digest_gz, digest_out, size = hashlib.sha256(), hashlib.sha256(), 0
    inflate = zlib.decompressobj(wbits=31)  # one gzip member, as GzipFile writes it

    def emit(piece: bytes) -> None:
        digest_out.update(piece)
        if out is not None:
            out.write(piece)

    try:
        with open(gz, "rb") as fin:
            for chunk in iter(lambda: fin.read(_CHUNK), b""):
                digest_gz.update(chunk)
                size += len(chunk)
                if inflate.eof:
                    raise BackupError("compressed copy has data after its end")
                data = chunk
                while not inflate.eof:
                    piece = inflate.decompress(data, _CHUNK)
                    emit(piece)
                    data = inflate.unconsumed_tail
                    if not data and len(piece) < _CHUNK:
                        break  # this chunk is spent and nothing is held back
            emit(inflate.flush())
    except zlib.error as exc:
        raise BackupError(f"compressed copy is unreadable: {exc}") from exc
    if not inflate.eof or inflate.unused_data:
        raise BackupError("compressed copy is truncated or has trailing data")
    return size, digest_gz.hexdigest(), digest_out.hexdigest()


def _publish(gz_tmp: Path, dest: Path, manifest: dict) -> str:
    """Give the verified gzip its name, re-check it, then acknowledge it with its manifest.

    Returns the sha256 of the manifest bytes written, for the check record.

    The file under its final name must hash to the digest that was verified,
    so nothing that happened to it since verification gets acknowledged. The
    manifest is written last, after the rename is durable; until it is, the
    copy does not count. If any step fails, both files go and the caller
    raises before rotating.
    """
    manifest_path = _manifest_path(dest)
    manifest_tmp = _private_temp(dest.parent, manifest["db_id"], ".ok.tmp")
    try:
        os.replace(gz_tmp, dest)
        _fsync_dir(dest.parent)
        if dest.stat().st_size != manifest["size"] or _sha256(dest) != manifest["sha256"]:
            raise BackupError(f"{dest.name} changed after verification; not acknowledged")
        data = json.dumps(manifest).encode()
        with open(manifest_tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(manifest_tmp, manifest_path)
        _fsync_dir(dest.parent)
        return hashlib.sha256(data).hexdigest()
    except BaseException:
        manifest_tmp.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)
        dest.unlink(missing_ok=True)
        raise


def _rotate(
    backup_dir: Path, db_id: str, keep: int, just_published: Path, protect: frozenset[Path] = frozenset()
) -> None:
    """Keep the copy just published plus the newest ``keep - 1`` others; delete the rest.

    Only a copy with a recorded good check (:func:`last_verified`) is deleted, so
    a copy verification flagged in an earlier run is never rotated away.

    Only acknowledged copies of this archive are candidates, and the one just
    published never is, whatever its stamp says (a clock set back cannot rotate
    it out). A failure here leaves extra copies, never fewer: it is logged and
    does not fail the backup.
    """
    try:
        others = [c for c in list_backups(backup_dir, db_id) if c.path != just_published]
    except OSError as exc:
        log.error("could not list old backups to rotate (the new copy is safe): %s", exc)
        return
    # Only copies with a recorded good check count toward ``keep`` or are deleted.
    # One without (verification could not read it, found a mismatch it could not
    # set aside, or it predates records) or a protected one is kept outside the
    # budget until a check succeeds: an extra copy is the safe side, and it must
    # not take the place of a good one.
    checked = []
    for c in others:
        if c.path in protect or last_verified(c.path, c.sha256) is None:
            log.warning("keeping %s outside rotation: its bytes have no recorded good check", c.path.name)
        else:
            checked.append(c)
    surplus = checked[: max(len(checked) - (keep - 1), 0)]
    for old in surplus:
        try:
            old.path.unlink()
            _manifest_path(old.path).unlink(missing_ok=True)
            _verified_path(old.path).unlink(missing_ok=True)
            log.info("rotated out old backup %s", old.path.name)
        except OSError as exc:
            log.error("could not rotate out %s (the new copy is safe): %s", old.path.name, exc)


def _manifest_digest(copy: Path) -> str | None:
    """sha256 of ``copy``'s manifest file as it is on disk, or None if it cannot be read."""
    try:
        return hashlib.sha256(_manifest_path(copy).read_bytes()).hexdigest()
    except OSError:
        return None


def last_verified(copy: Path, sha256: str) -> datetime | None:
    """When ``copy`` was last checked in full and matched ``sha256``, or None if never recorded.

    A check covers the copy and its manifest together: a record for another
    digest (a copy replaced under the same name), for another manifest (one
    rewritten or damaged since), or one that cannot be read counts as none, so
    the copy is due.
    """
    return _recorded_check(copy, sha256, _manifest_digest(copy))


def _recorded_check(copy: Path, sha256: str, manifest_sha256: str | None) -> datetime | None:
    """When ``copy`` (``sha256``) with the manifest ``manifest_sha256`` was last checked, if ever."""
    if manifest_sha256 is None:
        return None
    try:
        record = json.loads(_verified_path(copy).read_text())
        if record.get("sha256") != sha256 or record.get("manifest_sha256") != manifest_sha256:
            return None
        return datetime.strptime(record["verified_at"], _VERIFIED_FORMAT).replace(tzinfo=timezone.utc)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _record_verified(copy: Path, sha256: str, manifest_sha256: str, now: datetime | None = None) -> None:
    """Record that ``copy`` (``sha256``) and its manifest (``manifest_sha256``) were checked."""
    now = now or datetime.now(timezone.utc)
    tmp = _private_temp(copy.parent, _BACKUP_RE.match(copy.name)["db_id"], ".verified.tmp")
    try:
        tmp.write_text(json.dumps({
            "verified_at": now.strftime(_VERIFIED_FORMAT),
            "sha256": sha256,
            "manifest_sha256": manifest_sha256,
        }))
        os.replace(tmp, _verified_path(copy))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def bad_backups(backup_dir: Path, db_id: str | None = None) -> list[Path]:
    """Copies set aside by :func:`verify_backups` (manifest renamed to ``.ok.bad``), by name."""
    if not backup_dir.is_dir():
        return []
    bad = []
    for path in backup_dir.iterdir():
        m = _BACKUP_RE.match(path.name)
        if m and (db_id is None or m["db_id"] == db_id):
            if path.with_name(path.name + _MANIFEST_SUFFIX + _BAD_SUFFIX).exists():
                bad.append(path)
    return sorted(bad)


@dataclass(frozen=True)
class VerifyResult:
    """What one :func:`verify_backups` run did."""

    matched: list[Path]
    bad: list[Path]
    unreadable: list[Path]
    skipped: list[Path]


def _set_aside(backup_dir: Path, copy: Path, why: str) -> None:
    """Rename ``copy``'s manifest to ``.ok.bad`` so it stops counting; nothing is deleted.

    The record goes first, so a failed rename does not leave the copy looking
    freshly checked; the rename is tried even if that fails, and once it
    succeeds the copy no longer counts whatever the record says. A failed
    rename raises, and the caller stops before any backup or rotation.
    """
    manifest_path = _manifest_path(copy)
    try:
        _verified_path(copy).unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not remove the check record of %s: %s", copy.name, exc)
    os.replace(manifest_path, manifest_path.with_name(manifest_path.name + _BAD_SUFFIX))
    _fsync_dir(backup_dir)
    log.error("backup %s: %s; set aside as %s%s, not deleted", copy.name, why, manifest_path.name, _BAD_SUFFIX)


# SQLite primary result codes for "could not read or open the file" (not "the file is wrong").
_SQLITE_IOERR, _SQLITE_CANTOPEN = 10, 14


def _is_io_error(exc: BaseException) -> bool:
    """True when SQLite failed to read or open the file, not when it found the file wrong."""
    for err in (exc, exc.__cause__):
        code = getattr(err, "sqlite_errorcode", None)
        if isinstance(err, sqlite3.Error) and code is not None and code & 0xFF in (_SQLITE_IOERR, _SQLITE_CANTOPEN):
            return True
    return False


def _check_copy(copy: Path, db_id: str, manifest: dict, *, full: bool) -> str | None:
    """Why ``copy`` would not restore as its manifest says, or None when it would.

    Always: its bytes hash to the manifest's sha256 and decompress to its
    snapshot digest, in one read. ``full`` also decompresses it to a private
    temp file next to it and runs restore's checks on that snapshot, which
    must hold the manifest's state and generation. A read or write error
    raises ``OSError``: it is not proof the copy changed.
    """
    tmp = _private_temp(copy.parent, db_id, ".db.tmp") if full else None
    try:
        try:
            if tmp is None:
                _size, digest, raw_digest = _gz_digests(copy)
            else:
                with open(tmp, "wb") as out:
                    _size, digest, raw_digest = _gz_digests(copy, out)
        except BackupError:
            return "its bytes no longer match its manifest"
        if digest != manifest["sha256"]:
            return "its bytes no longer match its manifest"
        if raw_digest != manifest["snapshot_sha256"]:
            # restore checks what it decompresses to against this digest
            return "it no longer decompresses to the snapshot its manifest records"
        if tmp is None:
            return None
        version = _user_version(tmp)
        if version is not None and version != _SCHEMA_VERSION:
            # restore refuses it too: it needs the funes version that made it
            return f"its snapshot has schema version {version} and this funes restores {_SCHEMA_VERSION}"
        try:
            state = _verify_snapshot(tmp, db_id)
        except (BackupError, sqlite3.Error) as exc:
            if _is_io_error(exc):
                raise OSError(errno.EIO, f"reading the unpacked snapshot failed: {exc}") from exc
            return f"its snapshot fails the restore checks ({exc})"
        if (state.state, state.generation) != (manifest["state"], manifest["generation"]):
            return "it holds another state than its manifest records"
        return None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def verify_backups(
    backup_dir: Path,
    db_id: str,
    *,
    due_after: timedelta | None = None,
    now: datetime | None = None,
) -> VerifyResult:
    """Hash ``db_id``'s published copies again and compare them with their manifests.

    A copy counts as published when its manifest is valid and its size matches,
    so a same-size corruption (one flipped byte) would still count; this is the
    check that catches it. A mismatch renames the manifest to ``.ok.bad``: the
    copy stops counting for the pending check and rotation, so the next backup
    makes a new one, and nothing is deleted. A copy whose manifest no longer fits
    it (a truncated copy, another generation than its name, unparsable) is set
    aside the same way: it already stopped counting. A copy that cannot be read is
    reported and left as it is: a read error is not proof the bytes changed.

    ``due_after``: only copies not verified within that long (or never, or
    stamped in the future) are hashed; None hashes them all. Holds the backup
    lock, so no copy is published or rotated meanwhile. A copy that could not
    be read loses its record, so it is due again; pass ``unreadable`` to
    :func:`backup` as ``protect`` so rotation does not delete it meanwhile.
    """
    now = now or datetime.now(timezone.utc)
    matched: list[Path] = []
    bad: list[Path] = []
    unreadable: list[Path] = []
    skipped: list[Path] = []
    try:
        if not stat.S_ISDIR(os.stat(backup_dir).st_mode):
            raise BackupError(f"{backup_dir} is not a directory")
    except FileNotFoundError:
        return VerifyResult(matched, bad, unreadable, skipped)  # no copy made yet
    with _backup_lock(backup_dir):
        for path in sorted(backup_dir.iterdir()):
            m = _BACKUP_RE.match(path.name)
            if not m or m["db_id"] != db_id:
                continue
            try:
                # strict: a manifest or copy that cannot be read is reported, never taken as "no copy"
                manifest, manifest_bytes = _load_manifest(path, db_id, strict=True)
                if manifest is None:
                    # No manifest: not published, or already set aside. One that no
                    # longer fits its copy (truncated, another generation, unparsable)
                    # already stopped counting: set it aside below, so it is reported.
                    misfit = _manifest_path(path).exists()
                    if not misfit:
                        continue
                    problem = None
                else:
                    misfit = False
                    # The manifest bytes this run read, parsed and will record: one read.
                    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
                    when = _recorded_check(path, manifest["sha256"], manifest_sha256)
                    if due_after is not None and when is not None and timedelta(0) <= now - when < due_after:
                        skipped.append(path)
                        continue
                    # A manifest with no check of its own (new to this funes, rewritten,
                    # or its record lost) is proven against the snapshot itself.
                    problem = _check_copy(path, db_id, manifest, full=when is None)
            except OSError as exc:
                log.error("could not read backup %s to verify it (left as it is): %s", path.name, exc)
                # Due again next run; the caller keeps it out of rotation meanwhile.
                _verified_path(path).unlink(missing_ok=True)
                unreadable.append(path)
                continue
            # Outside the read handler: a failed set-aside raises and stops the run
            # before any backup or rotation, whichever way the copy failed.
            if misfit:
                _set_aside(backup_dir, path, "its manifest no longer matches it (size, generation or format)")
                bad.append(path)
                continue
            if problem is not None:
                _set_aside(backup_dir, path, problem)
                bad.append(path)
                continue
            try:
                _record_verified(path, manifest["sha256"], manifest_sha256, now)
            except OSError as exc:
                log.warning("%s matched, but the check could not be recorded: %s", path.name, exc)
            matched.append(path)
    return VerifyResult(matched, bad, unreadable, skipped)


def backup(
    db_path: Path = DEFAULT_DB,
    backup_dir: Path | None = None,
    keep: int = 3,
    *,
    protect: Iterable[Path] = (),
) -> Path:
    """Snapshot the archive, verify it, publish it atomically, then rotate.

    The source is opened read-only, so a wrong path fails instead of creating
    an empty database. The snapshot (``VACUUM INTO``, consistent even while a
    sync runs) is written to a private temp file in the destination, hashed,
    and must pass ``integrity_check``, the schema and identity checks and a
    full-text query; its gzip must decompress to the hashed bytes. Only then is
    it renamed into place and acknowledged with a manifest, and only then are
    older copies of the same archive rotated out. Any failure before that
    raises and leaves every earlier copy in place.
    """
    if keep < 1:
        raise BackupError(f"keep must be at least 1, got {keep}")
    db_path = Path(db_path)
    backup_dir = backup_dir if backup_dir is not None else resolve_backup_dir()
    _private_dir(backup_dir)

    with _backup_lock(backup_dir):
        source = _open_archive_ro(db_path)
        try:
            db_id = _archive_state(source, str(db_path)).db_id
            # Leftovers of an interrupted run of this archive; the lock rules out a live one.
            for stale in backup_dir.glob(f".funes-{db_id}-*.tmp"):
                log.warning("removing leftover from an interrupted backup: %s", stale.name)
                stale.unlink()
            log.info("backing up %s (db_id %s) to %s", db_path, db_id, backup_dir)
            raw = _private_temp(backup_dir, db_id, ".db.tmp")
            gz_tmp: Path | None = None
            try:
                try:
                    source.execute("VACUUM INTO ?", (str(raw),))
                except sqlite3.Error as exc:
                    raise BackupError(f"snapshot of {db_path} failed: {exc}") from exc
                finally:
                    source.close()
                raw_sha256 = _sha256(raw)
                snapshot = _verify_snapshot(raw, db_id)
                gz_tmp = _private_temp(backup_dir, db_id, ".gz.tmp")
                compressed = _compress_verified(raw, gz_tmp, raw_sha256)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                dest = backup_dir / f"funes-{db_id}-{stamp}-g{snapshot.generation}.db.gz"
                if dest.exists():
                    raise BackupError(f"{dest.name} already exists")
                manifest = {
                    "db_id": db_id,
                    "generation": snapshot.generation,
                    "state": snapshot.state,
                    "size": compressed.size,
                    "sha256": compressed.sha256,
                    "snapshot_sha256": raw_sha256,
                }
                manifest_sha256 = _publish(gz_tmp, dest, manifest)
                gz_tmp = None
                try:
                    # _publish hashed it under its name, compression proved what it
                    # decompresses to, and the snapshot passed every restore check
                    _record_verified(dest, manifest["sha256"], manifest_sha256)
                except OSError as exc:
                    log.warning("could not record the verification of %s; it is re-checked next sync: %s",
                                dest.name, exc)
            finally:
                raw.unlink(missing_ok=True)
                if gz_tmp is not None:
                    gz_tmp.unlink(missing_ok=True)
        finally:
            source.close()

        _rotate(backup_dir, db_id, keep, dest, frozenset(protect))
    log.info(
        "backup written and verified: %s (generation %d, %.1f MB)",
        dest, snapshot.generation, manifest["size"] / 1_048_576,
    )
    return dest


def _user_version(path: Path) -> int | None:
    """SQLite ``user_version`` of ``path`` read-only, or None if it is not readable."""
    try:
        conn = sqlite3.connect(_ro_uri(path), uri=True)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return None


class PublishedNotSynced(BackupError):
    """The restored archive is in place and verified, but its directory entry may not be durable."""

    def __init__(self, target: Path, reason: OSError):
        self.target, self.reason = target, reason
        super().__init__(
            f"{target} was written and verified, but its directory could not be synced ({reason}); "
            f"check it with FUNES_DB={shlex.quote(str(target))} funes stats before restoring again"
        )


def restore(copy: Path, dest_dir: Path, *, live_db: Path | tuple[Path, ...]) -> Path:
    """Restore a verified backup copy into ``dest_dir/funes.db``; never touches the live archive.

    The copy needs its manifest, with the snapshot digest, and its size and
    sha256 must match it. It is decompressed to a private temp file in
    ``dest_dir``, gets the same checks a backup gets (``integrity_check``,
    tables, schema version, ``db_id``, a full-text query) and must be in the
    manifest's state; then the temp file itself must hash to the snapshot the
    backup verified. Only then is it linked to its final name, which fails
    rather than replace a file already there. ``live_db`` (the configured
    archive, or every path the default could pick) is never written: a
    destination that is one of them, or under one, is refused even when
    nothing exists there right now.
    Switching the live archive to the copy is left to the user (README, "Restore").
    """
    # One canonical directory for every check and write: "missing/../x" must not
    # be judged as one path and written as another.
    copy, dest_dir = Path(copy), Path(dest_dir).resolve()
    m = _BACKUP_RE.match(copy.name)
    if m is None:
        raise BackupError(f"{copy.name} is not a funes backup name (funes-<db_id>-<stamp>-g<n>.db.gz)")
    db_id = m["db_id"]
    manifest = _read_manifest(copy, db_id)
    if manifest is None:
        raise BackupError(
            f"{copy.name} has no valid manifest ({copy.name}{_MANIFEST_SUFFIX}, with its snapshot digest) "
            "or its size no longer matches it"
        )
    expected = manifest["snapshot_sha256"]
    if _sha256(copy) != manifest["sha256"]:
        raise BackupError(f"{copy.name} does not match the sha256 in its manifest")
    target = dest_dir / "funes.db"
    for live in (live_db,) if isinstance(live_db, (str, os.PathLike)) else live_db:
        live = Path(live).resolve()
        if target == live or live == dest_dir or live in dest_dir.parents:
            raise BackupError(
                f"{dest_dir} is or holds the live archive path {live}; restore into another directory"
            )
    for existing in (target, *(Path(f"{target}{s}") for s in _SIDECARS)):
        if existing.exists() or existing.is_symlink():
            raise BackupError(f"{existing} already exists; restore into a new directory")
    _private_dir(dest_dir)

    raw = _private_temp(dest_dir, db_id, ".db.tmp")
    try:
        digest = hashlib.sha256()
        try:
            with gzip.open(copy, "rb") as fin, open(raw, "wb") as out:
                for chunk in iter(lambda: fin.read(_CHUNK), b""):
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
        except (OSError, EOFError, zlib.error) as exc:
            raise BackupError(f"{copy.name} cannot be decompressed: {exc}") from exc
        if digest.hexdigest() != expected:
            raise BackupError(f"{copy.name} does not decompress to the snapshot its backup verified")
        version = _user_version(raw)
        if version is not None and version != _SCHEMA_VERSION:
            raise BackupError(
                f"{copy.name} has schema version {version} and this funes reads {_SCHEMA_VERSION}: "
                "restore it with the funes version that made it"
            )
        state = _verify_snapshot(raw, db_id)
        if (state.state, state.generation) != (manifest["state"], manifest["generation"]):
            raise BackupError(f"{copy.name} holds another state than its manifest records")
        if _sha256(raw) != expected:  # the bytes about to be published, after every check
            raise BackupError("the restored file changed after it was verified; nothing published")
        try:
            os.link(raw, target)  # never replaces: fails if the name was taken meanwhile
        except FileExistsError as exc:
            raise BackupError(f"{target} already exists; restore into a new directory") from exc
        try:
            _fsync_dir(dest_dir)
        except OSError as exc:
            raise PublishedNotSynced(target, exc) from exc
    finally:
        raw.unlink(missing_ok=True)
    log.info("restored %s (generation %d) to %s, verified", copy.name, state.generation, target)
    return target
