# One search over several mailboxes

**Priority:** medium — "check my mail" is 32 tool calls today, one account at a time, and the three reading tools silently default to `hotmail`
**Gate:** decision:may `mail_list_recent` and `mail_search` take a list of accounts (or `"all"`) and return one merged, newest-first result, with the accounts that failed named beside it?

**Goal:** An agent asks once for "the DEHú avisos in every mailbox" and gets one merged answer, instead of
repeating each call per account and guessing which of nine mailboxes a receipt landed in.

## Context

As of `885f0b5` (2026-11-20):

- `server.py` serves nine accounts (`GRAPH_ACCOUNTS`: `hotmail`, `kaf-hotmail`; `IMAP_ACCOUNTS`: six Gmail
  and `cultuvilla`). `mail_list_recent` and `mail_search` take one `account`, defaulting to `"hotmail"` (as
  does `mail_read`). An agent that does not pass one reads one mailbox of nine and is not told so.
- The main caller sweeps them all by hand. `professional/.agents/skills/check-mail/SKILL.md` runs three
  sender searches (`noreply.dehu@correo.gob.es`, `agenciatributaria`, `seg-social`) on "all eight"
  accounts, then lists recent mail on all eight: 32 calls per "check my mail". `professional/AGENTS.md`
  records Álvaro's rule (2026-11-04): *"Check my mail" means all eight*. The same skill opens with an AEAT
  requerimiento that sat unread for twelve days: a missed account is the failure it exists to prevent.
- The rows are already mergeable. Every summary carries `account`, and `models.py` `_imap_received`
  normalises IMAP dates to the UTC ISO shape Graph returns "so results from two providers sort against each
  other correctly". PR #12 (`mail-date-range`) live-checks that Graph search comes back newest-first by
  `receivedDateTime`, the order IMAP results already have.
- Cost of the sweep: `tests/test_live.py` records one IMAP listing of 20 at 2–7 s (2026-10-15). Called in
  sequence, eight accounts can take close to a minute of tool calls.

## Design

**`account` also takes a list of names, or `"all"`, on the two listing tools.** One account keeps today's
behaviour and return shape exactly. Several accounts:

- `server.py` resolves the names (unknown ones are refused before anything connects) and calls each
  mailbox's existing `list_recent` / `search` in a `concurrent.futures.ThreadPoolExecutor`, one worker per
  account. Each account is asked for `limit`. `_rows` takes one account (it records each id in
  `_internet_ids` under that account), so it runs once per account's result on the calling thread, with
  `include_handled=True`; the rows are then merged by `received` descending, cut to `limit`, and
  `include_handled=false` filters last, so fewer than `limit` can come back, as today.
- The call takes as long as its slowest mailbox. IMAP connections set no socket timeout at this sha
  (only the Graph, OAuth, draft and attachment HTTP calls do), and PR #12 timed `anduela-gmail` at
  25–28 s undated on a slow day, so one stuck account holds the merged answer, exactly as it holds a
  single call today. A per-account deadline is out of scope here.
- A failed account does not fail the call: a dead hotmail token (`SignInRequired`, with its URL and code)
  or a missing IMAP credential becomes an entry under `unavailable`. Illustrative:

```python
mail_search("noreply.dehu", account=["hotmail", "gmail", "cultuvilla"], since="2026-11-01")
# -> {"messages": [...rows, each with its "account"...],
#     "unavailable": {"hotmail": "Go to https://microsoft.com/devicelogin and enter the code ..."}}
```

- An explicit list is the primary form so a caller keeps its perimeter: `professional`'s sweep names eight
  accounts and leaves out `anduela-gmail`. `"all"` is a shorthand for `ACCOUNTS`.
- `mail_read`, `mail_mark_handled`, `mail_save_attachment` and `mail_draft` keep one account: each row says
  which one to pass.
- The `since`/`before` window from `mail-date-range` passes through unchanged, so this builds **after
  PR #12 merges**.
- Nothing touches `GraphMailbox` or `ImapMailbox`: the `{list_recent, search, read}` surface tests stand
  as they are. Tool descriptions keep `UNTRUSTED` and gain one sentence on `unavailable`.

**Alternatives considered:**
- A new `mail_search_all` tool: a second tool to describe and allowlist for one parameter's worth of
  behaviour.
- Raise when any account fails: one expired hotmail token would hide the other eight mailboxes.
- Skip failed accounts silently: the missed-requerimiento failure again, now invisible.
- Change the default from `"hotmail"` to all: changes every existing call's result; left for later.
- Sequential calls inside the server: correct, but keeps the minute-long sweep.

**Testing strategy:** in `tests/test_server.py`, with fake mailboxes: rows from two accounts merge
newest-first and cut to `limit`; one account raising lands under `unavailable` and the rest still return;
an unknown name is refused before any mailbox is built; a single account still returns the bare list;
`include_handled=false` filters after the merge. One `live` test lists two IMAP accounts together and
asserts every row's `account` is one of them, quoting nothing.

## Paths

As of 2026-11-21:

- `src/agent_mail/server.py`
- `tests/test_server.py`
- `tests/test_live.py`
- `README.md` — the tools' parameters
- `professional/.agents/skills/check-mail/SKILL.md` — follow-up in that repo, under its own rules, once
  this ships

## Approval

**Needs your yes** — may `mail_list_recent` and `mail_search` take a list of accounts (or `"all"`) and
return one merged, newest-first result, with the accounts that failed named beside it? Recommended answer:
yes, because the main caller already makes these calls by hand, and the result rows were built to be
merged.

## Out of scope

- Several accounts on `mail_read`, `mail_save_attachment`, `mail_mark_handled` or `mail_draft`.
- Changing the `"hotmail"` default.
- Removing duplicates of a message that reached two mailboxes (it shows once per account, which is true).
- Per-account limits or weighting.
- A per-account timeout or deadline (IMAP has none today, for one account or several).
