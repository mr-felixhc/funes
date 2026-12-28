# funes

> «Más recuerdos tengo yo solo que los que habrán tenido todos los hombres
> desde que el mundo es mundo.» — Borges, *Funes el memorioso*

Claude Code deletes session transcripts after about 30 days. **funes** keeps
every one of them in a local SQLite archive, with full-text search that finds
the reason behind a decision, not just the config dump next to it.

```bash
uv run funes demo
```

Every `uv run funes ...` command here runs from the checkout; from anywhere
else, add `--project <checkout>` (`uv run --project ~/src/funes funes demo`).

The demo runs on synthetic transcripts in a temporary directory and removes it
afterwards (`--keep` leaves it). It never reads or writes your profiles,
archive or backups, and installs nothing. In five checked steps it shows a
decision found as a whole message while another session's config dump matches
the search as well; a record split across
two syncs archived once; the transcript deleted and the decision still
found; a backup restored into another folder giving the same answer with the
same session and message; and a backup of a damaged archive refused while the
last good copy stays.

[Leer en castellano](README.es.md).

## Ask one question three ways

```bash
uv run funes search "session AND cache AND redis"       # one snippet per session: where to look
uv run funes recall "session AND cache AND redis"       # whole messages from the top sessions: the answer
uv run funes refs owner/repo#123                         # sessions that mention an issue or PR
```

- `search` ranks one bm25 snippet per session. bm25 favours short, dense lines,
  so the best snippet is often a JSON dump: treat it as a pointer.
- `recall` returns the top messages of the top sessions (`--sessions`, `--k`),
  dumps ranked down, in chronological order, cut at `--max-chars` (1200; `0`
  for whole messages) with a visible marker. `--session <id prefix>` drills
  into one session; a prefix that names several is refused with the
  candidates.
- `refs` matches GitHub URLs and `owner/repo#N` exactly, which full-text search
  cannot (it splits `#10` and `issues/10`).
- Every result gives the session id, project and date. A main session also
  gets a `claude --resume` command that selects the profile its transcript is
  in, or the reason it cannot be resumed: its transcript is gone from disk, or
  the row is a kept copy.

Queries use FTS5 syntax: `AND`, `OR`, `NOT`, `"exact phrase"`, `prefix*`. A
token FTS5 cannot parse (`read-only`) is quoted for you and the rest of the
query is kept. `--source personal|work` filters all three; `--project
<substring>` filters `search` and `recall`.

## How it works

```text
~/.claude/projects/**/*.jsonl ──┐
~/.claude-work/projects/...   ──┤   funes sync          ┌─► search / recall / refs
memory/*.md, checkpoints/*.md ──┼──► (timer, 6 h) ──► funes.db ──┼─► mem / usage / sql
~/.claude/decisions/**/*.md   ──┘   (SQLite, FTS5)      └─► verified backups ──► funes restore
```

`sync` reads only what changed: a file that grew is read from where the last
sync stopped, after checking that what was archived is still there. What it
does when a source changes:

