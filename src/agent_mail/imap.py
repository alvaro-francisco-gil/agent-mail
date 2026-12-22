"""Read-only IMAP mailbox, for the providers that will not issue a read-only token.

Gmail's `gmail.readonly` is a Google *restricted* scope: an OAuth token for it
costs either a re-authorisation every seven days or a paid CASA assessment. A
DonDominio mailbox has no read-only credential at all. Both are reached here with
a password that can also send, which was a deliberate trade -- and the reason this
module has no write path of any kind. Send, when it exists, is its own module
behind its own approval prompt.

Two things are load-bearing and easy to undo by accident:

  * **Every fetch uses BODY.PEEK.** A plain RFC822 fetch sets the \\Seen flag, and
    reading somebody's mail must not change their mailbox.
  * **Every SELECT is readonly.** Belt to the same braces.

Ids carry the folder and the UIDVALIDITY as well as the UID, because an IMAP UID
is unique only within one folder and only until the server renumbers. A bare UID
would silently read a different message after a renumber.
"""

from __future__ import annotations

import email
import re
from datetime import date
from typing import Callable, Iterable

from .models import Message, MessageSummary, imap_body_text

# Folders that already contain every message, so walking the rest is waste.
# Gmail's own superset; it excludes Trash and Spam, which is Gmail's semantics
# rather than ours.
SUPERSET_FOLDERS = ("[Gmail]/All Mail",)

# A summary asks for three named header fields rather than a byte prefix of the
# message. A prefix looks sufficient and is not: DonDominio prepends a large
# spam-report block, so From, Subject and Date can sit several kilobytes in, and
# the first version of this returned blank summaries for every message in that
# mailbox. Naming the fields is also far less data.
SUMMARY_FIELDS = "(FROM SUBJECT DATE MESSAGE-ID)"

# The snippet needs part 1's MIME header as well as its first bytes, because
# BODY[1] arrives as transferred -- base64 without its Content-Transfer-Encoding
# is gibberish, and a gibberish snippet is worse than none.
SNIPPET_BYTES = 600
SNIPPET_CHARS = 200

SUMMARY_SPEC = (
    f"(UID BODY.PEEK[HEADER.FIELDS {SUMMARY_FIELDS}] "
    f"BODY.PEEK[1.MIME] BODY.PEEK[1]<0.{SNIPPET_BYTES}>)"
)

_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+"[^"]*"\s+(?P<name>.+)$')


class StaleMessageId(Exception):
    """The folder was renumbered, so this id no longer means what it meant."""


def encode_id(folder: str, uidvalidity: str | int, uid: str | int) -> str:
    return f"{folder}:{uidvalidity}:{uid}"


def decode_id(message_id: str) -> tuple[str, str, str]:
    """Split from the right, so a folder name containing a colon survives."""
    parts = message_id.rsplit(":", 2)
    if len(parts) != 3 or not all(parts) or not parts[1].isdigit() or not parts[2].isdigit():
        raise ValueError(
            f"{message_id!r} is not an agent-mail message id; expected "
            "folder:uidvalidity:uid, as returned by mail_search or mail_list_recent"
        )
    # The folder half reaches SELECT and STATUS, so an id is an injection surface
    # too. Checked here rather than at the call site, so every caller is covered
    # and the refusal happens before a connection is opened.
    _reject_control_chars(parts[0], "the folder in a message id")
    return parts[0], parts[1], parts[2]


# An IMAP quoted string cannot carry CR, LF or NUL: they end the command. So a
# value containing one cannot be escaped, only refused. This is the fix for the
# injection found by the security review of 2026-09-30 and confirmed against a
# live server on 2026-10-15, where a search query of "x\\r\\nA1 CAPABILITY" had its
# second command executed. Unrefused, the same shape reaches EXPUNGE, STORE and
# APPEND, and the read-only promise of this package becomes false.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _reject_control_chars(value: str, what: str) -> str:
    found = _CONTROL.search(value)
    if found:
        raise ValueError(
            f"{what} contains a control character ({found.group(0)!r}), which "
            "cannot appear in an IMAP command and would be read as a second one"
        )
    return value


