# Design: the daily read

What `hub read write` and `hub read send` do is in `docs/read-and-send.md`; this page is their
design.

One short page a day at most, `out/reads/<date>.md`, that says what changed against a view the
reader holds. A page that only repeats a producer's artifact or a price alert does not ship: the
read earns attention by tying a change to a thesis view. Everything that decides what goes on the
page is deterministic. A Claude model drafts two lines per finding that already qualified, and
nothing else.

## What a read is composed from

A read is composed from one named sweep run, `sweep-<date>` (default today's), and never from
files that changed later. The sweep stores what the read needs beside its run, inside the
producers' consume transaction (its pre-commit hook), so the run, the theme state and the read's
inputs commit together or not at all (migration 0012):

- `sweep_runs.theme_axes`: the theme axes on the mv-analyst positions board in that run, keyed
  by slug. The state is structured: the axis title and its position rows (guest, position,
  since, episode), read from the board's fields, never rebuilt from the producer's truncated
  summary. A slug that occurs twice on one board is left out. NULL when the run did not read
  mv-analyst; a rerun for the same date replaces it.
- `sweep_runs.read_inputs`: the thesis views the run read (id, title, weight, watching, beats,
  claim) and, only when the run's pack was fresh, the pack rows the read uses: held symbols,
  upcoming events, recent alert firings and playbook triggers.

The read also uses the run's recorded pack generation and the one its baseline run (the newest
earlier run) recorded, through the stored per-item observations. A missing run refuses with one
line naming `hub sweep`; so does a run recorded before 0012 (it has no read inputs).

Queued findings use evidence saved with the originating sweep run, not a later revision of the
mutable finding row. Each composition saves its findings in `read_inputs.read_findings` in the
same transaction as queueing. Carry-over selects only snapshots from runs on or before the named
run's date; recomposing an earlier date neither imports later evidence nor rolls the current
finding or its queued evidence identity back. Admission uses the run date, never the UTC date of
`first_seen_at`. A same-date sweep rerun replaces that snapshot; remaining queued evidence can
still be carried when its recorded `sweep_date` is on or before the named run. Legacy evidence
without a run date or saved snapshot cannot be carried.

## Finding kinds

All five are computed without a model and written through `store.record_finding` with source
identity `read`. Each kind has its own evidence shape; "the prior view" belongs to the first
group only.

| Group | Kind | When | Subject key | Evidence |
|---|---|---|---|---|
| Thesis changes | `theme_vs_thesis` | a theme axis's position rows differ from what the last read of the newest earlier date saw for the slug (`read_inputs.themes_seen`; for a slug that no earlier read saw, from its newest state stored by an earlier date's sweep), no read of a later date has already seen a board, and a view's `Beats:` names the slug | `<slug>\|<view id>\|<run date>\|<transition hash>` | `view_id`, `view` (the mapped view snapshot), `slug`, `axis`, `prior` and `new` (each the position rows and the run date), `source_path`, `as_of` |
| Thesis changes | `status_change_on_thesis` | an alert with a symbol moves to `approaching` or `triggered_recently` between the baseline run's pack generation and this run's, and a view's `Watching:` names the symbol | `alert:<key scheme>:<key>\|<view id>\|<run date>\|<transition hash>` | `view_id`, `view` (the mapped view snapshot), `alert`, `symbol`, `prior` and `new` (state and generation) |
| Calendar | `event_window` | an upcoming event for a held symbol, 0 to N days after the read's date (`read.event_window_days`, default 7) | `<symbol>\|<date>\|<title>` | `symbol`, `event`, `event_type`, `date`, `days_out`, `importance`, `pack_generated_at` |
| Dashboard upkeep | `alert_noise` | one alert (name and symbol) listed M or more times in the pack's firings (`read.alert_noise_count`, default 3) | `<alert>\|<symbol>` | `alert`, `symbol`, `at_least`, `days` (7), `listed_firings`, `cap` (20) |
| Dashboard upkeep | `nothing_watching` | a playbook trigger whose signal is `unwatched` or `disarmed` | `<trigger name>` | `trigger`, `signal`, `status`, `tier` |

