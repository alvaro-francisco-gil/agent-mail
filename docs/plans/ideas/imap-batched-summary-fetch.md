# IMAP summaries in one FETCH per folder

**Priority:** medium — every IMAP listing and search makes one network round trip per message fetched, per folder, and dated windows are about to make many listings the normal way to dig back
**Gate:** decision:may an IMAP listing fetch its summaries with one `UID FETCH` over the UID set, results unchanged, verified by the live tests on Gmail and DonDominio?

**Goal:** A listing of `limit` messages costs one `UID FETCH` per folder instead of `limit` of them, so the time stops growing with `limit` (times the folder count, where there is no superset folder)
and a sweep through months of mail, window by window, stays usable.

## Context

As of `885f0b5` (2026-11-20):

- `ImapMailbox._folder_summaries` in `src/agent_mail/imap.py` takes the newest `limit` UIDs from
  `UID SEARCH`, then loops `conn.uid("FETCH", uid.decode(), SUMMARY_SPEC)` once per UID, each a full
  round trip, and parses it with `_literals` / `_literal`. The "last `limit` UIDs" rule is the fix for
  the hang under README "Fetching every matching UID and truncating afterwards hangs"; it cut the *count*
  of fetches, not their one-at-a-time shape.
- `tests/test_live.py`: "Listings took 2-7 s on 2026-10-15, Gmail the slower", at `LIMIT = 20`, against a
  15 s budget. How much of that is the 20 round trips, rather than login and `SELECT`, has not been
  measured.
- `_scope` returns the one superset folder (Gmail's All Mail) when the server has one, otherwise
  every folder, and `_folder_summaries` fetches up to `limit` per folder. So on DonDominio a listing
  is up to `limit` × folders sequential fetches, not `limit`.
- Demand for more listings: PR #12 (`mail-date-range`) adds `since`/`before`, and its README says a
  window is the way to reach mail below the newest `limit`, *"raising `limit` is not"*. So digging
  back means many windowed listings, each paying the per-message round trips, rather than one big
  one. The `professional` plan `mail-history-sweep` wants a census over 2 444 Gmail messages; at the
  default `limit` of 20 that is over a hundred windowed listings and 2 444 sequential fetches today.
- `tests/test_imap.py`
  `test_only_the_newest_uids_are_fetched_rather_than_the_whole_folder` asserts exactly 3 `FETCH`
  commands for `limit=3`. It pins the one-per-UID shape, which this changes.
- PR #11 (`imap-search-non-ascii`) changes `_folder_summaries`'s signature (adds a `literal` argument);
  PR #12 changes `list_recent`/`search`/`_summaries` callers and touches `tests/test_imap.py` and
  `tests/test_live.py`, but not `_folder_summaries` itself.

## Design

**One `UID FETCH <uid,uid,…> SUMMARY_SPEC` per folder, parsed back into one summary per UID.** The spec,
`BODY.PEEK` and the readonly `SELECT` do not change, so neither does what the server sees as read.

- A small `_fetch_summaries(conn, uids) -> dict[uid, parts]` in `imap.py`. It groups imaplib's response
  list by message (a new message starts at a head shaped `<seq> (`) and takes each message's UID from
  its response, not from its position. Servers answer in their own order, and RFC 3501 lets `UID n`
  come before or after the literals, so it is looked for in the head and in the trailing bytes. A UID
  the server did not answer for is skipped, as a missing `HEADER.FIELDS` is today.
- `_folder_summaries` builds rows from that map in the newest-first UID order it already uses.
- The UID set is sent in chunks of at most 100, so a large `limit` keeps the command line short.
- Builds **after PR #11 and PR #12 merge**, against the code they leave (PR #11 sets the signature;
  PR #12 edits the same test files).

**Alternatives considered:**
- A UID range (`first:last`): wrong when the newest `limit` UIDs have gaps, and it returns messages
  that were never asked for.
- Pipelining single fetches: imaplib does not support it.
- A connection pool: saves logins, not per-message round trips, and keeps a password-bearing
  connection open between tool calls.

**Testing strategy:** in `tests/test_imap.py`, teach `FakeIMAP.uid("FETCH")` to accept a UID set and
answer out of order, with `UID` after the literals for one message. Assert one `FETCH` per folder,
unchanged summaries, and a missing UID skipped. Replace the exact-count test with "one FETCH per
folder, naming only the newest `limit` UIDs". The fake shares the code's beliefs, so the live tests
decide (AGENTS.md rule for `imap.py`): run `uv run pytest -m live` on Gmail and DonDominio before and
after, and record the before/after listing times in the `LISTING_BUDGET_SECONDS` comment.

## Paths

As of 2026-11-21:

- `src/agent_mail/imap.py`
- `tests/test_imap.py`
- `tests/test_live.py` — the timing comment, and optionally a listing at a larger limit
- `README.md` — one sentence under "Fetching every matching UID"

## Approval

**Needs your yes** — may an IMAP listing fetch its summaries with one `UID FETCH` over the UID set,
results unchanged, verified by the live tests on Gmail and DonDominio? Recommended answer: yes, because
it changes no result and no flag, and removes the per-message cost just as dated windows make many
listings the normal way to dig back.

## Out of scope

- `read` and attachment fetches: one message each, already one fetch.
- Reusing connections across tool calls.
- The Graph side, which already pages in requests of up to 1 000.
