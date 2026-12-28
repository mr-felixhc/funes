"""``funes demo``: a recovery demo on synthetic transcripts, in a throwaway directory.

It never reads or writes a real profile, archive, backup directory or timer:
every path it uses is under the directory it is given. Each step checks the
claim it prints and raises ``DemoError`` if the claim does not hold, so the
demo is also a test of the behaviour it shows (tests/test_demo.py runs it).
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from funes import archiver

PROJECT = "-home-demo-shop"
REASON_SESSION = "11111111-1111-4111-8111-111111111111"
DUMP_SESSION = "22222222-2222-4222-8222-222222222222"
REASON = (
    "Decision: move the session cache from Memcached to Redis. Memcached evicts keys "
    "under memory pressure, and every deploy logged people out; Redis keeps sessions "
    "until their TTL ends."
)
QUESTION = "why did we move the session cache to Redis?"
QUERY = "session AND cache AND redis"


class DemoError(RuntimeError):
    """A step of the demo did not show what it claims."""


@dataclass
class DemoResult:
    """What each step established, for the test and for the summary line."""

    steps: list[str] = field(default_factory=list)
    reason_seq: int | None = None
    restored_seq: int | None = None
    good_copy: Path | None = None


def _record(role: str, text: str, minute: int) -> str:
    return json.dumps({
        "type": role,
        "cwd": "/home/demo/shop",
        "timestamp": f"2026-11-03T10:{minute:02d}:00Z",
        "message": {"role": role, "content": text},
    })


def _dump() -> str:
    config = {
        "cache": {"backend": "redis", "redis_url": "redis://cache:6379/0", "session_ttl": 86400},
        "session": {"store": "redis", "cookie": "shop_session", "redis_prefix": "sess:"},
        "workers": [{"name": f"web-{i}", "redis_pool": 16, "cache": "redis"} for i in range(8)],
    }
    return json.dumps(config, indent=2)  # a tool result, as Claude Code records it


def _check(condition: bool, claim: str) -> None:
    if not condition:
        raise DemoError(f"the demo did not show: {claim}")


def _find_reason(db: Path) -> tuple[str, int, str]:
    """The reason, as recall returns it among its top sessions (whole messages, not snippets)."""
    for found in archiver.recall(db, QUERY, sessions=3, per_session=3):
        for message in found.messages:
            if message.text == REASON:
                return found.session_id, message.seq, message.text
    raise DemoError("the demo did not show: recall returns the message that holds the reason")


def _corrupt(db: Path) -> None:
    """Overwrite the root page of ``messages``: what a failing disk does to a file."""
    conn = sqlite3.connect(db)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'messages'").fetchone()[0]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    with open(db, "r+b") as f:
        f.seek((root - 1) * page_size)
        f.write(b"\xff" * page_size)


def _sync(db: Path, roots: dict[str, Path]) -> archiver.SyncStats:
    stats = archiver.sync(db, roots)
    _check((stats.failed_files, stats.bad_lines) == (0, 0), "every sync archives every file")
    return stats


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _texts(db: Path, session_id: str) -> list[str]:
    conn = archiver.open_archive(db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (session_id,))]
    finally:
        conn.close()


def run(workdir: Path, say: Callable[[str], None] = print) -> DemoResult:
    """Run every step under ``workdir`` (which must be empty or missing)."""
    workdir = Path(workdir).resolve()  # restore returns canonical paths; compare like with like
    workdir.mkdir(parents=True, exist_ok=True)
    if any(workdir.iterdir()):
        raise DemoError(f"{workdir} is not empty")
    root = workdir / "claude" / "projects"
    project = root / PROJECT
    project.mkdir(parents=True)
    roots = {"personal": root}
    db = workdir / "archive" / "funes.db"
    backups = workdir / "backups"
    restored_dir = workdir / "restored"
    result = DemoResult()

    quiet = logging.getLogger("funes")
    level = quiet.level
    quiet.setLevel(logging.WARNING)  # the demo prints its own story
    try:
        say(f"funes demo in {workdir} (synthetic transcripts; nothing outside this directory is read or written)\n")

        say("1. A decision found whole, next to a config dump that matches as well")
        reason_file = project / f"{REASON_SESSION}.jsonl"
        reason_file.write_text(
            _record("user", "Deploys keep logging everyone out. What do we do about the session cache?", 0)
            + "\n" + _record("assistant", REASON, 1) + "\n"
        )
        (project / f"{DUMP_SESSION}.jsonl").write_text(
            _record("user", "print the cache config", 5) + "\n" + _record("assistant", _dump(), 6) + "\n"
        )
        _sync(db, roots)
        hits = archiver.search(db, QUERY)
        _check({h.session_id for h in hits} == {REASON_SESSION, DUMP_SESSION}, "search finds both sessions")
        say(f"   search {QUERY!r}: {len(hits)} sessions, one holds the reason, one a config dump")
        say("   search shows one snippet per session; the dump is as good a match as the reason")
        session, seq, text = _find_reason(db)
        _check(session == REASON_SESSION, "recall finds the reason in its session")
        say(f"   recall reads whole messages: session {session[:8]}, message {seq}:")
        say(f"     {text[:76]}...")
        result.reason_seq = seq
        result.steps.append("decision found")

        say("\n2. A record split across two syncs is archived once")
        line = _record("user", "Ship it on Thursday.", 2)
        with reason_file.open("a") as f:
            f.write(line[: len(line) // 2])  # Claude Code is still writing this line
        first = _sync(db, roots)
        with reason_file.open("a") as f:
            f.write(line[len(line) // 2 :] + "\n")
        second = _sync(db, roots)
        texts = _texts(db, REASON_SESSION)
        count = len(texts)
        _check((first.messages, second.messages) == (0, 1), "the half-written line waits for its end")
        _check(texts.count("Ship it on Thursday.") == 1 and count == 3, "the split record counts once")
        say(f"   sync with half a line: {first.messages} new messages; after it ends: {second.messages}; "
            f"session holds {count}")
        result.steps.append("split record once")

        say("\n3. The transcript is deleted (Claude Code's ~30-day cleanup)")
        reason_file.unlink()
        _sync(db, roots)
        session, seq, text = _find_reason(db)
        _check((session, seq) == (REASON_SESSION, result.reason_seq), "the deleted session is still found")
        say(f"   {reason_file.name} is gone from disk; recall still returns session {session[:8]}, "
            f"message {seq}")
        result.steps.append("found after delete")

        say("\n4. Back up, restore into another folder, ask again")
        copy = archiver.backup(db, backups, keep=3)
        restored = archiver.restore(copy, restored_dir, live_db=db)
        r_session, r_seq, r_text = _find_reason(restored)
        _check((r_session, r_seq, r_text) == (session, seq, text), "the restored copy gives the same answer")
        say(f"   backup {copy.name[:22]}... verified; restored to {restored.relative_to(workdir)}")
        say(f"   recall on the restored copy: session {r_session[:8]}, message {r_seq}, same text")
        result.restored_seq = r_seq
        result.good_copy = copy
        result.steps.append("same answer after restore")

        say("\n5. A backup of a damaged archive fails and keeps the last good copy")
        before = (_digest(copy), _digest(archiver._manifest_path(copy)))
        _corrupt(db)
        try:
            archiver.backup(db, backups, keep=1)
        except archiver.BackupError as exc:
            _check("malformed" in str(exc) or "integrity_check" in str(exc), "the damage is what is refused")
            say(f"   backup refused: {exc}")
        else:
            raise DemoError("the demo did not show: a damaged archive is refused")
        kept = [c.path for c in archiver.list_backups(backups)]
        after = (_digest(copy), _digest(archiver._manifest_path(copy)))
        _check(kept == [copy] and after == before, "the last good copy is kept, byte for byte")
        say(f"   still in {backups.relative_to(workdir)}: {copy.name[:22]}... (keep=1 did not rotate it)")
        result.steps.append("good copy kept")

        say(f"\nAll {len(result.steps)} steps held.")
        return result
    finally:
        quiet.setLevel(level)

