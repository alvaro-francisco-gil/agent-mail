"""IMAP transport tests.

The fake records the commands issued. Asserting on what we ask the server
matters more than on a response we already control -- the same reasoning as
tests/test_graph.py, and the reason PEEK-versus-RFC822 is testable at all.
"""
import email
from datetime import date
from email.message import EmailMessage

import pytest

from agent_mail.imap import ImapMailbox, StaleMessageId
from agent_mail.models import Message, MessageSummary

ALL_MAIL = "[Gmail]/All Mail"


def rfc822(subject="Hello", sender="Brendan <b@example.com>",
           date="Wed, 29 Jul 2026 20:21:40 +0200", text="body text", html=None):
    m = EmailMessage()
    if sender is not None:
        m["From"] = sender
    if subject is not None:
        m["Subject"] = subject
    if date is not None:
        m["Date"] = date
    if text is not None and html is not None:
        m.set_content(text)
        m.add_alternative(html, subtype="html")
    elif html is not None:
        m.set_content(html, subtype="html")
    else:
        m.set_content(text or "")
    return m.as_bytes()


class FakeIMAP:
    def __init__(
        self, folders=("INBOX",), messages=None, uidvalidity=1000, uid_last=(), flags=None
    ):
        self.folders = list(folders)
        self.flags = flags or {}  # {folder: extra LIST flag, e.g. "\\All"}
        # {folder: {uid: raw_bytes}}
        self.messages = messages if messages is not None else {"INBOX": {12: rfc822()}}
        self.uidvalidity = uidvalidity
        self.commands = []
        self.selected = None
        self.logged_out = False
        # imaplib's attribute: bytes sent as a literal after the next command.
        self.literal = None
        self.literals = []  # (UID command, literal sent with it)
        self.fetched = []  # the UID set of each FETCH, as ints
        self.uid_last = set(uid_last)

    def list(self):
        self.commands.append(("LIST",))
        return "OK", [
            f'(\\HasNoChildren{(" " + self.flags[f]) if f in self.flags else ""}) "/" "{f}"'.encode()
            for f in self.folders
        ]

    def select(self, folder, readonly=False):
        self.commands.append(("SELECT", folder, readonly))
        self.selected = folder.strip('"')
        return "OK", [str(len(self.messages.get(self.selected, {}))).encode()]

    def status(self, folder, what):
        self.commands.append(("STATUS", folder, what))
        name = folder.strip('"')
        return "OK", [f'"{name}" (UIDVALIDITY {self.uidvalidity})'.encode()]

    def uid(self, command, *args):
        self.commands.append(("UID", command, *args))
        # What imaplib does: the pending literal goes with this command, then clears.
        self.literals.append((("UID", command, *args), self.literal))
        self.literal = None
        if command.upper() == "SEARCH":
            uids = sorted(self.messages.get(self.selected, {}))
            return "OK", [" ".join(str(u) for u in uids).encode()]
        if command.upper() == "FETCH":
            spec = args[1]
            uids = [int(u) for u in str(args[0]).split(",")]
            self.fetched.append(uids)
            folder = self.messages.get(self.selected, {})
            # A server answers in its own order -- ascending here, while the code
            # asks newest first -- and for UIDs it has, silently skipping the rest.
            data = []
            for seq, uid in enumerate(sorted(u for u in uids if u in folder), start=1):
                data.extend(self._fetch_one(seq, uid, folder[uid], spec))
            return "OK", data or [None]
        raise AssertionError(f"unexpected UID command {command}")

    def _fetch_one(self, seq, uid, raw, spec):
        """One message's share of imaplib's flat list: a (head, payload) tuple per
        literal, then the bytes after the last one. `UID n` leads the first head,
        or -- for the UIDs in `uid_last`, as RFC 3501 allows -- trails the literals."""
        uid_first = "" if uid in self.uid_last else f"UID {uid} "
        uid_after = f" UID {uid}" if uid in self.uid_last else ""
        parts = []
        if "HEADER.FIELDS" in spec:
            # Return only the named fields, as a server does -- wherever they
            # sit in the header block.
            msg = email.message_from_bytes(raw)
            wanted = ("From", "Subject", "Date", "Message-ID")
            block = "".join(f"{k}: {msg[k]}\r\n" for k in wanted if msg.get(k))
            parts.append((f"BODY[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)] {{{len(block)}}}",
                          block.encode()))
        msg = email.message_from_bytes(raw)
        part1 = msg.get_payload(0) if msg.is_multipart() else msg
        if "BODY.PEEK[1.MIME]" in spec:
            mime = "".join(f"{k}: {v}\r\n" for k, v in part1.items())
            parts.append((f"BODY[1.MIME] {{{len(mime)}}}", mime.encode()))
        if "BODY.PEEK[1]<" in spec:
            # As transferred, and truncated, exactly as a server sends it.
            payload = part1.get_payload(decode=False)
            raw_payload = payload.encode() if isinstance(payload, str) else b""
            cap = int(spec.split("BODY.PEEK[1]<0.")[1].split(">")[0])
            raw_payload = raw_payload[:cap]
            parts.append((f"BODY[1]<0> {{{len(raw_payload)}}}", raw_payload))
        if not parts:
            parts.append((f"BODY[] {{{len(raw)}}}", raw))
        out = []
        for i, (head, payload) in enumerate(parts):
            head = f"{seq} ({uid_first}{head}" if i == 0 else f" {head}"
            out.append((head.encode(), payload))
        out.append(f"{uid_after})".encode())
        return out


    def logout(self):
        self.logged_out = True
        return "BYE", [b""]

    @property
    def issued(self):
        return [" ".join(str(p) for p in c) for c in self.commands]


