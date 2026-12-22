"""What yo says: errors and the terminal-safe output functions."""

from __future__ import annotations

import sys
from typing import Optional

from . import common


class YoError(Exception):
    def __init__(self, message: Optional[str] = None, code: int = 1):
        super().__init__(message or "")
        self.message = message
        self.code = code


class RunTimeout(YoError):
    """A command `run()` gave up on after its timeout."""


def out(line: str = "") -> None:
    print(common.sanitize(line), flush=True)


def err(line: str = "") -> None:
    print(common.sanitize(line), file=sys.stderr, flush=True)


SHOWN_MAX_CHARS = 500


def shown(text: str) -> str:
    """`text`, a value from the guest, as one printable line inside a message. A
    control character, newline, bidi override or undecodable byte makes it
    python's escapes, so no message line can be forged. Past SHOWN_MAX_CHARS it
    is cut, with a marker that says how long it was."""
    cut = text[:SHOWN_MAX_CHARS]
    display = cut if cut.isprintable() else repr(cut)[1:-1]
    if len(text) > SHOWN_MAX_CHARS:
        display += f"[cut: {len(text)} characters in all]"
    return display


# No guest line can start a `yo:` or `FAIL:` line behind this.
GUEST_LINE_PREFIX = "  | "
QUOTED_BLOCK_MAX_LINES = 40
QUOTED_BLOCK_MAX_CHARS = 4096


def quoted_line(line: str) -> str:
    """One line a guest printed, with no newline in it."""
    return GUEST_LINE_PREFIX + common.sanitize(line)


def guest_out(line: str) -> None:
    out(quoted_line(line))


def guest_err(line: str) -> None:
    err(quoted_line(line))


def last_line(text: str) -> str:
    """The last non-blank line of `text` as one shown line, or "": ssh's changed-key
    banner ends with the line that names the verdict."""
    lines = [line.strip() for line in common.sanitize(text).splitlines()]
    return shown(next((line for line in reversed(lines) if line), ""))


def quoted_block(text: str) -> str:
    """What a guest printed, as lines a message can carry: prefixed, control bytes
    replaced, and cut at the QUOTED_BLOCK limits with a line that says what the
    whole held. Blank text is an empty block."""
    clean = common.sanitize(text).strip()
    lines = clean.splitlines()
    block = "\n".join(lines[:QUOTED_BLOCK_MAX_LINES])[:QUOTED_BLOCK_MAX_CHARS]
    if len(block) < len(clean):
        block += f"\n[cut: {len(lines)} lines, {len(clean)} characters in all]"
    return "\n".join(quoted_line(line) for line in block.splitlines())


def os_error_reason(failure: OSError) -> str:
    """Why the OS call failed. `strerror` is None for an OSError raised without an
    errno (shutil.rmtree's symlink refusal)."""
    return failure.strerror or " ".join(str(arg) for arg in failure.args)