| The source file is... | The archive... |
|---|---|
| appended to | adds the new lines |
| deleted (the ~30-day cleanup) | keeps the session; search and recall still find it |
| truncated, rewritten or recreated | mirrors the file as it is now and keeps the archived version as `_quarantine/replaced/<id>` (`<id>~2`, `~3` for later rewrites; the sync's warning names it), reachable with `recall --session` |
| still being written (half a line) | waits for the line to end |
| holding a complete line that is not JSON, or JSON whose `uuid`, `parentUuid`, `type`, `timestamp` or role is an object or a list | keeps it in `rejected_lines` and archives the rest |
| a curated note that was edited or deleted | adds a version, or a tombstone once the whole tree was read |
| a different file claiming a session id already archived in the same profile | skips the new file with an error (the sync exits 1) and leaves both intact; a file that moved (the old path gone, its records continued) is followed |

`recall` reads indexed text. A kept record with none (only its raw JSON, or a
rejected line) is still there:
`funes sql "SELECT seq, raw FROM messages WHERE session_id = '_quarantine/replaced/<id>' AND source = 'personal'"`
(and the same on `rejected_lines`).

The limit: in a file larger than 64 KiB, a rewrite in the middle that keeps
the first and last records and grows is taken as an append.

Why keyword search and not embeddings, with the measurement:
[docs/retrieval.md](docs/retrieval.md).

## Privacy

- Transcripts hold command output and the files Claude read. The archive and
  its backups are created `0600`, in directories created `0700`. Do not
  commit, sync or upload them.
- Both profiles (`personal` and `work`) go into one archive by default.
  `--source` is a filter, not a boundary: whoever can read the archive reads
  both. For separate archives, run one per profile with its own `FUNES_DB`
  and `FUNES_SOURCES` (`FUNES_SOURCES=personal FUNES_DB=~/personal.db funes sync`,
  `FUNES_SOURCES=work FUNES_DB=~/work.db funes sync`): a profile left out is not
  read at all, transcripts or curated notes. Links are followed as they are on
  disk: a symlink inside one profile that points into the other is read as part
  of the profile that holds it. Decision notes are read from the folder above
  each projects root (`<profile>/decisions/`), so custom roots need a folder of
  their own per profile: when two roots share a parent, its `decisions/` is
  not read for either (with a warning).
- Queries open the archive read-only and never create one.

## Token usage

```bash
uv run funes usage --by month --subagents exclude
uv run funes usage --by project --since 2026-09-01 --limit 10
uv run funes usage --by model --json
```

Claude Code writes one line per content block and repeats the response's
`usage` on each, so summing lines counts a response about twice. funes counts
each API response once. Columns: calls, output, cache read and write, input,
hit rate, average context per call and the share of calls with 400k or more
context. These are tokens, not billing. How copies from resumed sessions and
subagents are attributed: [docs/token-attribution.md](docs/token-attribution.md).

## Curated notes

funes also versions hand-written notes: `<project>/memory/*.md` (except the
`MEMORY.md` index), `<project>/checkpoints/*.md` and `decisions/**/*.md` next
to each profile's `projects/` (`~/.claude/decisions`, `~/.claude-work/decisions`).
Each change is
a new row, and a deleted file leaves a tombstone, so their history survives.

```bash
uv run funes mem "plans AND adrs" --kind decision --history
```

`funes schema` prints the tables and columns; `funes sql "SELECT ..."` runs a
read-only query.

## Install and run

CI runs the tests on Linux and macOS. The timer that `install.sh` sets up is a
systemd unit, so it needs Linux; on macOS run `funes sync` yourself or from your
own scheduler. Windows is not supported (funes uses `fcntl` and `os.pread`). It needs [uv](https://docs.astral.sh/uv/)
and has no runtime dependencies.

```bash
./install.sh --dry-run     # print the units it would install
./install.sh               # install and start the systemd user timer
systemctl --user list-timers funes.timer
journalctl --user -u funes -f
```

The timer runs `funes sync` 2 minutes after boot (right away if you log in
later than that) and 6 hours after each run. It is a **user** timer: the
manager usually starts at login and stops at logout, so a machine left at the
login screen archives nothing until you log in (`loginctl enable-linger` keeps it running). The unit
runs this checkout with the `uv` found when you installed it. The variables
below, and `XDG_DATA_HOME`, are written into the unit when they are set as you
run `install.sh`, because the user manager does not see your shell's
environment; paths must be absolute. Run it again after moving the checkout or
changing one, from a shell that has every setting you want kept: the unit is
rewritten from that shell, and `install.sh` warns about each setting the
installed unit has and the shell does not. `FUNES_SOURCES` is the exception: a
reinstall that would drop it, and so start reading every profile, is refused;
set `FUNES_SOURCES=personal,work` to widen it on purpose.

| Variable | Default |
|---|---|
| `FUNES_DB` | `$XDG_DATA_HOME/funes/funes.db` (`~/.local/share/funes/funes.db`) |
| `FUNES_SOURCES` | `personal,work`. The profiles `sync` reads; one left out is not read at all |
| `FUNES_PERSONAL_ROOT` | `~/.claude/projects` |
| `FUNES_WORK_ROOT` | `~/.claude-work/projects` (a second profile; skipped if missing). Either root, when set and missing, gets a warning |
| `FUNES_BACKUP_DIR` | `~/backups/funes`. When set, it is always used, ahead of `FUNES_BACKUP_MOUNT` |
| `FUNES_BACKUP_MOUNT` | unset. The mount point of an external disk: backups go to `<mount>/funes` while it is mounted, and to `~/backups/funes` with a warning while it is not |
| `FUNES_BACKUP_KEEP` | `3` |

A variable set to an empty value counts as unset.

`funes` with no command prints its help; `funes sync` archives.

## Backups

After every sync, funes checks whether a copy already holds the archive's
current state: each change draws a new random `state` token in the same
transaction. If none does, it makes one, even when that sync saw nothing new,
so a failed backup stays pending until one succeeds. A copy is:

1. a snapshot (`VACUUM INTO`) of the archive, opened read-only, into a private
   temp file next to the copies;
2. verified: `integrity_check`, tables, schema version, archive id, a full-text
   query;
3. compressed, and the gzip checked to decompress to exactly the verified
   bytes;
4. published under its final name (`funes-<db_id>-<stamp>-g<generation>.db.gz`)
   with a manifest (`.ok`: state, size, sha256, snapshot sha256). A copy
   without a valid manifest does not count;
5. rotated: the new copy and the `FUNES_BACKUP_KEEP - 1` newest others of the
   same archive stay.

If a step up to publishing fails, the earlier copies are untouched and the
command exits 1. Rotation is best effort: a copy it cannot delete is logged and
stays. `funes backup` makes one now.

A manifest only proves the copy was right when it was made: a byte flipped on
disk later leaves the size, and so the copy, valid. So `funes sync` also hashes
each copy again once a day, before deciding whether a backup is pending, and
`funes backup --verify-existing` hashes them all now. A copy that no longer
matches its manifest (other bytes, a truncated file, a manifest that names
another generation or does not parse) is set aside, never deleted: its manifest is renamed to
`.ok.bad`, so it stops counting and rotation leaves it alone; if no other copy
holds the archive's current state, the same sync makes a new one. The run then
exits 1, as it does when a copy cannot be read: a read error sets nothing aside,
and checks it again on the next sync. Rotation only deletes copies with a
recorded good check, so a copy that could not be checked stays. A copy is
checked on the first sync at least 24 hours after its last check, so damage can
go unnoticed for a day or more, depending on when syncs run. Rotation trusts
that last check and does not hash a copy again before deleting an older one;
rotation never deletes the copy just published, which was hashed in full
moments before; damage after that hash is still possible. `funes stats` shows the newest copy's age, whether
changes are pending, when each copy's bytes were last checked, and any copy set
aside; delete those yourself once you have looked.

### Restore

`funes restore` never touches the live archive. It restores into a new
directory, and you switch over by hand. It knows which archive is live from
`FUNES_DB` (or `XDG_DATA_HOME`) in your shell: if your unit sets either
(`systemctl --user cat funes.service`), set the same in the shell first.

```bash
systemctl --user stop funes.timer funes.service                 # 1. nothing writes meanwhile
uv run funes restore ~/backups/funes/funes-<db_id>-<stamp>-g<n>.db.gz ~/funes-restore
FUNES_DB=~/funes-restore/funes.db uv run funes stats             # 2. check the copy
FUNES_DB=~/funes-restore/funes.db uv run funes recall "<something you know is there>"
```

`restore` needs the `.ok` manifest with a matching size and sha256. It
decompresses into a private temp file, runs the backup's checks, requires the
manifest's state, and checks that the file is exactly the snapshot the backup
verified; only then does it publish `<dir>/funes.db` (`0600`). It writes
nothing if `<dir>` already holds a `funes.db` or a sidecar (`-wal`, `-shm`,
`-journal`), or if `<dir>/funes.db` is the live archive's path, even while that
file is moved away.

3. Move the old `funes.db` aside **together with** its `-wal` and `-shm`: the
   `-wal` can hold changes the `.db` alone does not. Do not delete them yet.
4. Move the copy to the path the timer uses (its unit's `FUNES_DB`, else the
   default above), check it there with `FUNES_DB=<that path> uv run funes
   stats`, then `systemctl --user start funes.timer`. Keep the old files: a
   sync cannot bring back what was archived after the copy's stamp from
   transcripts that are gone since, and those records live only in the old
   archive. Compare both (`funes stats`, a `recall` for recent work) and delete
   the old ones only once nothing you need is missing, or you accept the loss.

## Development

```bash
uv run pytest -q
uvx ruff check --select I,F src tests eval
uv run python eval/run.py   # retrieval eval on a synthetic corpus
```

A change to ranking changes `eval/results.json`; regenerate it with
`uv run python eval/run.py --json > eval/results.json` and commit it with the
change ([eval/README.md](eval/README.md)). CI runs the tests, ruff and the demo, on Python 3.12 and the latest stable release.

## License

MIT, see [LICENSE](LICENSE).