def mailbox(conn, account="gmail"):
    return ImapMailbox(lambda: conn, account=account)


# --- what we ask the server -------------------------------------------------

def test_select_is_readonly_so_nothing_is_marked_seen():
    c = FakeIMAP()
    mailbox(c).list_recent()
    assert any(cmd[0] == "SELECT" and cmd[2] is True for cmd in c.commands)


def test_bodies_are_peeked_never_fetched_as_rfc822():
    """RFC822 sets the \\Seen flag. Reading his mail must not change his mailbox."""
    c = FakeIMAP()
    mailbox(c).list_recent()
    fetches = [i for i in c.issued if "FETCH" in i]
    assert fetches
    assert all("BODY.PEEK" in f for f in fetches)
    assert not any("RFC822" in f for f in fetches)


def test_a_summary_fetch_asks_for_named_headers_not_a_byte_prefix():
    """A byte prefix is not enough: DonDominio prepends a large spam-report block,
    so From/Subject/Date can sit past any fixed cap. Found against the real
    mailbox on 2026-09-30, after the first version returned blank summaries."""
    c = FakeIMAP()
    mailbox(c).list_recent()
    fetches = [i for i in c.issued if "FETCH" in i and "<0." not in i.split("BODY[1]")[0]]
    assert any("HEADER.FIELDS" in i for i in c.issued)


def test_the_snippet_fetch_is_capped_rather_than_pulling_whole_bodies():
    c = FakeIMAP()
    mailbox(c).list_recent()
    assert any("<0." in i for i in c.issued if "FETCH" in i)


def test_headers_are_found_even_behind_a_huge_header_block():
    junk = "".join(f"X-Spam-Report-{i}: {'x' * 80}\r\n" for i in range(80))
    raw = junk.encode() + rfc822(subject="findme", sender="Berto <berto@example.com>")
    c = FakeIMAP(messages={"INBOX": {1: raw}})
    [m] = mailbox(c).list_recent()
    assert m.subject == "findme"
    assert m.sender_address == "berto@example.com"


def test_search_passes_the_query_as_a_text_term():
    c = FakeIMAP()
    mailbox(c).search("insurance")
    assert any("TEXT" in i and "insurance" in i for i in c.issued)


def test_the_connection_is_closed_after_use():
    c = FakeIMAP()
    mailbox(c).list_recent()
    assert c.logged_out


# --- folder scope -----------------------------------------------------------

def test_a_spanish_gmail_all_mail_is_found_by_its_flag():
    todos = "[Gmail]/Todos"
    c = FakeIMAP(
        folders=("INBOX", "[Gmail]/Importantes", todos),
        messages={todos: {1: rfc822()}},
        flags={todos: "\\All"},
    )
    mailbox(c).list_recent()
    selected = [cmd[1].strip('"') for cmd in c.commands if cmd[0] == "SELECT"]
    assert selected == [todos]


def test_gmails_all_mail_is_used_alone_because_it_is_a_superset():
    c = FakeIMAP(folders=("INBOX", "Sent", ALL_MAIL), messages={ALL_MAIL: {1: rfc822()}})
    mailbox(c).list_recent()
    selected = [cmd[1].strip('"') for cmd in c.commands if cmd[0] == "SELECT"]
    assert selected == [ALL_MAIL]


