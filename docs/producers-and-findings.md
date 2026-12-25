# Producers and findings

Covers `hub producers list`, the stateful producer read `hub.producers.consume`, and how a finding
is keyed, written and closed. The rules AGENTS.md keeps on it are not repeated here.

`hub producers list` takes `--db PATH` (an existing store, so run `hub db init` first) plus root
overrides for the three producer data homes (`~/mv-analyst`, `~/week-ahead`,
`~/brief/investing-triage-queue` by default). It is a browse and writes nothing: it reads the
triage cursor to show the queue records not yet consumed, and running it twice prints the same
items. `hub session-open` prints the same producer lines without reading the cursor.
The mv-analyst producer is `degraded`, with the reason as a note, when its positions board is
missing or when an existing `index/calls.md` was not read whole (one of its three open sections, or
a section's table header, is missing); the calls that could be read are still candidates, and a
missing `index/calls.md` changes nothing.

The stateful producer read is a library function, `hub.producers.consume(conn, scorer=...)`;
`hub sweep` runs it. It owns one transaction: accepted candidates become
findings, the week-ahead beats are recorded in `beat_baseline`, and the triage cursor moves,
all committed together or not at all. An optional `before_commit(conn, result)` hook runs after
those writes, inside the transaction; any exception, including `BaseException` or a deferred
constraint failure at commit, rolls everything back. The sweep uses it to append candidate
outcomes to `sweep_reads`, record coverage findings and its run before the cursor can commit.
After a commit, refused triage candidates are not re-read: the cursor moves past them too, so
callers must treat `ConsumeResult.refused` as needing attention. A beat that merely exists is a
silent baseline: it writes no `beats_proposals` row and the pulse composer never scores it.

Findings (migration 0008): `store.record_finding` is the one writer. A finding's key is
`(kind, subject_key, source_identity)`, where `subject_key` is the source's stable id (a message
id, an axis slug, an episode, a ledger row's date and text) and never a content fingerprint;
writing the same key again updates the row and moves `last_seen_at`. Evidence is a non-empty
JSON object, and `evidence_identity` is the content fingerprint. The lifecycle is `new`,
`queued` (composed into a read, with `queued_evidence_identity` recording the evidence it was
composed with), `read` (only after delivery names the current, queued evidence revision), `raised`
(it became an ask), `settled`, `dismissed` and `expired`. A failed delivery leaves a finding `queued`.
Delivery of an older evidence revision also leaves it queued and eligible for the next read, without
replacing a newer queued revision. A settled, dismissed or expired finding reopens as `new` only
when its evidence identity changes. A write with no key or empty evidence is refused and leaves
no row. The pulse composer selects `new` and `queued` findings with their evidence, and an
empty result says no findings are recorded; it is not an all-clear.
