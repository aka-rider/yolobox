"""Definitions shared with aws-broker: it imports this module without the rest of the package."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import select
from pathlib import Path
from typing import Callable, Iterator, NamedTuple, Optional

# Where yo is installed: the package directory's parent, with facts.json beside.
SCRIPT_DIR = Path(__file__).resolve().parent.parent
# Every literal spelled in more than one language, read once: flake.nix reads
# the same file, and the box renders it into /etc/yolobox/facts.sh.
FACTS = json.loads((SCRIPT_DIR / "facts.json").read_text())

# Guest-controlled text reaches yo's terminal output and aws-broker's log
# (ssh stderr, paths, helper output). A terminal acts on escape sequences and C1
# controls, so they are shown as "?". Tab and newline stay. A lone surrogate (an
# undecodable byte read with surrogateescape) is "?" too: a strict stdout cannot
# encode it, and the print would fail instead of the line showing.
CONTROL_BYTES_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")

# A valid profile name must start with an alphanumeric, so it can never read as
# an option. yo filters the guest's profiles with it and the broker refuses any
# other name.
PROFILE_NAME_PATTERN = "^%s$" % FACTS["profile_name_re"]
PROFILE_NAME_RE = re.compile(PROFILE_NAME_PATTERN)


def sanitize(text: str) -> str:
    return CONTROL_BYTES_RE.sub("?", text)


class PidExitWatch(NamedTuple):
    wait: Callable[[Optional[float]], bool]
    close: Callable[[], None]


def pid_exit_watch(pid: int) -> PidExitWatch:
    """Watch `pid` for its exit without waiting yet: a kqueue on macOS, a pidfd on
    Linux (os.pidfd_open: Python 3.9 and a 5.3 kernel).

    `wait(timeout)` blocks until the process has exited or `timeout` seconds
    passed (forever for None) and says whether it exited; `close()` releases the
    watch. Raises ProcessLookupError when the pid is not running and OSError when
    the watch cannot be set up.
    """
    if hasattr(select, "kqueue"):
        kq = select.kqueue()
        try:
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXIT,
            )
            kq.control([event], 0)
        except BaseException:
            kq.close()
            raise
        return PidExitWatch(
            lambda timeout=None: bool(kq.control(None, 1, timeout)), kq.close
        )
    if not hasattr(os, "pidfd_open"):
        raise OSError(
            f"cannot watch pid {pid}: this Python has neither select.kqueue nor "
            "os.pidfd_open (macOS, or Linux with a Python that offers pidfd_open)"
        )
    pidfd = os.pidfd_open(pid)
    return PidExitWatch(
        lambda timeout=None: bool(select.select([pidfd], [], [], timeout)[0]),
        lambda: os.close(pidfd),
    )


class LockBusy(Exception):
    """Another process holds the lock, and the caller asked not to wait."""


@contextlib.contextmanager
def held_flock(
    path: str, wait: bool, on_wait: Optional[Callable[[], None]] = None
) -> Iterator[None]:
    """Hold an exclusive flock on `path`, created private (its directory too)
    when missing. A held lock raises LockBusy with `wait` False; with `wait`
    True, `on_wait` is called before this first blocks on it, and never again.

    The holder may delete the file while it holds the lock (a box's own lock at
    its destroy). A process blocked in `flock` then wakes holding the old inode,
    and the next one would create and lock a fresh file: two holders of "the"
    lock. So every lock, once taken, checks that `path` still names the file it
    locked, and starts over on the new one when it does not.
    """
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    say_wait = on_wait
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not wait:
                    raise LockBusy()
                if say_wait is not None:
                    say_wait()
                    say_wait = None
                fcntl.flock(fd, fcntl.LOCK_EX)
            if names_file(path, fd):
                yield
                return
        finally:
            os.close(fd)  # closing the descriptor drops the lock


def names_file(path: str, fd: int) -> bool:
    """Whether `path` is the file `fd` holds open, not one deleted since."""
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path, follow_symlinks=False))
    except FileNotFoundError:
        return False
