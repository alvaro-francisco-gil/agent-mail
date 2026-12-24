import email
import html
import random
import re
import time

import pytest

from agent_mail.models import Message, MessageSummary, _strip_html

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
    (b"Jose =?utf-8?q?=3Cj=40x.com=3E?=", ("Jose", "j@x.com")),
    # Address punctuation left unescaped inside an encoded name.
    (b"=?UTF-8?Q?Ana_P=C3=A9rez_(via_Docs)?= <d@g.com>", ("Ana P\u00e9rez (via Docs)", "d@g.com")),
    (b"=?UTF-8?Q?Jos=C3=A9_(M?= =?UTF-8?Q?adrid)?= <a@b.com>", ("Jos\u00e9 (Madrid)", "a@b.com")),
    (b"=?UTF-8?Q?Canal:_X=C3=A9?= <a@x.com>", ("Canal: X\u00e9", "a@x.com")),
    (b"=?UTF-8?Q?P=C3=A9rez,_Ana?= <a@x.com>", ("P\u00e9rez, Ana", "a@x.com")),
    (b"a@x.com (=?UTF-8?Q?Jos=C3=A9?=)", ("Jos\u00e9", "a@x.com")),
    # Quoted first and encoded after.
    (b"=?utf-8?q?=22P=C3=A9rez=2C_Ana=22?= <a@x.com>", ("P\u00e9rez, Ana", "a@x.com")),
    # Encoded inside the address: read when plain, left alone when it could move the @.
    (b"=?UTF-8?Q?Jos=C3=A9?= <=?utf-8?q?j?=@x.com>", ("Jos\u00e9", "j@x.com")),
    (b"<=?utf-8?q?boss=40good=2Ecom=3E?=@evil.com>", ("", "=?utf-8?q?boss=40good=2Ecom=3E?=@evil.com")),
    # Raw text that looks like the placeholder used while splitting.
    (b"\x007\x00 <a@x.com>", ("7", "a@x.com")),
])
def test_a_sender_is_split_before_it_is_decoded(sender, expected):
    summary = _summary(b"From: " + sender)
    assert (summary.sender_name, summary.sender_address) == expected


def test_a_raw_8bit_sender_keeps_its_address():
    assert _summary("From: Jos\u00e9 <j@x.c>".encode()).sender_address == "j@x.c"


# --- which part is the body ----------------------------------------------------

def _mixed(*parts: str) -> Message:
    raw = 'Content-Type: multipart/mixed; boundary="B"\n\n' + "".join(f"--B\n{p}\n" for p in parts) + "--B--\n"
    return Message.from_imap(email.message_from_bytes(raw.encode("latin-1")), "gmail", "i")


HTML = "Content-Type: text/html\n\n<p>outer</p>"
FORWARD = "Content-Type: message/rfc822\n\nFrom: other@x.com\nContent-Type: text/plain\n\ninner"


def test_an_attached_messages_text_is_not_read_as_this_messages_own():
    message = _mixed(HTML, FORWARD)
    assert message.body_text == "outer"
    assert [a.content_type for a in message.attachments] == ["message/rfc822"]


def test_a_nameless_attached_text_is_not_the_body():
    attached = "Content-Type: text/plain\nContent-Disposition: attachment\n\nnotes"
    assert _mixed(attached, HTML).body_text == "outer"
    # With nothing else to show, it still is.
    assert _mixed(attached).body_text == "notes"


def test_a_blank_plain_part_does_not_hide_the_html():
    assert _mixed("Content-Type: text/plain\n\n  \n", HTML).body_text == "outer"


def test_a_list_footer_does_not_stand_in_for_a_blank_plain_version():
    alternative = ('Content-Type: multipart/alternative; boundary="A"\n\n'
                   "--A\nContent-Type: text/plain\n\n \n--A\nContent-Type: text/html\n\n<p>Real</p>\n--A--")
    footer = "Content-Type: text/plain\n\nlist footer"
    assert _mixed(alternative, footer).body_text == "Real"
    assert _mixed(footer, alternative).body_text == "list footer"


def test_plain_text_is_still_preferred_wherever_it_sits():
    assert _mixed(HTML, "Content-Type: text/plain\n\nplain").body_text == "plain"


def test_a_message_that_only_carries_another_shows_its_text():
    assert _mixed(FORWARD).body_text == "inner"
    root = email.message_from_string(FORWARD)
    assert Message.from_imap(root, "gmail", "i").body_text == "inner"


def test_a_blank_body_beside_an_attached_message_stays_blank():
    message = _mixed("Content-Type: text/html\n\n<div></div>", FORWARD)
    assert message.body_text == ""
    assert len(message.attachments) == 1


@pytest.mark.parametrize("charset", ["x-unknown", "iso-8859-8-i", "idna", "undefined", "a\0b"])
def test_a_charset_python_cannot_use_still_reads_as_text(charset):
    raw = f'Content-Type: text/plain; charset="{charset}"\n\nhello'
    assert Message.from_imap(email.message_from_string(raw), "gmail", "i").body_text == "hello"


@pytest.mark.parametrize("charset", ["idna", "undefined", "a\0b"])
@pytest.mark.parametrize("header", ["Content-Disposition: attachment; filename", "Content-Type: text/plain; name"])
def test_a_filename_python_cannot_decode_still_marks_an_attachment(header, charset):
    message = _mixed(f"{header}*={charset}''notes.txt\n\nx", HTML)
    assert message.body_text == "outer"
    assert [a.name for a in message.attachments] == ["notes.txt"]


# --- reducing HTML --------------------------------------------------------------

def test_html_reduction_matches_the_plain_regexes_it_replaced():
    """The two regexes below are the readable definition; they are quadratic on
    unclosed input, which is the only reason the code is longer."""
    drop = re.compile(r"<(script|style)\b.*?</\1>", re.I | re.S)
    tag = re.compile(r"<[^>]+>")
    pieces = ["<", ">", "/", "</", "script", "ScRiPt", "style", "STYLE", "scripts", "<script>", "</script>",
              "<style ", "</Style>", '"', "'", "\n", " ", "a", "b", "&lt;", "&amp;"]
    rng = random.Random(7)
    for _ in range(5000):
        markup = "".join(rng.choices(pieces, k=rng.randint(0, 25)))
        expected = re.sub(r"\s+", " ", html.unescape(tag.sub(" ", drop.sub(" ", markup)))).strip()
        assert _strip_html(markup) == expected, markup


def test_unclosed_markup_is_reduced_in_linear_time():
    """Each was quadratic, and held every other tool call up while it ran."""
    start = time.perf_counter()
    for piece in ("<style ", "<", "<script", "<script></style>"):
        _strip_html(piece * 200_000)
    assert time.perf_counter() - start < 5


def test_a_non_ascii_lookalike_tag_name_is_not_fatal():
    assert _strip_html("<\u017fcript>a</script>b<\u017ftyle>c<scr\u0131pt>d").endswith("d")


def test_an_absurd_numeric_entity_does_not_raise():
    assert "hello" in _strip_html(f"<p>hello &#{'9' * 5000};</p>")
