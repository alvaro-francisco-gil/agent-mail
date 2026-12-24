"""Which messages have been dealt with, kept on this machine.

The mailboxes cannot carry this, by design: reading never sets \\Seen and the
hotmail token cannot write. So every session used to start blank and go over
mail an earlier session had already filed. This is that memory, and nothing
else: one JSONL line per decision, appended, the latest line for a message
winning.

It lives beside the tokens in the cache directory, not in the repo. The repo is
public, and an entry says which message was handled and where its fact went.
No subject, sender or body is ever written here.

A message is matched on its provider id or its Message-ID header, within one
account. Provider ids change when a message moves folder; Message-ID does not,
but the same one can sit in two mailboxes, which is why the account is part of
the key.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

OUTCOMES = ("filed", "ignored", "acted")


class Snapshot:
    """The latest entry for each message, indexed by both of its ids."""

    def __init__(self, entries: Iterable[dict]) -> None:
        # (key, account, id) -> (position in the file, entry)
        self._latest: dict[tuple[str, str, str], tuple[int, dict]] = {}
        for position, entry in enumerate(entries):
            account = entry.get("account")
            for key in ("id", "internet_id"):
                value = entry.get(key)
                if value and isinstance(value, str) and isinstance(account, str):
                    self._latest[key, account, value] = (position, entry)

    def lookup(self, account: str, message_id: str, internet_id: str) -> dict | None:
        found = [match for match in (self._latest.get(("id", account, message_id)),
                                     self._latest.get(("internet_id", account, internet_id))) if match]
        # The two ids can lead to different entries; the later line wins.
        return max(found, key=lambda match: match[0])[1] if found else None


class Ledger:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def mark(self, account: str, message_id: str, internet_id: str, outcome: str,
             *, where: str = "", note: str = "") -> dict:
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of: {', '.join(OUTCOMES)}")
        entry = {
            "account": account,
            "id": message_id,
            "internet_id": internet_id,
            "outcome": outcome,
            "where": where,
            "note": note,
            "handled": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        line = json.dumps(entry, ensure_ascii=False).encode("utf-8") + b"\n"
        # Created 0600 in one step, as the token cache is. Readable too, to see how
        # the last line ended.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as handle:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                # A write cut short: start a new line, or this entry is lost with it.
                line = b"\n" + line
            handle.write(line)
        return entry

    def lookup(self, account: str, message_id: str, internet_id: str) -> dict | None:
        return self.snapshot().lookup(account, message_id, internet_id)

    def snapshot(self) -> Snapshot:
        """The ledger as it is now, read once. For one tool call and no longer: other
        sessions append to the same file."""
        return Snapshot(self._entries())

    def _entries(self):
        try:
            # Split on the newline alone: str.splitlines would also cut a note at
            # U+2028 and its like. Bytes, so one bad character costs one line.
            lines = self.path.read_bytes().split(b"\n")
        except OSError:
            return
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                # A write cut short by a crash leaves half a line. Losing that one
                # entry is better than losing the ledger.
                continue
            if isinstance(entry, dict):
                yield entry