def test_without_a_superset_folder_every_folder_is_walked():
    c = FakeIMAP(
        folders=("INBOX", "Sent", "Drafts"),
        messages={"INBOX": {1: rfc822()}, "Sent": {2: rfc822()}, "Drafts": {}},
    )
    mailbox(c, account="cultuvilla").list_recent()
    selected = [cmd[1].strip('"') for cmd in c.commands if cmd[0] == "SELECT"]
    assert set(selected) == {"INBOX", "Sent", "Drafts"}


def test_results_from_several_folders_come_back_newest_first():
    c = FakeIMAP(
        folders=("INBOX", "Sent"),
        messages={
            "INBOX": {1: rfc822(subject="older", date="Wed, 1 Jul 2026 10:00:00 +0000")},
            "Sent": {2: rfc822(subject="newer", date="Fri, 4 Sep 2026 10:00:00 +0000")},
        },
    )
    assert [m.subject for m in mailbox(c, account="cultuvilla").list_recent()] == ["newer", "older"]


def test_only_the_newest_uids_are_fetched_rather_than_the_whole_folder():
    """The first version fetched every matching UID and truncated afterwards,
    which hung for two minutes against Gmail's All Mail. IMAP UIDs ascend with
    arrival, so the highest are the newest: anything below a folder's top `limit`
    is older than `limit` messages in that same folder and cannot make the global
    newest `limit`."""
    c = FakeIMAP(messages={"INBOX": {u: rfc822() for u in range(1, 51)}})
    mailbox(c).list_recent(limit=3)
    assert c.fetched == [[50, 49, 48]]


# --- one FETCH per folder -----------------------------------------------------

def _dated_inbox(n, **kw):
    """n messages, UID u received on day u, subject "m<u>"."""
    return FakeIMAP(messages={"INBOX": {
        u: rfc822(subject=f"m{u}", date=f"Wed, {u} Jul 2026 10:00:00 +0000") for u in range(1, n + 1)
    }}, **kw)


def test_a_listing_makes_one_fetch_per_folder_not_one_per_message():
    c = FakeIMAP(
        folders=("INBOX", "Sent"),
        messages={"INBOX": {u: rfc822() for u in range(1, 6)},
                  "Sent": {u: rfc822() for u in range(10, 14)}},
    )
    assert len(mailbox(c, account="cultuvilla").list_recent(limit=20)) == 9
    assert c.fetched == [[5, 4, 3, 2, 1], [13, 12, 11, 10]]


def test_summaries_are_matched_by_their_uid_not_by_where_the_server_put_them():
    """The fake answers ascending, the code asks newest first, and two messages
    carry their UID after the literals rather than before."""
    c = _dated_inbox(5, uid_last={2, 4})
    got = mailbox(c).list_recent(limit=5)
    assert [m.subject for m in got] == ["m5", "m4", "m3", "m2", "m1"]
    assert [m.id.rsplit(":", 1)[1] for m in got] == ["5", "4", "3", "2", "1"]


def test_a_uid_the_server_does_not_answer_for_is_skipped():
    c = _dated_inbox(4)
    real = c.uid

    def forgetful(command, *args):
        typ, data = real(command, *args)
        if command.upper() == "FETCH":
            # Drop UID 3's share: its first head through its closing ")".
            start = next(i for i, d in enumerate(data) if isinstance(d, tuple) and b"UID 3 " in d[0])
            end = next(i for i in range(start, len(data)) if isinstance(data[i], bytes))
            data = data[:start] + data[end + 1:]
        return typ, data

    c.uid = forgetful
    assert [m.subject for m in mailbox(c).list_recent(limit=4)] == ["m4", "m2", "m1"]


def test_a_message_answered_without_literals_does_not_swallow_its_neighbours():
    """A server may answer NIL for every part, which imaplib hands back as one
    bare line; the message after it must still be found as its own."""
    c = _dated_inbox(3)
    real = c.uid

    def nil_for_two(command, *args):
        typ, data = real(command, *args)
        if command.upper() == "FETCH":
            start = next(i for i, d in enumerate(data) if isinstance(d, tuple) and b"UID 2 " in d[0])
            end = next(i for i in range(start, len(data)) if isinstance(data[i], bytes))
            nil = b"2 (UID 2 BODY[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)] NIL BODY[1.MIME] NIL)"
            data = data[:start] + [nil] + data[end + 1:]
        return typ, data

    c.uid = nil_for_two
    assert [m.subject for m in mailbox(c).list_recent(limit=3)] == ["m3", "m1"]