def _quote(value: str) -> str:
    """An IMAP quoted string: backslash and quote escaped, controls refused."""
    _reject_control_chars(value, "value")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# RFC 3501's date-text months, in English whatever the locale -- strftime("%b")
# would follow it.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _imap_date(day: date) -> str:
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _dated(criteria: tuple[str, ...], since: date | None, before: date | None) -> tuple[str, ...]:
    """SINCE / BEFORE added to the search keys.

    RFC 3501 defines both on the internal date (when the server took the message
    in), disregarding time and zone: SINCE is on or after, BEFORE strictly before,
    which is exactly since-inclusive, before-exclusive. A leading CHARSET argument
    must stay first, so the dates go after it.
    """
    keys = []
    if since:
        keys += ["SINCE", _imap_date(since)]
    if before:
        keys += ["BEFORE", _imap_date(before)]
    if not keys:
        return tuple(criteria)
    head = 2 if criteria[:1] == ("CHARSET",) else 0
    return (*criteria[:head], *keys, *criteria[head:])


def _folders(conn) -> list[tuple[str, bytes]]:
    """Every selectable folder, with its LIST flags."""
    typ, lines = conn.list()
    folders = []
    for line in lines or []:
        if line is None:
            continue
        raw = line if isinstance(line, bytes) else str(line).encode()
        match = _LIST_LINE.match(raw.strip())
        if not match:
            continue
        if b"\\Noselect" in match.group("flags"):
            continue
        folders.append((match.group("name").decode().strip().strip('"'), match.group("flags")))
    return folders


def _folder_names(conn) -> list[str]:
    return [name for name, _ in _folders(conn)]


def _scope(conn) -> list[str]:
    """One superset folder if the server has one, otherwise every folder.

    The hotmail side reads the whole mailbox -- Graph's /me/messages spans
    folders -- so a message filed out of the inbox stays visible. Matching that
    is the point; an INBOX-only scope would quietly make mail invisible.
    """
    folders = _folders(conn)
    names = [name for name, _ in folders]
    # RFC 6154 \\All marks the superset whatever the account's language calls it
    # (a Spanish Gmail lists "[Gmail]/Todos", and walking every folder returned each
    # message two or three times).
    for name, flags in folders:
        if b"\\All" in flags.split():
            return [name]
    for superset in SUPERSET_FOLDERS:
        if superset in names:
            return [superset]
    return names or ["INBOX"]


def _uidvalidity(conn, folder: str) -> str:
    typ, data = conn.status(_quote(folder), "(UIDVALIDITY)")
    for item in data or []:
        raw = item if isinstance(item, bytes) else str(item).encode()
        found = re.search(rb"UIDVALIDITY\s+(\d+)", raw)
        if found:
            return found.group(1).decode()
    return "0"


def _literals(data) -> list[tuple[bytes, bytes]]:
    """imaplib hands each literal back as (response-head, payload)."""
    out = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], (bytes, bytearray)):
            head = item[0] if isinstance(item[0], (bytes, bytearray)) else b""
            out.append((bytes(head), bytes(item[1])))
    return out


def _literal(parts, marker: bytes) -> bytes | None:
    for head, payload in parts:
        if marker in head:
            return payload
    return None


# A FETCH response's first line, as imaplib hands it back: "<seq> (" with the
# "* " and "FETCH" stripped. Every later piece of the same message begins with a
# space or ")", so this is what marks where the next message starts.
_FETCH_HEAD = re.compile(rb"^\d+ \(")
_FETCH_UID = re.compile(rb"(?:^|[ (])UID (\d+)")

# UIDs per FETCH command, so a large `limit` keeps the command line short.
FETCH_CHUNK = 100


