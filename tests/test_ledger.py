import json
import os
import stat

import pytest

from agent_mail.ledger import OUTCOMES, Ledger


def test_an_unknown_message_has_no_entry(tmp_path):
    assert Ledger(tmp_path / "handled.jsonl").lookup("gmail", "INBOX:1:2", "<a@b>") is None


def test_a_marked_message_is_found_by_its_id(tmp_path):
    ledger = Ledger(tmp_path / "handled.jsonl")
    ledger.mark("gmail", "INBOX:1:2", "<a@b>", "filed", where="professional/identity/history.md")
    entry = ledger.lookup("gmail", "INBOX:1:2", "")
    assert entry["outcome"] == "filed"
    assert entry["where"] == "professional/identity/history.md"
    assert entry["handled"]


def test_a_moved_message_is_still_found_by_its_message_id(tmp_path):
    """IMAP and Graph ids change when a message changes folder; Message-ID does not."""
    ledger = Ledger(tmp_path / "handled.jsonl")
    ledger.mark("gmail", "INBOX:1:2", "<a@b>", "ignored")
    assert ledger.lookup("gmail", "[Gmail]/All Mail:9:77", "<a@b>")["outcome"] == "ignored"


def test_accounts_do_not_share_entries(tmp_path):
    """The same Message-ID can sit in two mailboxes; handling one is not handling both."""
    ledger = Ledger(tmp_path / "handled.jsonl")
    ledger.mark("gmail", "INBOX:1:2", "<a@b>", "filed")
    assert ledger.lookup("ordago-gmail", "INBOX:1:2", "<a@b>") is None


def test_the_latest_entry_wins(tmp_path):
    ledger = Ledger(tmp_path / "handled.jsonl")
    ledger.mark("hotmail", "AAMk", "", "ignored")
    ledger.mark("hotmail", "AAMk", "", "acted", note="paid the recibo")
    assert ledger.lookup("hotmail", "AAMk", "")["outcome"] == "acted"
    assert len((tmp_path / "handled.jsonl").read_text().splitlines()) == 2


def test_an_outcome_outside_the_list_is_refused(tmp_path):
    with pytest.raises(ValueError, match=", ".join(OUTCOMES)):
        Ledger(tmp_path / "handled.jsonl").mark("gmail", "INBOX:1:2", "", "done")


def test_the_file_is_private(tmp_path):
    """Entries name senders' messages and where their facts went."""
    path = tmp_path / "nested" / "handled.jsonl"
    Ledger(path).mark("gmail", "INBOX:1:2", "", "filed")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_a_torn_line_is_skipped_not_fatal(tmp_path):
    path = tmp_path / "handled.jsonl"
    Ledger(path).mark("gmail", "INBOX:1:2", "", "filed")
    with open(path, "a") as handle:
        handle.write('{"account": "gm')
    assert Ledger(path).lookup("gmail", "INBOX:1:2", "")["outcome"] == "filed"


def test_entries_carry_no_message_content(tmp_path):
    path = tmp_path / "handled.jsonl"
    Ledger(path).mark("gmail", "INBOX:1:2", "<a@b>", "filed", where="x.md", note="n")
    assert set(json.loads(path.read_text())) == {
        "account", "id", "internet_id", "outcome", "where", "note", "handled"}


def test_a_note_with_a_unicode_line_separator_is_found_again(tmp_path):
    ledger = Ledger(tmp_path / "handled.jsonl")
    for n, separator in enumerate("\u2028\u2029\u0085"):
        ledger.mark("gmail", f"INBOX:1:{n}", "", "filed", note=f"one{separator}two")
        assert ledger.lookup("gmail", f"INBOX:1:{n}", "")["note"] == f"one{separator}two"


def test_a_mark_after_a_torn_line_survives_with_the_one_before(tmp_path):
    path = tmp_path / "handled.jsonl"
    ledger = Ledger(path)
    ledger.mark("gmail", "INBOX:1:1", "", "filed")
    with open(path, "ab") as handle:
        handle.write(b'{"account": "gm')
    ledger.mark("gmail", "INBOX:1:2", "", "acted")
    assert ledger.lookup("gmail", "INBOX:1:1", "")["outcome"] == "filed"
    assert ledger.lookup("gmail", "INBOX:1:2", "")["outcome"] == "acted"


def test_marks_on_a_whole_file_leave_no_blank_lines(tmp_path):
    path = tmp_path / "handled.jsonl"
    for n in range(3):
        Ledger(path).mark("gmail", f"INBOX:1:{n}", "", "filed")
    assert path.read_bytes().count(b"\n") == 3
    assert all(path.read_bytes().splitlines())


def test_a_tail_cut_inside_a_character_costs_only_itself(tmp_path):
    path = tmp_path / "handled.jsonl"
    Ledger(path).mark("gmail", "INBOX:1:1", "", "filed")
    with open(path, "ab") as handle:
        handle.write('{"note": "ñ'.encode()[:-1])
    assert Ledger(path).lookup("gmail", "INBOX:1:1", "")["outcome"] == "filed"


@pytest.mark.parametrize("line", ["3", "null", '"x"', "[1]", "{}",
                                  '{"account": "gmail", "id": ["INBOX:1:1"], "internet_id": {}}'])
def test_a_line_that_is_not_an_entry_is_skipped(tmp_path, line):
    path = tmp_path / "handled.jsonl"
    Ledger(path).mark("gmail", "INBOX:1:1", "<a@b>", "filed")
    with open(path, "a") as handle:
        handle.write(line + "\n")
    assert Ledger(path).lookup("gmail", "INBOX:1:1", "<a@b>")["outcome"] == "filed"


@pytest.mark.parametrize("first, last", [(("moved", "<a@b>"), ("INBOX:1:1", "")),
                                         (("INBOX:1:1", ""), ("moved", "<a@b>"))])
def test_the_latest_wins_whichever_key_it_matched_on(tmp_path, first, last):
    """An id and a Message-ID can lead to two different entries."""
    ledger = Ledger(tmp_path / "handled.jsonl")
    ledger.mark("gmail", *first, "ignored")
    ledger.mark("gmail", *last, "acted")
    assert ledger.lookup("gmail", "INBOX:1:1", "<a@b>")["outcome"] == "acted"


def test_an_empty_id_matches_nothing(tmp_path):
    ledger = Ledger(tmp_path / "handled.jsonl")
    ledger.mark("gmail", "", "", "filed")
    assert ledger.lookup("gmail", "", "") is None