def test_a_large_limit_is_fetched_in_chunks_of_at_most_a_hundred():
    c = FakeIMAP(messages={"INBOX": {u: rfc822() for u in range(1, 251)}})
    assert len(mailbox(c).list_recent(limit=250)) == 250
    assert [len(s) for s in c.fetched] == [100, 100, 50]
    assert sorted(u for s in c.fetched for u in s) == list(range(1, 251))


def test_an_empty_folder_sends_no_fetch():
    c = FakeIMAP(messages={"INBOX": {}})
    assert mailbox(c).list_recent() == []
    assert c.fetched == []


def test_the_newest_are_the_ones_kept_when_a_folder_is_capped():
    c = FakeIMAP(messages={"INBOX": {
        1: rfc822(subject="old", date="Wed, 1 Jul 2026 10:00:00 +0000"),
        2: rfc822(subject="mid", date="Fri, 1 Aug 2026 10:00:00 +0000"),
        3: rfc822(subject="new", date="Mon, 1 Sep 2026 10:00:00 +0000"),
    }})
    assert [m.subject for m in mailbox(c).list_recent(limit=2)] == ["new", "mid"]


def test_the_limit_is_honoured_across_folders():
    c = FakeIMAP(
        folders=("INBOX", "Sent"),
        messages={"INBOX": {1: rfc822(), 2: rfc822()}, "Sent": {3: rfc822()}},
    )
    assert len(mailbox(c, account="cultuvilla").list_recent(limit=2)) == 2


# --- ids --------------------------------------------------------------------

# --- a window of dates ---------------------------------------------------------

def _searches(c):
    return [cmd for cmd in c.commands if cmd[:2] == ("UID", "SEARCH")]


def test_no_window_sends_the_same_search_as_before():
    c = FakeIMAP()
    mailbox(c).list_recent()
    mailbox(c).search("insurance")
    assert [cmd[3:] for cmd in _searches(c)] == [("ALL",), ("TEXT", '"insurance"')]


def test_a_window_is_sent_as_since_and_before_in_rfc3501_date_form():
    c = FakeIMAP()
    mailbox(c).list_recent(since=date(2025, 3, 1), before=date(2025, 4, 1))
    [search] = _searches(c)
    assert search[3:] == ("SINCE", "01-Mar-2025", "BEFORE", "01-Apr-2025", "ALL")


def test_either_end_of_the_window_can_be_left_open():
    c = FakeIMAP()
    mailbox(c).list_recent(since=date(2025, 12, 9))
    mailbox(c).search("x", before=date(2025, 1, 31))
    assert [cmd[3:] for cmd in _searches(c)] == [
        ("SINCE", "09-Dec-2025", "ALL"),
        ("BEFORE", "31-Jan-2025", "TEXT", '"x"'),
    ]


