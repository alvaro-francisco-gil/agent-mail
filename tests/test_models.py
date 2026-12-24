import email

import pytest

from agent_mail.models import Message, MessageSummary

GRAPH_MESSAGE = {
    "id": "AAMkAGUAAAwTW09AAA=",
    "subject": "Clean drafts from counsel",
    "from": {"emailAddress": {"name": "Brendan", "address": "b@example.com"}},
    "receivedDateTime": "2026-09-22T14:03:11Z",
    "bodyPreview": "Matt has finished the review",
}


def test_from_graph_normalises_sender_and_date():
    s = MessageSummary.from_graph(GRAPH_MESSAGE, account="hotmail")
    assert s.sender_address == "b@example.com"
    assert s.sender_name == "Brendan"
    assert s.received == "2026-09-22T14:03:11Z"
    assert s.subject == "Clean drafts from counsel"
    assert s.account == "hotmail"


def test_from_graph_tolerates_missing_sender():
    """Graph omits `from` on drafts and some calendar items. A KeyError here
    surfaces to the caller as an opaque MCP failure, so absence must be a
    normal case rather than an error."""
    s = MessageSummary.from_graph({"id": "x"}, account="hotmail")
    assert s.sender_address == ""
    assert s.sender_name == ""
    assert s.subject == ""
    assert s.received == ""


def test_from_graph_tolerates_null_sender_rather_than_missing():
    """Graph sends an explicit null often enough that `.get("from", {})`
    is not sufficient on its own."""
    raw = dict(GRAPH_MESSAGE, **{"from": None})
    s = MessageSummary.from_graph(raw, account="hotmail")
    assert s.sender_address == ""


def test_message_carries_body_text():
    raw = dict(GRAPH_MESSAGE, body={"contentType": "text", "content": "Hi Alvaro,\n\nMatt has"})
    m = Message.from_graph(raw, account="hotmail")
    assert m.body_text.startswith("Hi Alvaro,")
    assert m.subject == "Clean drafts from counsel"


def test_message_is_a_summary():
    """server.py must never branch on provider or on summary-vs-full."""
    raw = dict(GRAPH_MESSAGE, body={"content": "x"})
    assert isinstance(Message.from_graph(raw, account="hotmail"), MessageSummary)


def test_frozen():
    s = MessageSummary.from_graph(GRAPH_MESSAGE, account="hotmail")
    try:
        s.subject = "tampered"
    except Exception as exc:
        assert "frozen" in str(exc).lower() or exc.__class__.__name__ == "FrozenInstanceError"
    else:
        raise AssertionError("MessageSummary must be immutable")


# --- RFC 2047 encoded headers ----------------------------------------------
# Non-ASCII headers travel encoded. Graph hands them over already decoded, so the
# IMAP side must too or Spanish subjects arrive as =?utf-8?b?...?= -- which is what
# the real gmail mailbox returned on 2026-09-30.

def _headers(raw: str):
    import email
    return email.message_from_string(raw)


def test_an_encoded_subject_is_decoded():
    msg = _headers("Subject: Nuevo inicio de =?utf-8?b?c2VzacOzbg==?=\n\n")
    assert MessageSummary.from_imap(msg, "gmail", "i").subject == "Nuevo inicio de sesión"


def test_an_encoded_sender_name_is_decoded():
    msg = _headers("From: =?utf-8?q?Jos=C3=A9?= <j@example.com>\n\n")
    summary = MessageSummary.from_imap(msg, "gmail", "i")
    assert (summary.sender_name, summary.sender_address) == ("José", "j@example.com")


def test_an_undecodable_header_is_passed_through_rather_than_raising():
    msg = _headers("Subject: =?bogus-charset?q?x?=\n\n")
    assert MessageSummary.from_imap(msg, "gmail", "i").subject


def test_summaries_carry_the_message_id_header():
    import email

    """The ledger matches on it, because folder-scoped ids change on a move."""
    msg = email.message_from_bytes(b"Message-ID: <abc@example.com>\r\nSubject: x\r\n\r\n")
    assert MessageSummary.from_imap(msg, "gmail", "i").internet_id == "<abc@example.com>"
    assert MessageSummary.from_graph({"internetMessageId": "<g@x>"}, "hotmail").internet_id == "<g@x>"


# --- malformed headers cost only their own field ------------------------------

def _summary(raw: bytes) -> MessageSummary:
    return MessageSummary.from_imap(email.message_from_bytes(raw + b"\r\n\r\n"), "gmail", "i")


def test_an_undecodable_base64_word_is_passed_through():
    assert _summary(b"Subject: =?utf-8?b?abcde?=").subject == "=?utf-8?b?abcde?="


def test_an_undecodable_sender_name_keeps_the_address():
    summary = _summary(b"From: =?utf-8?b?abcde?= <a@x.com>")
    assert (summary.sender_name, summary.sender_address) == ("=?utf-8?b?abcde?=", "a@x.com")


@pytest.mark.parametrize("date, received", [
    (b"Fri, 31 Dec 9999 23:59:59 -0500", ""),  # past datetime's last year once in UTC
    (b"Wed, 29 Jul 2026 20:21:40 +0200 (\xe9)", "2026-07-29T18:21:40Z"),
    (b"not a date \xe9", ""),
])
def test_an_odd_date_never_raises(date, received):
    assert _summary(b"Date: " + date).received == received


@pytest.mark.parametrize("sender, expected", [
    # The comma is inside the encoded word, so it separates nothing.
    (b"=?utf-8?q?P=C3=A9rez=2C_Ana?= <ana@x.com>", ("P\u00e9rez, Ana", "ana@x.com")),
    # An encoded name cannot pass itself off as the address.
    (b"=?utf-8?q?boss=40good=2Ecom=2C?= <evil@x.com>", ("boss@good.com,", "evil@x.com")),
    # Some mailers encode the whole field, address and all.
    (b"=?utf-8?q?Jos=C3=A9_=3Cj=40x.com=3E?=", ("Jos\u00e9", "j@x.com")),
    (b"=?utf-8?q?Jos=C3=A9_=3Cj@x.com=3E?=", ("Jos\u00e9", "j@x.com")),
])
def test_a_sender_is_split_before_it_is_decoded(sender, expected):
    summary = _summary(b"From: " + sender)
    assert (summary.sender_name, summary.sender_address) == expected


def test_a_raw_8bit_sender_keeps_its_address():
    assert _summary("From: Jos\u00e9 <j@x.c>".encode()).sender_address == "j@x.c"
