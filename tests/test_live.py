"""Tests against the real servers, read-only. Deselected by default.

    uv run pytest -m live

Every other test in this suite runs against a fake, and the fake was built from the
same beliefs as the code. Four defects got past it that way -- headers that were
not at the front, a folder of thousands, a search term that became a command, a
TLS context that verified nothing -- because **a fake cannot report that its author
misunderstood the protocol.** These tests exist to let reality disagree.

What they may do: connect, check the certificate, log in, SELECT readonly, fetch
with BODY.PEEK, log out. Nothing is sent, marked, moved or deleted, and nothing
here may ever do so -- they run with the same password that could.

Each account skips cleanly when its credential is absent, so `pytest -m live` on a
machine with no credentials passes rather than fails.

Assertion messages count problems instead of quoting mail: a failing run should
not print somebody's subject line into a terminal or a CI log.
"""
from __future__ import annotations

import imaplib
import os
import socket
import ssl
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from agent_mail import imap, server
from agent_mail.attachments import MAX_ATTACHMENT_BYTES, GraphAttachments, ImapAttachments
from agent_mail.oauth import DeviceCodeAuth, SignInRequired
from agent_mail.graph import GraphMailbox
from agent_mail.tls import DONDOMINIO_MAIL_SHA256, CertificateMismatch, context_for

pytestmark = pytest.mark.live

LIMIT = 20

# Listings took 2-7 s on 2026-10-15, Gmail the slower. On 2026-12-09 the
# summaries went from one UID FETCH per message to one per folder: fetching the
# newest 50 took 5.7-41 s one at a time and 0.2-2.0 s batched across the Gmail
# accounts (10: 1.2-13 s against 0.1-1.5 s), with login and SELECT+SEARCH, 0.3-4 s
# each, now most of a listing. The hang this guards
# against took minutes, so the margin is for a slow network rather than for slow
# code. Reads get no budget: one Gmail read-back measured 2 s, then 42 s, with
# no change in code and no relation to message size.
LISTING_BUDGET_SECONDS = 15

# How far back to look for a message with an attachment.
ATTACHMENT_SCAN = 8

# Same length as the real pin, and not it.
WRONG_PIN = ":".join(["00"] * 32)


def _credential_or_skip(account: str) -> tuple[str, str]:
    host, filename, pin = server.IMAP_ACCOUNTS[account]
    if not (server._cache_dir() / filename).exists():
        pytest.skip(f"no {filename} in {server._cache_dir()}")
    return host, pin


@pytest.fixture(scope="module", params=sorted(server.IMAP_ACCOUNTS))
def imap_account(request):
    host, pin = _credential_or_skip(request.param)
    return request.param, host, pin


@pytest.fixture(scope="module")
def imap_listing(imap_account):
    """One listing per account, shared, so the run makes as few logins as it can."""
    account, host, pin = imap_account
    mailbox = server._imap_mailbox(account, host, server.IMAP_ACCOUNTS[account][1], pin)
    summaries, elapsed = _within_budget(lambda: mailbox.list_recent(limit=LIMIT))
    return mailbox, summaries, elapsed


