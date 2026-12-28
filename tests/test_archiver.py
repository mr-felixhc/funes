import datetime as real_datetime
import gzip
import json
import os
import sqlite3

import pytest

from funes import archiver
from funes.archiver import (
    backup,
    connect,
    extract_refs,
    parse_ref_target,
    refs_lookup,
    search,
    sync,
)


class _FrozenDatetime:
    """Stand-in for archiver.datetime so two backups get distinct filenames."""

    strptime = staticmethod(real_datetime.datetime.strptime)

    @staticmethod
    def now(tz):
        return real_datetime.datetime(2030, 1, 1, tzinfo=tz)


def _write_session(root, slug, session_id, lines):
    project = root / slug
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{session_id}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


def _line(type_, text, ts, uuid):
    return json.dumps(
        {
            "type": type_,
            "uuid": uuid,
            "parentUuid": None,
            "timestamp": ts,
            "cwd": "/home/dev/projects/notes",
            "gitBranch": "main",
            "message": {"role": type_, "content": [{"type": "text", "text": text}]},
        }
    )


@pytest.fixture
def roots(tmp_path):
    personal = tmp_path / "personal"
    work = tmp_path / "work"
    personal.mkdir()
    work.mkdir()
    return {"personal": personal, "work": work}


def test_happy_path_both_sources_and_subagent(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write_session(
        roots["personal"],
        "-home-dev-projects-notes",
        "aaaa-1111",
        [
            _line("user", "hola claude", "2026-06-01T10:00:00Z", "u1"),
            _line("assistant", "hola, en que te ayudo", "2026-06-01T10:00:05Z", "a1"),
        ],
    )
    _write_session(
        roots["work"],
        "-home-dev-work-acme",
        "bbbb-2222",
        [_line("user", "migremos la base a postgres 17", "2026-06-02T09:00:00Z", "u2")],
    )
    sub_dir = roots["work"] / "-home-dev-work-acme" / "bbbb-2222" / "subagents"
    sub_dir.mkdir(parents=True)
    (sub_dir / "agent-deadbeef.jsonl").write_text(
        _line("assistant", "soy un subagente", "2026-06-02T09:01:00Z", "a2") + "\n"
    )

    stats = sync(db, roots)
    assert stats.ingested == 3
    assert stats.messages == 4
    assert stats.bad_lines == 0

    conn = sqlite3.connect(db)
    sources = dict(
        conn.execute("SELECT source, COUNT(*) FROM sessions GROUP BY source")
    )
    assert sources == {"personal": 1, "work": 2}

    sub = conn.execute(
        "SELECT parent_session_id, is_subagent FROM sessions WHERE id = 'agent-deadbeef'"
    ).fetchone()
    assert sub == ("bbbb-2222", 1)

    text = conn.execute(
        "SELECT text FROM messages WHERE session_id = 'aaaa-1111' AND seq = 0"
    ).fetchone()[0]
    assert text == "hola claude"


def test_malformed_line_is_skipped_not_fatal(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write_session(
        roots["personal"],
        "-proj",
        "cccc-3333",
        [
            _line("user", "antes", "2026-06-01T10:00:00Z", "u1"),
            "{esto no es json",
            _line("assistant", "despues", "2026-06-01T10:00:05Z", "a1"),
        ],
    )

    stats = sync(db, roots)
    assert stats.bad_lines == 1
    assert stats.messages == 2

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_changed_file_reingests_without_duplicates(tmp_path, roots):
    db = tmp_path / "funes.db"
    path = _write_session(
        roots["personal"],
        "-proj",
        "dddd-4444",
        [_line("user", "v1", "2026-06-01T10:00:00Z", "u1")],
    )
    assert sync(db, roots).ingested == 1
    assert sync(db, roots).unchanged == 1  # second pass: no work

    lines = path.read_text() + _line("assistant", "v2", "2026-06-01T10:01:00Z", "a1") + "\n"
    path.write_text(lines)
    assert sync(db, roots).ingested == 1

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
    assert (
        conn.execute("SELECT message_count FROM sessions WHERE id = 'dddd-4444'").fetchone()[0]
        == 2
    )


def test_search_finds_session_and_survives_reingest(tmp_path, roots):
    db = tmp_path / "funes.db"
    path = _write_session(
        roots["work"],
        "-home-dev-work-acme",
        "ffff-6666",
        [_line("user", "subi el retry timeout de memcached a 30s", "2026-06-03T10:00:00Z", "u1")],
    )
    _write_session(
        roots["personal"],
        "-home-dev-projects-notes",
        "gggg-7777",
        [_line("user", "hablemos de borges", "2026-06-04T10:00:00Z", "u2")],
    )
    sync(db, roots)

    hits = search(db, "memcached AND timeout")
    assert [h.session_id for h in hits] == ["ffff-6666"]
    assert ">>>memcached<<<" in hits[0].snippet
    assert search(db, "memcached", source="personal") == []

    # re-ingest must not leave stale FTS rows behind (delete trigger)
    path.write_text(_line("user", "ahora hablamos de redis", "2026-06-03T11:00:00Z", "u3") + "\n")
    sync(db, roots)
    assert search(db, "memcached") == []
    assert [h.session_id for h in search(db, "redis")] == ["ffff-6666"]

    # unbalanced quotes must not crash — the bad token is quoted, the rest kept
    assert search(db, 'redis "broken') == []


def test_extract_refs_urls_shorthand_and_noise():
    text = (
        "cerremos https://github.com/acmeCorp/acme-metrics/issues/10 via "
        "https://github.com/acmeCorp/acme-metrics/pull/23#issuecomment-123, "
        "tambien acmeCorp/acme-metrics#10 y AcmeCorp/Acme-Metrics#10 "
        "(case dedupes), bare #99 se ignora, y "
        "registry.example.com/acme-images/service:abc no es ref"
    )
    assert extract_refs(text) == {
        ("acmecorp/acme-metrics", "issues", 10),
        ("acmecorp/acme-metrics", "pull", 23),
        ("acmecorp/acme-metrics", "shorthand", 10),
    }
    assert extract_refs("") == set()
    assert extract_refs("sin referencias aca") == set()


def test_refs_ingest_lookup_and_reingest(tmp_path, roots):
    db = tmp_path / "funes.db"
    path = _write_session(
        roots["work"],
        "-home-dev-work-acme",
        "rrrr-8888",
        [
            _line(
                "user",
                "mira https://github.com/acmeCorp/acme-metrics/issues/10",
                "2026-06-10T10:00:00Z",
                "u1",
            ),
            _line(
                "assistant",
                "eso salio en acmeCorp/acme-metrics#23",
                "2026-06-10T10:00:05Z",
                "a1",
            ),
        ],
    )
    _write_session(
        roots["personal"],
        "-proj",
        "ssss-9999",
        [_line("user", "nada de github aca", "2026-06-10T11:00:00Z", "u2")],
    )
    sync(db, roots)

    # URL target and shorthand target resolve to the same session
    for target in (
        "https://github.com/acmeCorp/acme-metrics/issues/10",
        "acmeCorp/acme-metrics#10",
        "acmecorp/acme-metrics#10",
    ):
        hits = refs_lookup(db, target)
        assert [h.session_id for h in hits] == ["rrrr-8888"], target

    assert refs_lookup(db, "acmeCorp/acme-metrics#10", source="personal") == []
    assert refs_lookup(db, "acmeCorp/otro-repo#10") == []
    with pytest.raises(ValueError):
        refs_lookup(db, "esto no es un target")

    # re-ingest without the refs must not leave stale rows
    path.write_text(_line("user", "ya sin refs", "2026-06-10T12:00:00Z", "u3") + "\n")
    sync(db, roots)
    assert refs_lookup(db, "acmeCorp/acme-metrics#10") == []
    assert refs_lookup(db, "acmeCorp/acme-metrics#23") == []


def test_refs_backfill_migration_from_v2(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write_session(
        roots["personal"],
        "-proj",
        "tttt-0000",
        [_line("user", "ver example-org/example-repo#123", "2026-06-09T10:00:00Z", "u1")],
    )
    sync(db, roots)

    # simulate a pre-refs database: drop the rows and rewind user_version
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM refs")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    connect(db).close()  # migration runs here
    hits = refs_lookup(db, "example-org/example-repo#123")
    assert [h.session_id for h in hits] == ["tttt-0000"]


def test_backup_is_restorable_and_rotates(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    backup_dir = tmp_path / "backups"
    _write_session(
        roots["personal"],
        "-proj",
        "eeee-5555",
        [_line("user", "para la posteridad", "2026-06-01T10:00:00Z", "u1")],
    )
    sync(db, roots)

    first = backup(db, backup_dir, keep=1)
    assert first.exists()

    # the gz must decompress to a queryable sqlite db
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(first.read_bytes()))
    conn = sqlite3.connect(restored)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1

    # different timestamp so the filename differs, then keep=1 must rotate
    monkeypatch.setattr("funes.archiver.datetime", _FrozenDatetime)
    second = backup(db, backup_dir, keep=1)
    remaining = list(backup_dir.glob("funes-*.db.gz"))
    assert remaining == [second]
    assert not first.exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://notgithub.com/acme/shop/issues/7",
        "https://evilwww.github.com/acme/shop/issues/7",
        "https://foo.www.github.com/acme/shop/issues/7",
        "https://example.org/github.com/acme/shop/issues/7",
        "https://github.com.example.org/acme/shop/issues/7",
        "user@github.com/acme/shop/issues/7",
        "https://example.org/redirect=github.com/acme/shop/issues/7",
        "https://example.org/?to=github.com/acme/shop/issues/7",
        "https://example.org/?q=see+github.com/acme/shop/issues/7",
        "https://example.org/abc;github.com/acme/shop/issues/7",
        "see:github.com/acme/shop/issues/7",
        "https://example.org/acme/shop#7",
        "example.org/acme/shop#7",
        "https://github.com/acme/shop/issues/7draft",
        "https://github.com/acme/shop/pull/7_x",
        "https://example.org/redirect=acme/shop#7",
        "https://example.org/?q=acme/shop#7",
        "KEY=acme/shop#7",
        "acme/shop#7=todo",
        "acme/shop#7.zip",
        "https://example.org/?q=(acme/shop#7)",
    ],
)
def test_a_lookalike_host_is_no_ref(url):
    assert extract_refs(f"see {url} here") == set()
    with pytest.raises(ValueError):
        parse_ref_target(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/shop/issues/7",
        "https://www.github.com/acme/shop/issues/7",
        "https://GitHub.com/acme/shop/issues/7",
        "https://github.com:443/acme/shop/issues/7",
        "http://github.com/acme/shop/issues/7",
        "HTTPS://github.com/acme/shop/issues/7",
        "github.com/acme/shop/issues/7",
        "(github.com/acme/shop/issues/7)",
        "ISSUE_URL=https://github.com/acme/shop/issues/7",
        "[the issue](https://github.com/acme/shop/issues/7).",
        "<https://github.com/acme/shop/issues/7>",
        "\"https://github.com/acme/shop/issues/7\"",
        "https://github.com/acme/shop/issues/7#issuecomment-1",
    ],
)
def test_github_itself_in_every_form_is_a_ref(url):
    assert extract_refs(f"see {url} here") == {("acme/shop", "issues", 7)}
    assert parse_ref_target(url) == ("acme/shop", 7)