def test_the_month_is_english_whatever_the_locale():
    from agent_mail.imap import _imap_date
    assert [_imap_date(date(2025, m, 1))[3:6] for m in range(1, 13)] == [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def test_the_window_is_sent_in_every_folder():
    c = FakeIMAP(folders=("INBOX", "Archive"), messages={"INBOX": {1: rfc822()}, "Archive": {2: rfc822()}})
    mailbox(c).search("x", since=date(2025, 3, 1))
    searches = _searches(c)
    assert len(searches) == 2
    assert all("SINCE" in cmd and "01-Mar-2025" in cmd for cmd in searches)


def test_a_leading_charset_stays_first_when_dates_are_added():
    """RFC 3501 puts CHARSET before every search key. The non-ASCII search path
    (PR #11) sends CHARSET UTF-8 ... TEXT with the term as a trailing literal."""
    from agent_mail.imap import _dated
    assert _dated(("CHARSET", "UTF-8", "TEXT"), date(2025, 3, 1), date(2025, 4, 1)) == (
        "CHARSET", "UTF-8", "SINCE", "01-Mar-2025", "BEFORE", "01-Apr-2025", "TEXT")


def test_an_id_carries_folder_uidvalidity_and_uid():
    c = FakeIMAP(messages={"INBOX": {12: rfc822()}})
    [m] = mailbox(c).list_recent()
    assert m.id == "INBOX:1000:12"


def test_a_folder_with_a_space_survives_the_round_trip():
    c = FakeIMAP(folders=(ALL_MAIL,), messages={ALL_MAIL: {7: rfc822()}})
    [m] = mailbox(c).list_recent()
    assert mailbox(FakeIMAP(folders=(ALL_MAIL,), messages={ALL_MAIL: {7: rfc822()}})).read(m.id)


def test_reading_a_stale_id_is_refused_rather_than_returning_another_message():
    """UIDs are reassigned when UIDVALIDITY changes, so a stale id points at
    whatever now holds that number."""
    c = FakeIMAP(messages={"INBOX": {12: rfc822()}}, uidvalidity=9999)
    with pytest.raises(StaleMessageId, match="1000"):
        mailbox(c).read("INBOX:1000:12")


def test_a_malformed_id_is_refused_clearly():
    with pytest.raises(ValueError, match="not an agent-mail message id"):
        mailbox(FakeIMAP()).read("abc")


# --- normalisation ----------------------------------------------------------

def test_read_returns_a_full_message_with_the_plain_text_part():
    c = FakeIMAP(messages={"INBOX": {12: rfc822(text="the real body", html="<p>ignore</p>")}})
    m = mailbox(c).read("INBOX:1000:12")
    assert isinstance(m, Message)
    assert "the real body" in m.body_text
    assert "<p>" not in m.body_text


def test_an_html_only_message_is_reduced_to_text():
    c = FakeIMAP(messages={"INBOX": {12: rfc822(text=None, html="<p>Hola <b>Álvaro</b></p>")}})
    m = mailbox(c).read("INBOX:1000:12")
    assert "Hola" in m.body_text and "Álvaro" in m.body_text
    assert "<p>" not in m.body_text


def test_the_sender_is_split_into_name_and_address():
    c = FakeIMAP(messages={"INBOX": {12: rfc822(sender="Brendan <b@example.com>")}})
    [m] = mailbox(c).list_recent()
    assert (m.sender_name, m.sender_address) == ("Brendan", "b@example.com")


def test_the_date_is_normalised_to_the_iso_shape_graph_returns():
    c = FakeIMAP(messages={"INBOX": {12: rfc822(date="Wed, 29 Jul 2026 20:21:40 +0200")}})
    [m] = mailbox(c).list_recent()
    assert m.received.startswith("2026-07-29T")


def test_a_message_missing_its_headers_yields_blanks_rather_than_raising():
    """models.py's rule: a mailbox is full of malformed mail and a tool call that
    dies on one of them is worse than one returning a blank subject."""
    c = FakeIMAP(messages={"INBOX": {12: rfc822(sender=None, subject=None, date=None)}})
    [m] = mailbox(c).list_recent()
    assert (m.sender_address, m.subject, m.received) == ("", "", "")


def test_list_recent_returns_summaries_not_full_messages():
    c = FakeIMAP()
    assert [type(m) for m in mailbox(c).list_recent()] == [MessageSummary]


def test_the_account_name_is_carried_onto_every_result():
    c = FakeIMAP()
    [m] = mailbox(c, account="cultuvilla").list_recent()
    assert m.account == "cultuvilla"


# --- the security property --------------------------------------------------

def test_no_write_methods_exist():
    """Read-only is the absence of a code path. Send arrives as its own module,
    behind its own approval, not as a method here."""
    surface = {name for name in dir(ImapMailbox) if not name.startswith("_")}
    assert surface == {"list_recent", "search", "read"}


# --- H3: IMAP command injection ---------------------------------------------
# Found by the security review of 2026-09-30 and confirmed against the real
# server on 2026-10-15: a query carrying CRLF became a second command, and the
# server executed it. That defeats read-only, which is the whole promise of this
# package, so these are the tests that matter most in this file.

CRLF_PAYLOAD = "x\r\nA1 EXPUNGE"


def test_a_query_carrying_crlf_is_refused():
    c = FakeIMAP()
    with pytest.raises(ValueError, match="control character"):
        mailbox(c).search(CRLF_PAYLOAD)
    assert not any("EXPUNGE" in i for i in c.issued)


def test_a_query_carrying_a_bare_newline_is_refused():
    with pytest.raises(ValueError, match="control character"):
        mailbox(FakeIMAP()).search("x\nA1 EXPUNGE")


def test_a_query_carrying_a_nul_is_refused():
    with pytest.raises(ValueError, match="control character"):
        mailbox(FakeIMAP()).search("x\x00y")


def test_nothing_is_sent_when_a_query_is_refused():
    """The guard must run before a connection is opened, not after."""
    opened = []

    def connect():
        opened.append(True)
        return FakeIMAP()

    with pytest.raises(ValueError, match="control character"):
        ImapMailbox(connect, account="gmail").search(CRLF_PAYLOAD)
    assert opened == []


def test_a_folder_smuggled_through_a_message_id_is_refused():
    """read() takes the folder from the id, so the id is an injection surface
    too -- a crafted one would otherwise reach SELECT unquoted."""
    c = FakeIMAP()
    with pytest.raises(ValueError, match="control character"):
        mailbox(c).read("INBOX\r\nA1 EXPUNGE:1000:12")
    assert not any("EXPUNGE" in i for i in c.issued)


def test_a_multi_word_query_is_sent_as_one_quoted_string():
    """Unquoted, `clean drafts` is two search keys rather than one phrase, so
    this was a correctness bug as well as a security one."""
    c = FakeIMAP()
    mailbox(c).search("clean drafts")
    assert any('"clean drafts"' in i for i in c.issued)


def test_a_quote_inside_a_query_is_escaped_not_refused():
    c = FakeIMAP()
    mailbox(c).search('say "hello"')
    assert any(r'\"hello\"' in i for i in c.issued)


def test_a_non_ascii_query_is_sent_as_a_utf8_literal():
    """Gmail answers BAD to `CHARSET UTF-8 TEXT "término"`; the literal form is
    what RFC 3501 allows for any string, so it is the one path for every server."""
    c = FakeIMAP()
    mailbox(c).search("sesión")
    searches = [(cmd, lit) for cmd, lit in c.literals if cmd[:2] == ("UID", "SEARCH")]
    assert searches == [(("UID", "SEARCH", "CHARSET", "UTF-8", "TEXT"), "sesión".encode("utf-8"))]


def test_a_dated_non_ascii_query_keeps_charset_first_and_the_literal_last():
    """The two features meet in `search`: dates go after CHARSET UTF-8, and TEXT
    stays last so the trailing literal still attaches to it."""
    c = FakeIMAP()
    mailbox(c).search("sesión", since=date(2025, 3, 1), before=date(2025, 4, 1))
    searches = [(cmd, lit) for cmd, lit in c.literals if cmd[:2] == ("UID", "SEARCH")]
    assert searches == [(("UID", "SEARCH", "CHARSET", "UTF-8", "SINCE", "01-Mar-2025",
                          "BEFORE", "01-Apr-2025", "TEXT"), "sesión".encode("utf-8"))]


def test_the_literal_is_set_again_for_every_folder():
    """imaplib clears `literal` after one command, so each folder's SEARCH needs
    it set afresh -- otherwise the second folder sends a SEARCH with no term."""
    c = FakeIMAP(folders=("INBOX", "Archive"), messages={"INBOX": {1: rfc822()}, "Archive": {2: rfc822()}})
    mailbox(c).search("término")
    sent = [lit for cmd, lit in c.literals if cmd[:2] == ("UID", "SEARCH")]
    assert sent == ["término".encode("utf-8")] * 2


def test_the_literal_does_not_leak_into_the_fetches():
    c = FakeIMAP()
    mailbox(c).search("sesión")
    fetched = [lit for cmd, lit in c.literals if cmd[:2] == ("UID", "FETCH")]
    assert fetched and all(lit is None for lit in fetched)
    assert c.literal is None


def test_an_ascii_query_is_still_quoted_and_sends_no_literal():
    c = FakeIMAP()
    mailbox(c).search("invoice")
    assert ("UID", "SEARCH", None, "TEXT", '"invoice"') in c.commands
    assert all(lit is None for _, lit in c.literals)


def test_a_non_ascii_query_carrying_crlf_is_still_refused_before_connecting():
    """A literal could carry CR/LF safely, but the refusal is the documented
    control and stays in force on the new path too."""
    opened = []

    def connect():
        opened.append(True)
        return FakeIMAP()

    with pytest.raises(ValueError, match="control character"):
        ImapMailbox(connect, account="gmail").search("sesión\r\nA1 EXPUNGE")
    assert opened == []


def test_a_message_with_a_broken_subject_does_not_cost_the_listing():
    broken = b"From: a@x.com\r\nSubject: =?utf-8?b?abcde?=\r\n\r\nbody"
    c = FakeIMAP(messages={"INBOX": {1: broken, 2: rfc822(subject="good")}})
    assert {m.subject for m in mailbox(c).list_recent()} == {"good", "=?utf-8?b?abcde?="}