def _by_message(data) -> list[tuple[list[tuple[bytes, bytes]], bytes]]:
    """Split a multi-message FETCH response into (literals, all non-literal text).

    imaplib returns one flat list: a (head, payload) tuple per literal, and a bare
    bytes item for whatever follows the last literal -- or for a whole message that
    had none. A head shaped "<seq> (" opens a message; everything else continues
    the one before it.
    """
    messages: list[tuple[list[tuple[bytes, bytes]], list[bytes]]] = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], (bytes, bytearray)):
            head = bytes(item[0]) if isinstance(item[0], (bytes, bytearray)) else b""
            literal = (head, bytes(item[1]))
        elif isinstance(item, (bytes, bytearray)):
            head, literal = bytes(item), None
        else:
            continue
        if _FETCH_HEAD.match(head) or not messages:
            messages.append(([], []))
        literals, text = messages[-1]
        text.append(head)
        if literal is not None:
            literals.append(literal)
    return [(literals, b" ".join(text)) for literals, text in messages]


def _fetch_summaries(conn, uids: list[bytes]) -> dict[bytes, list[tuple[bytes, bytes]]]:
    """SUMMARY_SPEC for every UID in `uids`, one UID FETCH per chunk, keyed by UID.

    Each message's UID is read from its own response, never inferred from its
    position: a server answers in its own order, and RFC 3501 lets `UID n` sit
    before or after the literals. A UID the server did not answer for is absent.
    """
    found: dict[bytes, list[tuple[bytes, bytes]]] = {}
    for start in range(0, len(uids), FETCH_CHUNK):
        chunk = uids[start:start + FETCH_CHUNK]
        typ, data = conn.uid("FETCH", b",".join(chunk).decode(), SUMMARY_SPEC)
        for literals, text in _by_message(data):
            uid = _FETCH_UID.search(text)
            if uid:
                found[uid.group(1)] = literals
    return found


def _raw_message(data) -> bytes | None:
    parts = _literals(data)
    return parts[0][1] if parts else None


def _fetch(conn, uid: str, spec: str) -> bytes | None:
    typ, data = conn.uid("FETCH", str(uid), spec)
    return _raw_message(data)


def _snippet(mime_header: bytes | None, body: bytes | None) -> str:
    """Decode part 1 using its own MIME header, so transfer encodings survive.

    A truncated base64 payload can fail to decode; an empty snippet is the right
    answer then, since the fields that identify a message are the headers.
    """
    if not body:
        return ""
    try:
        part = email.message_from_bytes((mime_header or b"") + b"\r\n" + body)
        text = imap_body_text(part) or body.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a snippet must never fail a listing
        text = body.decode("utf-8", "replace")
    return re.sub(r"\s+", " ", text).strip()[:SNIPPET_CHARS]


def _search(conn, criteria, literal: bytes | None):
    """UID SEARCH, with `literal` sent as the last argument when given.

    imaplib appends ` {n}` to the command and sends `conn.literal` after the
    server's continuation, then clears it -- so it is set here, immediately
    before the one command it belongs to, once per folder.
    """
    if literal is None:
        return conn.uid("SEARCH", None, *criteria)
    conn.literal = literal
    try:
        return conn.uid("SEARCH", *criteria)
    finally:
        conn.literal = None


def _message_bytes(connect: Callable[[], object], message_id: str) -> bytes:
    """One whole message by id, readonly and with PEEK. attachments.py reads through
    this too, so there is one path to a message and it cannot mark anything."""
    folder, uidvalidity, uid = decode_id(message_id)
    conn = connect()
    try:
        live = _uidvalidity(conn, folder)
        if live != uidvalidity:
            raise StaleMessageId(
                f"{folder} was renumbered since this id was issued "
                f"(UIDVALIDITY was {uidvalidity}, is now {live}); search again"
            )
        conn.select(_quote(folder), readonly=True)
        raw = _fetch(conn, uid, "(UID BODY.PEEK[])")
        if raw is None:
            raise ValueError(f"no message {uid} in {folder}")
        return raw
    finally:
        ImapMailbox._close(conn)