@pytest.mark.parametrize("number", [str(2**63), "9" * 25, "9" * 4301])
def test_a_number_sqlite_cannot_store_is_no_ref(number):
    assert extract_refs(f"acme/shop#{number} and github.com/acme/shop/issues/{number}") == set()
    with pytest.raises(ValueError):
        parse_ref_target(f"acme/shop#{number}")
    assert extract_refs(f"acme/shop#{2**63 - 1}") == {("acme/shop", "shorthand", 2**63 - 1)}


def test_a_number_sqlite_cannot_store_does_not_stop_the_file(tmp_path, roots):
    huge = "9" * 4301
    db = tmp_path / "funes.db"
    _write_session(
        roots["personal"],
        "-proj",
        "hhhh-1111",
        [
            _line("user", f"ver acme/shop#{huge}", "2026-06-11T10:00:00Z", "u1"),
            _line("user", "y acme/shop#7", "2026-06-11T10:00:01Z", "u2"),
        ],
    )
    stats = sync(db, roots)
    assert stats.failed_files == 0
    assert [h.session_id for h in refs_lookup(db, "acme/shop#7")] == ["hhhh-1111"]


def test_the_backfill_finds_a_url_with_a_port(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write_session(
        roots["personal"], "-proj", "pppp-0443",
        [_line("user", "ver https://github.com:443/acme/shop/issues/9", "2026-06-09T10:00:00Z", "u1")],
    )
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM refs")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    connect(db).close()  # backfill
    assert [h.session_id for h in refs_lookup(db, "acme/shop#9")] == ["pppp-0443"]


def test_a_pull_url_with_a_subpage_is_a_ref():
    assert extract_refs("see https://github.com/acme/shop/pull/7/files") == {("acme/shop", "pull", 7)}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_an_unreadable_transcript_folder_fails_the_sync(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write_session(roots["personal"], "-ok", "s-ok", [_line("user", "readable", "2026-06-09T10:00:00Z", "u1")])
    _write_session(roots["personal"], "-locked", "s-locked", [_line("user", "hidden", "2026-06-09T10:00:00Z", "u2")])
    locked = roots["personal"] / "-locked"
    locked.chmod(0)
    try:
        stats = sync(db, roots)
    finally:
        locked.chmod(0o700)
    assert stats.failed_files == 1  # reported, so the CLI exits 1
    assert stats.ingested == 1  # the readable session is still archived


def test_a_folder_removed_mid_sweep_is_not_a_failure(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    _write_session(roots["personal"], "-ok", "s-ok", [_line("user", "readable", "2026-06-09T10:00:00Z", "u1")])
    (roots["personal"] / "-gone").mkdir()
    real_scandir = os.scandir

    def scandir(path):
        if str(path).endswith("-gone"):
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_scandir(path)

    monkeypatch.setattr(archiver.os, "scandir", scandir)
    stats = sync(db, roots)
    assert (stats.failed_files, stats.ingested) == (0, 1)


def test_an_entry_whose_type_cannot_be_read_fails_the_sync(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    _write_session(roots["personal"], "-ok", "s-ok", [_line("user", "readable", "2026-06-09T10:00:00Z", "u1")])
    (roots["personal"] / "-ok" / "s-ok" / "subagents").mkdir(parents=True)
    real_scandir = os.scandir

    class Broken:
        def __init__(self, entry):
            self._entry = entry
            self.name, self.path = entry.name, entry.path

        def is_dir(self, follow_symlinks=True):
            raise OSError(5, "Input/output error")

    class Listing:
        def __init__(self, path):
            self._it = real_scandir(path)

        def __enter__(self):
            return (Broken(e) if e.name == "s-ok" else e for e in self._it)

        def __exit__(self, *exc):
            self._it.close()

    monkeypatch.setattr(archiver.os, "scandir", Listing)
    assert sync(db, roots).failed_files == 1


@pytest.mark.parametrize("text", ["see acme/shop#7.", "(acme/shop#7)", "**acme/shop#7**", "acme/shop#7, then"])
def test_shorthand_with_punctuation_around_it_is_a_ref(text):
    assert extract_refs(text) == {("acme/shop", "shorthand", 7)}


def test_refs_archived_under_an_older_rule_are_rebuilt(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write_session(roots["personal"], "-p", "s-old",
                   [_line("user", "https://example.org/acme/shop#7 and acme/tools#3", "2026-06-09T10:00:00Z", "u1")])
    sync(db, roots)
    conn = sqlite3.connect(db)
    # what the old rule stored: a false shorthand ref read from inside the URL
    conn.execute("INSERT INTO refs SELECT session_id, source, seq, 'acme/shop', 'shorthand', 7 FROM messages")
    conn.execute("DELETE FROM meta WHERE key = 'refs_rule'")
    before = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('generation', 'state')"))
    conn.commit()
    conn.close()
    (roots["personal"] / "-p" / "s-old.jsonl").unlink()  # the transcript is gone: only the archive can be fixed
    connect(db).close()
    assert refs_lookup(db, "acme/shop#7") == []
    assert [h.session_id for h in refs_lookup(db, "acme/tools#3")] == ["s-old"]
    conn = sqlite3.connect(db)
    after = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('generation', 'state')"))
    conn.close()
    assert after != before  # a new state: the next sync backs it up
    connect(db).close()
    conn = sqlite3.connect(db)
    assert dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('generation', 'state')")) == after
    conn.close()


def test_the_refs_rebuild_reads_past_an_embedded_nul(tmp_path, roots):
    db = tmp_path / "funes.db"
    text = "log\u0000 see acme/shop#7 https://github.com/acme/shop/issues/2"
    _write_session(roots["personal"], "-p", "s-nul", [_line("user", text, "2026-06-09T10:00:00Z", "u1")])
    sync(db, roots)
    assert len(refs_lookup(db, "acme/shop#7")) == 1 and len(refs_lookup(db, "acme/shop#2")) == 1
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM meta WHERE key = 'refs_rule'")
    conn.commit()
    conn.close()
    (roots["personal"] / "-p" / "s-nul.jsonl").unlink()
    connect(db).close()
    assert len(refs_lookup(db, "acme/shop#7")) == 1 and len(refs_lookup(db, "acme/shop#2")) == 1
