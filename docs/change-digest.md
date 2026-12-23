# The change digest

An email only when there is something to say. It leads with what the hub changed in the app (old
value, new value, why), then what needs the owner, then the few things worth knowing. A slow week
is a week with no email, and no line is ever made up to fill one.

**What exists now** decides and shows, and sends nothing. There is no sender, no destination, no
network call and no model. Code: `hub/digest.py`, called by `hub wake`; tables: migration 0016.

## Turning it on

`digest.mode` in `config.yaml`:

- `off`, or no setting: the wake does exactly what it does without a digest, and no digest table
  is read or written. A store below migration 0016 keeps working.
- `preview`: at most one page a day in `out/digest/<date>.md`, and no email. The wake needs
  migration 0016 and refuses without it, naming `hub db migrate`.
- Any other value stops the wake with one line before it does anything. A `config.yaml` that
  cannot be read or parsed, for whatever reason, gives no mode, which is `off`.

## A line

One row of `digest_items` is one line that may go out. It has a part (1, 2 or 3), a topic (the
thing: a theme, an alert, one write), the evidence (what changed), the finished text, the time it
was taken in and a state: `waiting`, `held` (in an email on its way), `sent`, or `dropped` with a
reason. Topic and evidence are the key, so the same change never makes a second line.

The digest has its own table because the statuses of `findings` belong to the daily read, and a
finding that was read there does not come back on new evidence.

## Taking lines in

Only `hub wake` takes lines in, after its sweep and before it marks its steps done, and only from
a source that this wake read whole. The wake compares the files of a source before and after the
sweep, and hands the digest that verdict. It is not looked up from the sweep's checks: a check
can say `not-run` because of older refused records although the source was read whole. A sweep
typed by hand has no such proof and takes nothing in.

The digest compares what was read with its own last baseline (`digest_baseline`) and stores the
new lines and the new baseline in one transaction:

- a source that was not read whole changes neither, and its change is found at the next good read;
- a stop before the commit loses nothing, because the next wake makes the same comparison;
- a theme's baseline is its positions as sorted pairs of who and what, so another order, episode
  or date is no change;
- something that moved and moved back between two intakes makes no line, and a move that comes
  back later is a new one, because the evidence names the baseline it was compared with;
- a thing that is absent or cannot be measured now keeps its last known state in the baseline;
- the first intake of a source, and the first sighting of a theme or an alert, make no line;
- when a thesis document cannot be read, nothing is compared, because a change could belong to a
  view of that document. Each sweep then says so in one line on stderr, with counts and no names,
  and the exit code stays as it is. This lasts as long as the document cannot be read, and a
  firing older than the pack's seven days can be lost meanwhile.

The app's pack is a source of its own. It is taken in when the sweep found it fresh, when it is
still the pack that the sweep read, and when it is newer than the one in the baseline.

The pack can show a firing in three ways: in its list of firings, by the alert's own time of the
last firing, and by the alert's state. One firing makes one line, whichever way shows it first:

- times are compared as instants, so another way of writing the same time is no change;
- the app stores the listed time and the alert's own time one after the other, so they can differ.
  A time from the list and one from the alert at most five minutes apart are one firing. They are
  matched one to one: equal times first, then the nearest, and each time once. The baseline keeps
  the pairs, so a time that has its partner never stands for another firing. A time without a
  partner is a firing of its own, and two times in the list are always two firings;
- the state makes a line only when the pack gives no time for the firing. The newest firing up to
  that pack that gets a time later is the one already told;
- a missing or unreadable time, or one ahead of the pack, is unknown. It is no change and leaves
  the known one as it is. An alert with no time known before fired only when its first one is
  later than the last pack, or when its state moved to fired as well. An alert's own time that is
  no new firing by these rules does not hide the firing when the list shows it later;
- a changed definition of an alert is a new baseline for its state and its own time.

## The three parts

