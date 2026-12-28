"""A malformed FTS5 query must not degrade into a silent empty result.

A query like `replica AND (read-only OR readonly) AND demo` used to return "no
matches" with exit 0, while the quoted variant found the session. The
literal-phrase fallback swallowed the parse failure and
turned a good search into a false negative — the caller concludes "nothing in
the corpus" and stops looking.
"""


import pytest

from funes.archiver import connect, sanitize_fts_query, search


def _db(tmp_path, texts):
    db = tmp_path / "f.db"
    conn = connect(db)
    conn.execute(
        "INSERT INTO sessions (id, source, project_slug, cwd, file_path, file_mtime,"
        " file_size, first_ts, last_ts, is_subagent, message_count, ingested_at) VALUES"
        " ('s1','personal','proj','/tmp','/tmp/s1.jsonl',0.0,0,"
        " '2026-07-14T10:00:00Z','2026-07-14T11:00:00Z',0,?,'2026-07-14T12:00:00Z')",
        (len(texts),),
    )
    for i, t in enumerate(texts):
        conn.execute(
            "INSERT INTO messages (session_id, source, seq, role, timestamp, text, raw)"
            " VALUES ('s1','personal',?,'user','2026-07-14T10:00:00Z',?,'{}')",
            (i, t),
        )
    conn.commit()
    conn.close()
    return db


def _sessions_db(tmp_path, texts):
    """One session per text, ids s1, s2, ..."""
    db = tmp_path / "f.db"
    conn = connect(db)
    for i, t in enumerate(texts, 1):
        conn.execute(
            "INSERT INTO sessions (id, source, project_slug, cwd, file_path, file_mtime,"
            " file_size, first_ts, last_ts, is_subagent, message_count, ingested_at) VALUES"
            " (?,'personal','proj','/tmp',?,0.0,0,"
            " '2026-07-14T10:00:00Z','2026-07-14T11:00:00Z',0,1,'2026-07-14T12:00:00Z')",
            (f"s{i}", f"/tmp/s{i}.jsonl"),
        )
        conn.execute(
            "INSERT INTO messages (session_id, source, seq, role, timestamp, text, raw)"
            " VALUES (?,'personal',0,'user','2026-07-14T10:00:00Z',?,'{}')",
            (f"s{i}", t),
        )
    conn.commit()
    conn.close()
    return db


def test_hyphenated_term_still_matches(tmp_path):
    """`read-only` unquoted is not FTS5 syntax, but the user's intent is obvious,
    and every operand of the boolean query still has to match."""
    db = _sessions_db(tmp_path, [
        "configurar la replica read-only para el entorno demo",  # s1: all of it
        "la base read-only del entorno demo",  # s2: no replica
        "la replica read-only de prod",  # s3: no demo
        "la replica del entorno demo",  # s4: neither read-only nor readonly
        "la replica readonly del entorno demo",  # s5: the other alternative
        "replica read write only demo",  # s6: read and only, but not the phrase read-only
    ])
    hits = search(db, "replica AND (read-only OR readonly) AND demo")
    assert {h.session_id for h in hits} == {"s1", "s5"}, "a hyphenated bare term must not silently return zero"


def test_boolean_structure_survives_sanitizing(tmp_path):
    """Sanitizing must quote the bad token, not collapse the query to a phrase."""
    db = _db(tmp_path, ["la replica read-only del entorno demo", "algo totalmente distinto"])
    hits = search(db, "read-only AND demo")
    assert len(hits) == 1
    # A literal-phrase fallback would have searched for the string
    # "read-only AND demo", which appears nowhere. Structure must be preserved.
    assert hits[0].hits >= 1


def test_unparseable_query_reports_instead_of_lying(tmp_path):
    """When nothing can rescue the query, say so — don't return an empty list."""
    db = _db(tmp_path, ["cualquier cosa"])
    with pytest.raises(ValueError, match="(?i)fts5|sintaxis|syntax"):
        search(db, 'AND OR NOT "')


def test_unbalanced_quote_is_recovered_not_raised(tmp_path):
    """A stray quote is a typo, not an unanswerable query — recover it.

    The old behaviour (literal-phrase fallback) returned [] here, which is the
    same false negative as the hyphen case: the term IS in the corpus.
    """
    db = _db(tmp_path, ["el pipe de redis broken otra vez"])
    hits = search(db, 'redis "broken')
    assert len(hits) == 1, "stray quote must not hide a real match"


@pytest.mark.parametrize("query", [
    "read-only AND (foo OR rep*)",
    "read-only AND (rep* OR foo)",
    "(read-only) AND rep*",
    "read-only AND (rep*)",
])
def test_a_prefix_next_to_a_parenthesis_stays_a_prefix(tmp_path, query):
    db = _sessions_db(tmp_path, ["la replica read-only del entorno demo", "read-only sin el otro termino"])
    assert {h.session_id for h in search(db, query)} == {"s1"}


def test_parentheses_split_from_the_words_they_touch():
    assert sanitize_fts_query("read-only AND (foo OR rep*)") == '"read-only" AND ( foo OR rep* )'
    assert sanitize_fts_query("(a-b)") == '( "a-b" )'