def _within_budget(call):
    """Run `call`, failing rather than waiting if it outlives the budget.

    The defect this guards against was a hang, and a timing assertion made after
    the call returns never fires on a hang. A daemon thread can be abandoned, so
    the run fails at the budget and the process still exits.
    """
    result = {}

    def run():
        try:
            result["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the test's thread
            result["error"] = exc

    started = time.monotonic()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(LISTING_BUDGET_SECONDS)
    elapsed = time.monotonic() - started
    if worker.is_alive():
        pytest.fail(f"listing {LIMIT} still running after {LISTING_BUDGET_SECONDS}s")
    if "error" in result:
        raise result["error"]
    return result["value"], elapsed


# -- TLS: the posture actually in force -----------------------------------------


def _handshake(host: str, context: ssl.SSLContext) -> ssl.SSLSocket:
    raw = socket.create_connection((host, server.IMAP_PORT), timeout=15)
    return context.wrap_socket(raw, server_hostname=host)


def test_gmail_verifies_against_the_system_cas():
    """A verified connection is the only kind whose getpeercert() is populated,
    so a non-empty dict is proof the chain and the hostname were both checked."""
    with _handshake("imap.gmail.com", context_for(None)) as sock:
        assert sock.context.verify_mode is ssl.CERT_REQUIRED
        assert sock.context.check_hostname is True
        assert sock.getpeercert(), "handshake completed but nothing was verified"


def test_dondominio_cannot_be_ca_verified_which_is_why_it_is_pinned():
    """If this ever passes, DonDominio has a chained certificate and the pin in
    tls.py should be replaced by ordinary verification."""
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake("imap.cultuvilla.es", context_for(None)).close()


def test_dondominio_presents_the_pinned_certificate():
    from agent_mail.tls import assert_fingerprint

    with _handshake("imap.cultuvilla.es", context_for(DONDOMINIO_MAIL_SHA256)) as sock:
        assert_fingerprint(sock.getpeercert(True), DONDOMINIO_MAIL_SHA256)


def test_a_wrong_pin_is_refused_before_the_password_is_sent(monkeypatch):
    """The ordering is the security property: a check after login would mean the
    password had already gone to whoever presented the certificate."""
    host, pin = _credential_or_skip("cultuvilla")
    logins = []
    monkeypatch.setattr(imaplib.IMAP4_SSL, "login", lambda self, *a: logins.append(a))
    mailbox = server._imap_mailbox("cultuvilla", host, "cultuvilla.json", WRONG_PIN)
    with pytest.raises(CertificateMismatch):
        mailbox.list_recent(limit=1)
    assert logins == [], "login was attempted against an unpinned certificate"


# -- IMAP: what a listing and a read really return -------------------------------


def test_a_listing_returns_messages(imap_listing):
    _, summaries, _ = imap_listing
    assert summaries, "the listing came back empty"
    assert len(summaries) <= LIMIT


def test_every_summary_has_a_sender_a_subject_and_a_date(imap_listing):
    """The blank-summary bug: DonDominio's spam-report block pushed the headers
    past a byte prefix, and every field came back empty."""
    _, summaries, _ = imap_listing
    for field in ("sender_address", "subject", "received"):
        blank = sum(1 for m in summaries if not getattr(m, field))
        assert blank == 0, f"{blank} of {len(summaries)} summaries have no {field}"


def test_a_listing_is_newest_first(imap_listing):
    _, summaries, _ = imap_listing
    received = [m.received for m in summaries]
    assert received == sorted(received, reverse=True)


def test_a_listing_completes_in_seconds(imap_listing):
    """The hang: fetching every UID in Gmail's All Mail and truncating after."""
    _, _, elapsed = imap_listing
    assert elapsed < LISTING_BUDGET_SECONDS, f"listing {LIMIT} took {elapsed:.1f}s"


def test_an_id_from_a_listing_reads_back(imap_listing):
    mailbox, summaries, _ = imap_listing
    if not summaries:
        pytest.skip("nothing listed to read back")
    first = summaries[0]
    message = mailbox.read(first.id)
    assert message.id == first.id
    assert message.subject == first.subject


def test_reading_does_not_mark_a_message_seen(imap_listing, imap_account):
    """BODY.PEEK and a readonly SELECT, checked where it matters: the flags on
    the server after a read."""
    mailbox, summaries, _ = imap_listing
    account, host, pin = imap_account
    if not summaries:
        pytest.skip("nothing listed to read")
    folder, _, uid = summaries[0].id.rsplit(":", 2)

    def flags():
        conn = mailbox._connect()
        try:
            conn.select(f'"{folder}"', readonly=True)
            typ, data = conn.uid("FETCH", uid, "(FLAGS)")
            return b" ".join(d for d in data if isinstance(d, bytes))
        finally:
            conn.logout()

    before = flags()
    mailbox.read(summaries[0].id)
    assert flags() == before


# -- search: a Spanish term -----------------------------------------------------

# Fixed, and common enough in Álvaro's mail that a match is likely; an empty
# result still passes. Only the server's answer is asserted, never a result.
NON_ASCII_TERM = "sesión"


def test_a_non_ascii_search_is_accepted_by_the_server(imap_listing):
    """On 2026-10-15 Gmail answered BAD to the quoted form of this. The literal
    must come back OK on every server, checked on the raw answer, because a NO
    would otherwise read as "no matches"."""
    mailbox, _, _ = imap_listing
    conn = mailbox._connect()
    try:
        folder = imap._scope(conn)[0]
        conn.select(imap._quote(folder), readonly=True)
        typ, _ = imap._search(conn, ("CHARSET", "UTF-8", "TEXT"), NON_ASCII_TERM.encode("utf-8"))
    finally:
        conn.logout()
    assert typ == "OK", f"UID SEARCH with a UTF-8 literal answered {typ}"


def test_a_non_ascii_search_completes_through_the_mailbox(imap_listing):
    mailbox, _, _ = imap_listing
    summaries, _ = _within_budget(lambda: mailbox.search(NON_ASCII_TERM, limit=5))
    assert len(summaries) <= 5


# -- hotmail ------------------------------------------------------------------


def test_hotmail_lists_and_reads_back():
    """Runs only on a cached token that still refreshes.

    The server's own non-interactive auth is used, so a dead refresh token raises
    SignInRequired instead of polling, and the test skips: run
    `uv run agent-mail login hotmail`, then rerun.
    """
    client_id = os.environ.get("AGENT_MAIL_HOTMAIL_CLIENT_ID")
    cache = server._cache_dir() / "hotmail.json"
    if not client_id or not cache.exists():
        pytest.skip("needs AGENT_MAIL_HOTMAIL_CLIENT_ID and a cached hotmail token")

    auth = DeviceCodeAuth(client_id, server.GRAPH_SCOPES, cache, interactive=False)
    mailbox = GraphMailbox(auth, account="hotmail")

    try:
        summaries, elapsed = _within_budget(lambda: mailbox.list_recent(limit=LIMIT))
    except SignInRequired:
        pytest.skip("the hotmail refresh token no longer works; run `uv run agent-mail login hotmail`")

    assert summaries, "the listing came back empty"
    blank = sum(1 for m in summaries if not (m.sender_address and m.received))
    assert blank == 0, f"{blank} of {len(summaries)} summaries lack a sender or date"
    assert elapsed < LISTING_BUDGET_SECONDS, f"listing {LIMIT} took {elapsed:.1f}s"
    assert mailbox.read(summaries[0].id).id == summaries[0].id


# -- several accounts in one call ------------------------------------------------


def test_two_imap_accounts_list_together():
    """Through the tool itself, so the threads, the merge and the ledger lookup run
    against real mailboxes. Counts and account names only; nothing is quoted."""
    accounts = [a for a, (_, filename, _) in sorted(server.IMAP_ACCOUNTS.items())
                if (server._cache_dir() / filename).exists()][:2]
    if len(accounts) < 2:
        pytest.skip("needs credentials for two IMAP accounts")
    result = server.mail_list_recent(account=accounts, limit=LIMIT)
    assert result["unavailable"] == {}, f"unavailable: {sorted(result['unavailable'])}"
    rows = result["messages"]
    assert 0 < len(rows) <= LIMIT
    strays = sum(1 for r in rows if r["account"] not in accounts)
    assert strays == 0, f"{strays} rows from an account not asked"
    stamps = [server._newest_first(r) for r in rows]
    assert stamps == sorted(stamps, reverse=True), "the merge is not newest first"


# -- a window of dates ----------------------------------------------------------
# A week a month back: old enough to sit below any newest-`limit` listing, so the
# rows can only have come from the window.

WINDOW_SINCE = date.today() - timedelta(days=35)
WINDOW_BEFORE = WINDOW_SINCE + timedelta(days=7)


def _outside(summaries, slack: timedelta) -> int:
    """How many rows fall outside the window, counted rather than quoted."""
    low = datetime.combine(WINDOW_SINCE, datetime.min.time(), timezone.utc) - slack
    high = datetime.combine(WINDOW_BEFORE, datetime.min.time(), timezone.utc) + slack
    bad = 0
    for m in summaries:
        received = datetime.fromisoformat(m.received.replace("Z", "+00:00"))
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        bad += not (low <= received < high)
    return bad


def test_an_imap_listing_keeps_to_a_window(imap_account):
    """SINCE/BEFORE work on the arrival date, ignoring zone; `received` is the
    Date header in UTC. A day's slack covers the zone and an ordinary delivery
    delay, and nothing more: a row a week out means the window was ignored."""
    account, host, pin = imap_account
    mailbox = server._imap_mailbox(account, host, server.IMAP_ACCOUNTS[account][1], pin)
    summaries, _ = _within_budget(lambda: mailbox.list_recent(
        limit=LIMIT, since=WINDOW_SINCE, before=WINDOW_BEFORE))
    bad = _outside(summaries, timedelta(days=1))
    assert bad == 0, f"{bad} of {len(summaries)} rows fall outside the window"


def _hotmail_or_skip() -> GraphMailbox:
    if not (server._cache_dir() / "hotmail.json").exists():
        pytest.skip("needs a cached hotmail token")
    try:
        client_id = server._hotmail_client_id()
    except ValueError:
        pytest.skip("needs the hotmail client ID")
    auth = DeviceCodeAuth(client_id, server.GRAPH_SCOPES, server._cache_dir() / "hotmail.json", interactive=False)
    return GraphMailbox(auth, account="hotmail")


@pytest.mark.parametrize("how", ["list", "search"])
def test_a_hotmail_window_keeps_to_it_and_comes_back_newest_first(how):
    """Listing is a $filter, search a KQL `received` term, and Graph's search
    order is not documented as newest first; this is where it is observed."""
    mailbox = _hotmail_or_skip()
    window = {"limit": LIMIT, "since": WINDOW_SINCE, "before": WINDOW_BEFORE}
    try:
        if how == "list":
            summaries, _ = _within_budget(lambda: mailbox.list_recent(**window))
        else:
            # A term nearly every message carries, so the window is what narrows it.
            summaries, _ = _within_budget(lambda: mailbox.search("a OR e OR the OR de", **window))
    except SignInRequired:
        pytest.skip("the hotmail refresh token no longer works; run `uv run agent-mail login hotmail`")
    if not summaries:
        pytest.skip("nothing arrived in hotmail that week")
    bad = _outside(summaries, timedelta(0))
    assert bad == 0, f"{bad} of {len(summaries)} rows fall outside the window"
    received = [m.received for m in summaries]
    assert received == sorted(received, reverse=True)


# -- attachments --------------------------------------------------------------
# A fake cannot say whether Graph honours $select on a polymorphic collection or
# whether a server's MIME looks like ours, so the bytes are checked here. Fetched
# into memory only: nothing is written to disk.


@pytest.fixture(scope="module")
def imap_attachment(imap_listing):
    """One attachment per account, shared, because a Gmail read can take 40 s."""
    mailbox, summaries, _ = imap_listing
    for summary in summaries[:ATTACHMENT_SCAN]:
        listed = mailbox.read(summary.id).attachments
        if listed:
            return mailbox, summary.id, listed[0]
    pytest.skip(f"no attachment among the newest {ATTACHMENT_SCAN} messages")


def test_an_imap_attachment_fetches_at_its_listed_size(imap_attachment):
    mailbox, message_id, attachment = imap_attachment
    file = ImapAttachments(mailbox._connect).fetch(message_id, attachment.id)
    assert len(file.content) == attachment.size
    assert file.content, "the attachment came back empty"


def test_fetching_an_imap_attachment_does_not_mark_a_message_seen(imap_attachment):
    mailbox, message_id, attachment = imap_attachment
    folder, _, uid = message_id.rsplit(":", 2)

    def flags():
        conn = mailbox._connect()
        try:
            conn.select(f'"{folder}"', readonly=True)
            typ, data = conn.uid("FETCH", uid, "(FLAGS)")
            return b" ".join(d for d in data if isinstance(d, bytes))
        finally:
            conn.logout()

    before = flags()
    ImapAttachments(mailbox._connect).fetch(message_id, attachment.id)
    assert flags() == before


def test_a_hotmail_attachment_lists_and_downloads():
    if not (server._cache_dir() / "hotmail.json").exists():
        pytest.skip("needs a cached hotmail token")
    try:
        client_id = server._hotmail_client_id()
    except ValueError:
        pytest.skip("needs the hotmail client ID")
    auth = DeviceCodeAuth(client_id, server.GRAPH_SCOPES, server._cache_dir() / "hotmail.json", interactive=False)
    mailbox = GraphMailbox(auth, account="hotmail")
    try:
        summaries = mailbox.search("hasAttachments:true", limit=LIMIT)
    except SignInRequired:
        pytest.skip("the hotmail refresh token no longer works; run `uv run agent-mail login hotmail`")
    files = 0
    for summary in summaries:
        for attachment in mailbox.read(summary.id).attachments:
            assert attachment.id and attachment.name, "an attachment came back unnamed"
            if attachment.link or attachment.size > MAX_ATTACHMENT_BYTES:
                continue
            file = GraphAttachments(auth).fetch(summary.id, attachment.id)
            assert file.content, "the attachment came back empty"
            files += 1
            if files == 3:
                return
    if not files:
        pytest.skip("no downloadable attachment found in hotmail")