class ImapMailbox:
    """The three read operations, and nothing else.

    There is no send, no delete, no mark-as-read and no draft method, and a test
    asserts on the public surface so it cannot be widened by accident.
    """

    def __init__(self, connect: Callable[[], object], account: str = "gmail"):
        self._connect = connect
        self.account = account

    # -- the three operations ------------------------------------------------

    def list_recent(self, limit: int = 20, *, since: date | None = None,
                    before: date | None = None) -> list[MessageSummary]:
        return self._summaries(_dated(("ALL",), since, before), limit)

    def search(self, query: str, limit: int = 20, *, since: date | None = None,
               before: date | None = None) -> list[MessageSummary]:
        """Quoted, not interpolated.

        Unquoted, a multi-word query was parsed as several search keys -- so this
        was a correctness bug as well as the injection one. Validation happens
        before any connection is opened.
        """
        _reject_control_chars(query, "the search query")
        if query.isascii():
            return self._summaries(_dated(("TEXT", _quote(query)), since, before), limit)
        # A non-ASCII term goes as a CHARSET UTF-8 literal. Gmail answers BAD to the
        # quoted form; a literal is the RFC 3501 form for any string, so one path
        # serves both servers. Control characters stay refused above even though
        # a literal could carry them: that refusal is the documented control.
        return self._summaries(_dated(("CHARSET", "UTF-8", "TEXT"), since, before),
                               limit, literal=query.encode("utf-8"))

    def read(self, message_id: str) -> Message:
        raw = _message_bytes(self._connect, message_id)
        return Message.from_imap(email.message_from_bytes(raw), self.account, message_id)

    # -- internals -----------------------------------------------------------

    def _summaries(self, criteria: Iterable[str], limit: int,
                   literal: bytes | None = None) -> list[MessageSummary]:
        conn = self._connect()
        found: list[MessageSummary] = []
        try:
            for folder in _scope(conn):
                found.extend(self._folder_summaries(conn, folder, criteria, limit, literal))
        finally:
            self._close(conn)
        found.sort(key=lambda m: m.received, reverse=True)
        return found[:limit]

    def _folder_summaries(self, conn, folder, criteria, limit,
                          literal: bytes | None = None) -> list[MessageSummary]:
        conn.select(_quote(folder), readonly=True)
        uidvalidity = _uidvalidity(conn, folder)
        typ, data = _search(conn, criteria, literal)
        uids = (data[0] or b"").split() if data else []
        out = []
        # UIDs ascend with arrival, so the newest are at the end. Fetch only that
        # many: anything below a folder's top `limit` is older than `limit`
        # messages in the same folder, so it cannot reach the merged top `limit`.
        # Fetching the lot first and truncating afterwards is correct and hangs
        # for minutes against Gmail's All Mail, which is how this was found.
        # And fetch them in one UID FETCH, not one round trip each: the count was
        # the hang, the one-at-a-time shape was the rest of the wait.
        newest = uids[-max(limit, 1):][::-1]
        fetched = _fetch_summaries(conn, newest) if newest else {}
        for uid in newest:
            parts = fetched.get(uid, [])
            headers = _literal(parts, b"HEADER.FIELDS")
            if headers is None:
                continue
            out.append(MessageSummary.from_imap(
                email.message_from_bytes(headers), self.account,
                encode_id(folder, uidvalidity, uid.decode()),
                snippet=_snippet(_literal(parts, b"BODY[1.MIME]"),
                                 _literal(parts, b"BODY[1]<")),
            ))
        return out

    @staticmethod
    def _close(conn) -> None:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001 - a failed logout must not lose results
            pass
