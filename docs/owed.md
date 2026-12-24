# What is owed

`hub owed` remembers what calls for the owner to act, lets him say that he cannot, and asks about
what he forgot, rarely. It works on the hub's own store and the cached pack: it writes nothing to
the app, sends nothing, asks no network and calls no model.

```bash
hub owed list [--titles]       # the open items; names, rules and reasons only with --titles
hub owed add --alert NAME      # remember an alert he names
hub owed ask                   # one question about everything that is due
hub owed cannot ID [--reason TEXT] [--until DATE]  # he cannot act now; asked again on DATE
hub owed done ID               # he acted
hub owed drop ID               # no longer relevant
```

Run them from the instance directory. All take `--db PATH` and need a store at migration 0018.
Failures exit 1 with one line on stderr; a question with nothing to ask exits 0.

**The output is private.** `ask` prints names, rules and actions, because that is the question;
`cannot` prints the name in its commands, and `list --titles` also prints his reasons. Keep all
three in the room, not in a log. `list` without `--titles` and `hub session-open` print none of it.

## What counts

- **An active playbook trigger whose signal becomes `hit`.** The hub sees it in the packs that
  `hub ic pull --scheduled` records (`docs/pack-pull.md`). "Becomes" means that the last known
  signal before it was another one, `armed` included, or that there was none. A missing signal is
  not known.
- **An alert he names**, with `hub owed add --alert`. Exactly one alert of the cached pack must have
  that full name; upper and lower case do not matter.

A fired alert, `approaching`, a price in a zone, an event, a suggestion or a stale level is not an
item by itself.

One trigger or alert has at most one open item. When an open item's trigger becomes `hit` again,
the asks are counted from the start and the date of the next ask stays.

## Reading the packs

`list` and `ask` first read every recorded pack since the last one read, oldest first. The very
first run reads only the newest pack and opens an item for each active trigger that stands at `hit`
in it. The items and the place in the history are stored together, so a run that is stopped loses
nothing and doubles nothing. The last known signal of each trigger is stored with them, so it is
still known after the recorded packs are deleted (`history_days`, `docs/pack-pull.md`).

A row that is missing, occurs twice or cannot be read opens nothing and ends nothing. When the
packs change from names to ids, an open item takes the id of the one row that has its definition;
when there is no such row, or several, it stays as it is until he closes it. In that first pack
with ids, a trigger whose earlier row cannot be told opens nothing.

## When the hub asks

| Proposed default | Number |
|---|---|
| days from the pack to the first ask (for an alert: from the day he names it) | 3 |
| `hub owed ask` asks at most once in | 7 days |
| asks after which an item is quiet | 3 |

The numbers stand in one place, at the top of `hub/owed.py`. Days are local days.

`ask` puts everything that is due into one question. The ask is stored before it is printed. Run
again on the same day it prints the same question, without what was answered since, and counts it
once. A quiet item is still listed and no longer asked about. Silence never ends an item.

## Answers and endings

**"I cannot" is an answer, not an ending.** The item stays open, the next ask moves to `--until`
(seven days ahead without it) and the asks are counted from the start. The hub prints the `hub ic`
commands that would change the order. They are proposals and the hub never runs them: settle the
change with him, replace each placeholder in `<>`, and run one. A command that moves a level or
switches an alert off needs `--yes`, after his yes. Keep its `--source-ref owed:ID`: that is how
the hub sees that the item is answered. For a name or id with a character that cannot be printed,
a line break for example, it prints no command and says so: look the name up in the app.

An item ends once, and stays ended:

| Outcome | When |
|---|---|
| `done` | he says so, or a newer recorded pack shows the trigger executed, in a row that can be read |
| `changed` | an applied write carries `owed:ID` and was not reverted, or a newer recorded pack shows another definition |
| `dropped` | he says so |

They are looked at in this order. A write that is `pending`, `unknown` or `failed` ends nothing, and
neither does the revert of another write. A signal that fades ends nothing: `hit` goes away by
itself in the app.

## Session open

`hub session-open` prints one line of counts, for example `owed: 3 open, 1 due, 0 quiet, 2 packs
not read (run hub owed ask)`. It names the command when something is due or a pack is unread,
because nothing becomes due before the packs are read. An item stays due until it is answered or quiet, also in the days
after an ask in which `ask` asks nothing. Before the first run only the newest pack counts as not
read.

## Limits

- The hub asks only when a session runs `ask`. It does not reach him outside one.
- A trigger and the alert linked to it can be two items: the pack does not say that they belong
  together.
- A trigger or alert that is removed outside the hub leaves its item open until he closes it.
- A pack from `hub ic pull` without `--scheduled` is not recorded, so it opens and ends nothing.
- A recorded pack that is deleted before `list` or `ask` has read it says nothing.
- In a pack that has ids, the recorded row has no name. The name comes from the cached pack; without
  it the item shows the id.