Rules that hold for every kind:

- A change on a name or theme that no view maps is not a finding: the dashboard already says it.
  A first sighting (a slug with no earlier state, an alert with no earlier observation) is a
  baseline, never a change.
- An ambiguous name, an unknown state (an alert whose `last_checked_at` is missing, more than 24
  hours older than the pack or ahead of it) or a changed definition is never a change.
- Thesis-change keys include the transition's run date and a hash of the prior and new states.
  A separate occurrence of the same transition remains eligible after delivery; recomposing
  the original run does not repeat its already-delivered transition.
- Every finding records its originating `sweep_date`, excluded from evidence identity. The
  identity also excludes `days_out` and `pack_generated_at` for an event, so a new pack does not
  reopen an unchanged dismissed event.
- Identical derived keys retain one deterministic finding. Conflicting evidence for one key
  retains the canonical-first finding and marks its affected check `not-run`, with a reason.
- `alert_noise` is a lower bound: the pack lists at most twenty firings across all alerts over
  seven days, and the page says "at least N".

What waits for pack 1.8: playbook triggers carry no symbol and no alert links, and zones carry
no close time, so trigger and zone changes are counted but not tied to a thesis. `call_resolving`
(a producer's dated call resolving soon on a mapped theme) is not built: nothing joins a call to
a theme yet.

## The read's own checks

Four checks follow the sweep's coverage, each `ok`, `limited` or `not-run` with a reason:
`themes` (not run when the run did not read mv-analyst cleanly, when no earlier run stored any
theme state, when there is no view, or when a read of a later date already saw a board: that read
was compared across this date, so its change could be found twice), `status-changes` (limited to
alerts; not run without a recorded generation for this run and its baseline), `calendar` (limited:
fourteen days, thirty rows, positions IC's trade log shows) and `upkeep` (limited: firings are a
lower bound). The read's coverage is `complete` only when the run's coverage is complete and no
read check is `not-run`.

An instance with no scheduled pull records no pack generation, so status changes are not
checked and every read day is incomplete (a page with no model call when no finding qualifies).

## When a page is written

- A finding is on the page only while its status is `new` or `queued`. Queued thesis changes
  remain historical evidence pending delivery or closure, even if today's view or state differs;
  their prior view is always the stored view snapshot, never today's claim. Calendar carry-over
  lasts only while the event date is on or after the named read date and inside its configured
  window; `days_out` is recomputed for that date. Upkeep must qualify again in the named run's
  fresh pack, so an old queued upkeep row alone is not carried. Omitting non-current evidence
  leaves its lifecycle status unchanged.
- A finding already read, raised or closed stays off the page; a separate thesis transition
  has a different key, while dismissed events reopen only on changed non-provenance evidence.
- A page is written when the read's coverage is incomplete, or when a thesis-change or calendar
  finding is on it. Upkeep findings ride along on a page; on their own they do not make one.
- Otherwise the day is quiet: no page, no model call, the run's `activity` becomes `quiet` (the
  store refuses that beside incomplete coverage), and a page left for that date by an earlier
  read is removed. A page sets `activity` to `active`.
- An incomplete day with nothing qualifying still writes a page; it says what was not checked
  and that it is not an all-clear.

## Page layout

