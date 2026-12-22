"""Shared with aws-broker, which imports this module without the rest of the package."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
from pathlib import Path
from typing import Callable, Iterator, Optional

# Where yo is installed, with facts.json: every literal spelled in more than one
# language.
SCRIPT_DIR = Path(__file__).resolve().parent.parent
FACTS = json.loads((SCRIPT_DIR / "facts.json").read_text())

# A terminal acts on escape sequences, C1 controls and bidi overrides, and a
# strict stdout cannot encode a lone surrogate. Tab and newline stay.
CONTROL_BYTES_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
    r"\ud800-\udfff]"
)
# Starts alphanumeric, so a profile name never reads as an option.
PROFILE_NAME_PATTERN = f"^{FACTS['profile_name_re']}$"
PROFILE_NAME_RE = re.compile(PROFILE_NAME_PATTERN)


def sanitize(text: str) -> str:
    return CONTROL_BYTES_RE.sub("?", text)


class LockBusy(Exception):
    """Another process holds the lock, and the caller asked not to wait."""


@contextlib.contextmanager
def held_flock(
    path: str, wait: bool, on_wait: Optional[Callable[[], None]] = None
) -> Iterator[None]:
    """Hold an exclusive flock on `path`, created private when missing. A held lock
    raises LockBusy unless `wait`; `on_wait` is called once, before the first
    block. The holder may delete the file (a box's lock at its destroy), so a
    lock taken on a file `path` no longer names is taken again on the new one."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not wait:
                    raise LockBusy()
                if on_wait is not None:
                    on_wait()
                    on_wait = None
                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                named = os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if os.path.samestat(os.fstat(fd), named):
                yield
                return
        finally:
            os.close(fd)  # closing the descriptor drops the lock