1. **What the hub changed in the app.** Object, old value, new value, why, source and its date. A
   change made in a session is not news. A missing value is said. A write with an unknown result
   says so. A change undone while its line waits drops both; undone later, it is a new line.
2. **What needs you.** Suggestions of the newest run, with the reason and the age of the run. A
   line that a newer run no longer gives is dropped.
3. **Worth knowing.** A theme that moved on a thesis view, and an alert on a watched symbol that
   came close or fired. One change is one line, also when several views map it. Each firing is a
   line of its own, known by its time.

Only part 3 has a live source. The rules of parts 1 and 2 are written and tested on made-up rows;
they wait for a writer that stores who made a change and why, and for a stored run of suggestions.

The weekly analysis is not retold: a line of part 3 whose only source is the week-ahead folder is
not taken in. Calendar events, large price moves and changes on no view are left out too, because
they would make noise every week.

When the landing of a line's source is known (one landing in this wake, with a time its marker
states), the line says `same day`, `next day` or `late`. Otherwise nothing is said.

**Upkeep** is one count line at the end of an email that goes out anyway. It is counted from the
newest pack taken in, and it is never a line and never a reason for an email. The preview says so,
because a quiet week hides it.

## The decision

The wake makes one decision for each local date, when that date's daily run is done. The date is
the one at the end of the wake, so a wake that runs over midnight makes no decision for the date it
started on, and its lines wait for the next one. The first rule that fits decides:

1. Nothing waits and no failed email is open: no email.
2. Three emails in the last 168 hours, sent or perhaps sent: no email, everything waits.
3. A failed email is open: the oldest one is tried again and no new one is made that day.
4. A line of part 1 waits: an email with everything that waits.
5. Only parts 2 or 3 wait: an email when a Friday has come since the oldest of them was taken in.
   A Friday that was missed or capped stays due. The Friday a line was taken in on counts, unless
   that day's decision was already made.

An email holds at most 10, 5 and 3 lines of the three parts, the oldest first, and says how many
more wait. A waiting line of part 3 is dropped after 21 days; parts 1 and 2 never get too old.

The decision, the exact text and the mark on the lines it shows are stored in one transaction, and
the file is written after it. A file that is missing is written again from the stored text by the
next wake, whatever its date. A daily run that is done but has no decision gets one from the next
wake of that date, without a new sweep. A past date gets none; its lines wait for the next one.

A preview is a history of its own: its lines keep the state `waiting` with a mark of the preview
that showed them, they are not shown again, and the cap counts previews. When sending starts, that
history is not used and lines older than that start are not sent. The states `held`, `sent` and
those of a sent or failed email exist only so that the order above is complete.

## What a preview can show

Plain text built by code from stored values. The subject holds counts only, because a lock screen
shows it. The digest never reads quantities, values of holdings, accounts or notes. That promise
is about fields: an alert's name is free text and is shown as it stands, so a name that holds an
amount or an account label would show it.

## When something goes wrong

- An error while taking lines in or deciding is one line on stderr and exit code 1. The wake's own
  steps go on, nothing of the digest is stored, and a later wake does it again.
- A file that cannot be written gives exit code 1 once on each local date and is tried again at
  every wake.
- `hub wake --dry-run` names a decision or a file that is owed, and writes nothing.

## Known limits

- A source that stands still half-written for longer than the wake's quiet time counts as read
  whole. Such a state can become the baseline, and a line can come from it.
- The pack lists at most twenty firings over seven days. A firing outside that list is known by
  the alert's own time, which is that of its last one only. So when an alert fires several times
  between two intakes, an earlier one that the list does not show is missed.
- Two firings of one alert at most five minutes apart count as one when the list shows only one of
  them and the pack gives only the other's own time. The match goes by nearness, so of firings this
  close an own time can also be matched with the listed time of another one, and then the two can
  make a line too many.
- More waiting lines than fit go out at the next decision, which can be the day after a Friday.