1. `# Read <date>`, the run it was composed from, the pack generation, and the model (or "no
   model call").
2. `## Coverage`: the verdict first (`complete`, or `incomplete` with every check not run and
   why), then the four read checks with their limits.
3. `## Thesis changes`: per finding a heading (`F<n>`, kind, subject), then `source`, `prior
   view` (the view's title and claim), `new evidence` (prior state, then new state), then the two
   drafted lines, `what it may mean (drafted)` and `open question (drafted)`, then a closing
   `evidence <identity>` line.
4. `## Calendar`: the same shape without the prior view.
5. `## Dashboard upkeep`: one deterministic line per finding, no drafted text.
6. `## Would have asked about`: shadow asks, listed and never sent. Only thesis-change findings
   can be here, each with the ask bar it meets (ROADMAP P4: a thesis or position invalidation
   risk; a level on a thesis name firing or near). Calendar and upkeep findings never are.

## The drafter's contract

- `--model` is required and refused before anything runs unless it names a Claude model (an id
  that starts with `claude-`). No model id is written in code.
- The production drafter runs the `claude` command with `-p --model <id>` and the prompt on
  stdin; no environment variable can swap the executable. Tests pass a drafter callable as a
  function parameter.
- It is called once per page, only when a thesis-change or calendar finding is on it. The prompt
  carries each finding's number, kind and evidence.
- Grammar of the answer: lines `F<n> meaning: <text>` and `F<n> question: <text>`, exactly (a
  capital `F`, one space, no bullet, no indent, no fence, at most 300 characters of text). Blank
  lines are ignored. Every other line is refused by name (`fence`, `bullet`, `case`, `spacing`,
  `empty text`, `too long`, `unknown finding`, `repeated`, `not a draft line`) and counted on the
  page. A refused or missing line leaves `(not drafted)` in its slot.
- Drafted text sits between deterministic lines, so a model cannot drop or reorder them. A
  drafter that fails, times out or returns nothing still leaves every deterministic line on the
  page, with the reason.

## Writes, failure paths and other writers

1. Read the run and the store (no lock), work out the findings and their statuses.
2. Call the drafter outside any transaction, then render the page.
3. One `BEGIN IMMEDIATE` transaction: refuse if the run row changed since step 1 (a sweep rerun),
   record every current finding, queue the page's current evidence (a finding already queued
   with that identity is not queued again), save the run's finding snapshots and the page record
   (`read_inputs.page`: the page's sha256 and its findings with their evidence identities; none
   on a quiet day), set `activity`.
   Historical evidence whose finding row now holds a later run's revision is rendered without
   rewriting or requeueing that row.
4. After the commit, write the page atomically (or remove a stale page on a quiet day).

A stop before step 3 commits writes nothing. A stop after it leaves the findings queued and the
activity set without the page; the rerun records the same evidence, queues nothing twice and
writes the page. A sweep rerun while the read was composed makes the read refuse; run it again.
A second read of the same date waits for the store's writer lock, then rewrites the same page.
Only a sent delivery (below) marks a finding `read`.

`--dry-run` prints the page it would write (or says the day is quiet) and writes nothing: no
finding, no queue, no activity, no file, no model call.

## Delivery

`hub read send` hands one page to a sender the instance names and records the outcome; it is the
only path that marks findings `read`. Invariant: a read is handed to the sender at most once
unless its last attempt failed, the bytes handed over are always the frozen bytes, and findings
move from `queued` to `read` only when a delivery is sent. A failed read stays listed with the
command that retries it until it is sent, and its address changes only by an explicit option, only
from `failed`. It never posts to Discord and never
calls a model.

- Freeze. The first send of a date accepts only a page whose bytes have the sha256 in
  `read_inputs.page`, copies them to `out/reads/frozen/<delivery id>.md`, checks the copy, then
  records a `read_deliveries` row (migration 0013) as `pending`, attempt 1, before the hand-off.
  The delivery id is `read-<date>-<first 16 hex digits of the sha256>`. The row keeps the page's
  findings with the evidence identity each was queued with.
- Hand-off. The command in `HUB_READ_SEND_CMD` (else `read.send_command`) runs with
  `--file <frozen path>`, no shell and a 60-second timeout. `HUB_LETTER_SUBJECT`,
  `HUB_LETTER_RECIPIENT` and `HUB_READ_DELIVERY_ID` are set over the inherited environment, and
  the IC tokens are withheld. The frozen file's sha256 is checked again before every hand-off.
- Outcomes. A zero exit is `sent`: the row and the findings (each still `queued` with the frozen
  identity; any other finding is left alone) change in one transaction. A non-zero exit, or a
  sender that cannot start, is `failed`: nothing is marked, and `hub read send --date DATE`
  claims it (`failed` to `pending`, one more attempt) and hands over the same frozen file to the
  same destination. A run for one date never sends another date's read. A timeout, a sender killed by a signal, or an interruption during the hand-off is `unknown`.
  If a later run already recorded `unknown`, a late non-zero exit leaves it unknown and reports
  a conflict; only a person's settlement can make it retryable.
- The sender's exit contract. Exit 0 only once the mail is accepted. Exit non-zero only when it
  was certainly not accepted, because a failed read is handed over again. A sender that cannot
  tell must drop a duplicate: the same delivery id and the same recipient
  (`HUB_LETTER_RECIPIENT`). A read moved to a corrected address keeps its delivery id, so matching
  on the id alone would drop it and the hub would record it as sent. The hub sees only the exit of the command it started:
  a shell wrapper whose mailer is killed exits with a positive code and so counts as failed, not
  unknown.
- Moving a failed delivery. A retry whose frozen destination is not the configured one refuses and
  names `--to-configured-destination`. With that option, the update that claims the retry also
  sets `destination` to the address configured now and appends the earlier one to
  `earlier_destinations` (migration 0014: a JSON array, oldest first, null when never moved), so
  a claim lost to another run moves nothing. The bytes, the subject and the delivery id stay. If
  the two addresses are already equal it is an ordinary retry. With no delivery, or a pending,
  sent or unknown one, it refuses and changes nothing (a pending one is not marked unknown); a
  trigger refuses a change of destination on any row that is not failed.
- Known limits. A wrong address that the mailer accepts is recorded `sent`, so that read cannot be
  moved. A failed read whose frozen file is missing or changed cannot be sent, so it stays listed
  at session open.
- Unknown is never handed over again by any command, and the store refuses it too: a trigger
  allows `pending` only from `failed` and never lets `sent` change. `hub session-open` lists
  every `pending`, `unknown` or `failed` delivery, however old, with its date, delivery id and
  the command to run, and never an address or the sender's error text.
  `hub read send settle DATE --sent|--not-sent` records a person's check of the mailbox:
  `--sent` marks it sent and moves its findings, `--not-sent` makes it `failed`, so
  `hub read send --date DATE` retries it. It refuses any other status, and refuses `--dry-run`
  rather than settle for real, and sends nothing.
- Subject and destination. The subject is `<read.subject_label> <read.subject_tag> <date>`
  (`Daily read [hub-read] 2026-03-05` by default); the label and tag each have a fixed grammar,
  and nothing from the read can reach the subject. The destination is exactly one address,
  required before anything is frozen.

Failure paths and other writers:

| Stop or race | State left | The next run for that date |
|---|---|---|
| before the freeze commits | nothing recorded (an unrecorded frozen copy may be left; it is never sent) | freezes and sends |
| after the freeze, before the outcome is recorded | `pending` | records `unknown`, sends nothing |
| an interruption the command catches during the hand-off | `unknown` | sends nothing |
| after `sent` commits | `sent` | says it was sent, exits 0 |
| a retry with `--to-configured-destination` loses its claim to another run | the other run's state and address | as that state says; the losing run moved and sent nothing |
| two sends of one date at once | the store's writer lock lets one freeze or claim; the other refuses, or finds it `pending` and records `unknown` without sending | the first hand-off can still record `sent` or `unknown`; a late failure leaves `unknown` and reports a conflict |
| `hub read write` reruns after a failed send | the page on disk changes | sends the frozen bytes and says the page changed |
| `hub sweep` reruns the date before the first send | the run no longer records the page | refuses until `hub read write` runs again |
| a person settles while a sender runs | the person's status stands | the sender's outcome is reported, not recorded |

Pointing the seam at a mailer and scheduling the send are operator steps outside this
repository. The first real send waits until the morning brief's inbox rule that skips
`[hub-read]` mail is live.

## Settings

A `read:` block in `config.yaml`, resolved the way `session_open` resolves its settings (an
unusable value is a warning and the default): `event_window_days` (default 7, 0 to 365; the pack
shows fourteen days) and `alert_noise_count` (default 3, at least 2). `hub read send` reads
`send_command`, `destination`, `subject_label` and `subject_tag` from the same block; an unusable
one refuses the send rather than fall back.
