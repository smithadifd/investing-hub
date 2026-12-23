# The daily read and its sending

Covers `hub read write` (findings, page, activity) and `hub read send` (the sender seam, the
freeze, the exit contract, moving and settling a delivery). The rules AGENTS.md keeps on it are not
repeated here.

`hub read write` (`--db PATH`, `--date D` default today, `--model M` required, `--dry-run`,
`--out-dir DIR` default `out/reads`) composes at most one page a day from the named run
`sweep-<date>`, never from newer files; a missing run refuses naming `hub sweep`. Design:
`docs/design/daily-read.md`. Findings (source identity `read`, through `store.record_finding`):
thesis changes `theme_vs_thesis` (a theme axis whose position rows changed, on a slug a view's
`Beats:` names) and `status_change_on_thesis` (an alert with a symbol moving to `approaching` or
`triggered_recently` on a symbol a view's `Watching:` names); calendar `event_window` (an event for
a held symbol within `read.event_window_days`, default 7); dashboard upkeep `alert_noise` (at least
`read.alert_noise_count`, default 3, firings of one alert in seven days, a lower bound) and
`nothing_watching` (a playbook trigger `unwatched` or `disarmed`). A change nothing maps is no
finding; trigger and zone changes wait for pack 1.8. The page: coverage first, the thesis changes
(source, prior view, evidence, then two drafted lines), the calendar, upkeep, and "Would have asked
about" (thesis changes only, listed, never sent). `--model` must name a Claude model (`claude-...`)
before anything runs; the drafter is the `claude` command, called only for thesis-change and
calendar findings, and its lines sit between deterministic ones (an empty or failed answer leaves
`(not drafted)`). A quiet day with complete coverage writes no page, makes no model call and sets
the run's `activity` to `quiet`; a page sets `active` and queues its findings, recording the page's
sha256 and its findings in `read_inputs.page` (only a sent delivery marks them read). A rerun
rewrites the same page and queues nothing twice; a sweep rerun while composing makes it refuse.
`--dry-run` writes nothing.

`hub read send` (`--db PATH`, `--date D` default today, `--dry-run`, `--to-configured-destination`,
`--out-dir DIR` default `out/reads`) sends a day's page once through a sender the instance names;
the repository ships none and schedules nothing. The seam is the command in `HUB_READ_SEND_CMD`,
else `read.send_command` in `config.yaml`, run with `--file <path>` and no shell; unset refuses.
One destination is required (`HUB_READ_DESTINATION`, else `read.destination`: one address, no
list); without it the command refuses before anything is frozen or sent. To mail the read, point
the seam at a script that mails the file; any other destination (Readwise, for one) is another
command on the same seam, chosen in the instance. The first send freezes the page: only a page
whose sha256 is the one `hub read write` recorded is accepted, its bytes are copied to
`out/reads/frozen/<delivery id>.md`, and a `read_deliveries` row (migration 0013) records the date,
delivery id, sha256, destination, subject and the findings with the evidence identity each was
queued with. Every attempt hands over the frozen bytes, never a page composed again (a page changed
since is noted). A sent read is a no-op on rerun (exit 0); failed and unknown exit 1; a quiet day
exits 0 and sends nothing.

The sender's exit contract: exit 0 only once the mail is accepted; exit non-zero only when it was
certainly not accepted, because a failed read is handed over again; a sender that cannot tell must
drop a duplicate, which is the same delivery id and the same recipient (`HUB_LETTER_RECIPIENT`):
a read moved to a corrected address keeps its delivery id, so matching on the id alone would drop
it and the hub would record it as sent. A shell wrapper whose mailer is killed exits with a positive code
and so counts as failed.

A failed delivery whose frozen destination is not the configured one is refused, naming
`--to-configured-destination`. With that option the retry goes to the destination configured now:
in the update that claims the retry the row's `destination` changes and the earlier address is
appended to `earlier_destinations` (migration 0014, a JSON array, oldest first, null when never
moved); the bytes, subject and delivery id do not change. It refuses when there is no delivery or
it is pending, sent or unknown, and changes nothing; the store refuses a destination change on any
row that is not failed.

`hub read send settle DATE --sent|--not-sent [--by NAME]` records what a person found for a pending
or unknown delivery (`--sent` also marks its findings read; `--not-sent` makes it failed, so `hub
read send --date DATE` retries it), refuses any other status, `--dry-run` and
`--to-configured-destination`, and sends nothing. `hub read send --dry-run` prints the destination,
subject, delivery id, size and sha256 and writes nothing. It never posts to Discord and never calls
a model. Design: `docs/design/daily-read.md` "Delivery".
