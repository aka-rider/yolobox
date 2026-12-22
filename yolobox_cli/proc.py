"""Running and spawning processes, and small file helpers."""

from __future__ import annotations

import contextlib
import os
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable, Dict, Iterator, Optional, Sequence

from . import ui
from .ui import RunTimeout, YoError


def read_text_file(
    path: str, missing: Optional[str] = None, errors: str = "strict"
) -> Optional[str]:
    """The file's text, or `missing` when there is no such file. Any other failure
    is a YoError: a file that cannot be read is not one that is absent."""
    try:
        with open(path, "r", errors=errors) as handle:
            return handle.read()
    except FileNotFoundError:
        return missing
    except OSError as failure:
        raise YoError(f"cannot read {path}: {failure}")


def atomic_write(path: str, content: str, mode: int) -> None:
    with atomic_file(path, mode) as handle:
        handle.write(content.encode("utf-8", "surrogateescape"))


@contextlib.contextmanager
def atomic_file(path: str, mode: int) -> Iterator[BinaryIO]:
    """A binary handle on a temporary file beside `path`, which becomes `path` in
    one step when the block ends: synced, given `mode`, renamed over it and the
    directory synced. A block that raises leaves `path` as it was. No temporary
    file is left either way, and a failure of these steps is a YoError. Every file
    another process or a later run reads is written here."""
    directory = os.path.dirname(path) or "."
    with naming_write_failures(path):
        fd, tmp_path = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            yield handle
            with naming_write_failures(path):
                handle.flush()
                os.fsync(handle.fileno())
        with naming_write_failures(path):
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, path)
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        # The block's own error is the one to raise; after the rename nothing is left.
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


@contextlib.contextmanager
def naming_write_failures(path: str) -> Iterator[None]:
    try:
        yield
    except OSError as failure:
        raise YoError(f"cannot write {path}: {ui.os_error_reason(failure)}")


def remove_file(path: str) -> None:
    delete_with(os.unlink, path)


def delete_tree(path: str) -> None:
    delete_with(rmtree_naming_the_failed_path, path)


def delete_with(remove: Callable[[str], None], path: str) -> None:
    """`remove(path)`. One already gone is the wanted end state; any other failure
    is a YoError, whose text names the nested path that failed."""
    try:
        remove(path)
    except FileNotFoundError:
        pass
    except OSError as failure:
        reason = ui.os_error_reason(failure)
        where = "" if failure.filename in (None, path) else f" at {failure.filename}"
        raise YoError(f"cannot delete {path}: {reason}{where}")


def rmtree_naming_the_failed_path(path: str) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path)
        return

    # Before 3.12 the error's filename is the bare entry name; onerror is told more.
    def name_the_path(_function: Any, failed_path: str, exc_info: Any) -> None:
        failure = exc_info[1]
        failure.filename = failed_path
        raise failure

    shutil.rmtree(path, onerror=name_the_path)


def require_tool(name: str, hint: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise YoError(f"{name} not found ({hint})")
    return path


# A captured channel holds at most this many bytes: the agent owns what a guest
# session prints, and an unbounded read would let `yes` fill the host's memory.
CAPTURE_LIMIT = 1 << 20
# A longer streamed guest line continues as the next, behind the guest prefix.
LINE_LIMIT = 64 * 1024


class GuestRun(subprocess.CompletedProcess):
    """A finished guest session: a message shows what it printed only as a quoted
    block (failure_detail)."""


def tool_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """`env` (else yo's own) in the C locale: yo matches the words tools print and
    compares their sort order."""
    return dict(os.environ if env is None else env, LC_ALL="C")


@contextlib.contextmanager
def naming_failures(
    argv: Sequence[str], cwd: Optional[str] = None, timeout: Optional[float] = None
) -> Iterator[None]:
    """A missing program or directory, and a tool too slow, as yo's errors."""
    try:
        yield
    except FileNotFoundError as missing:
        # A missing directory to run in names itself as the file that is missing.
        if cwd is not None and missing.filename == cwd:
            raise YoError(
                f"cannot run {argv[0]} in {cwd}: the directory does not exist"
            )
        raise YoError(f"{argv[0]} not found on PATH")
    except subprocess.TimeoutExpired:
        raise RunTimeout(
            "%s did not finish within %d s" % (shlex.join(argv), timeout or 0)
        )


def run(
    argv: Sequence[str],
    *,
    stdin: Optional[bytes] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
    guest: Optional[str] = None,
    binary: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """Run `argv` to completion and capture it, at most CAPTURE_LIMIT bytes per
    channel; past that, or after `timeout` seconds, it is killed. `guest` names
    the account whose session on the box this is (None: a host tool, which alone
    reads yo's stdin when given none); such a result is a GuestRun."""
    deadline = None if timeout is None else time.monotonic() + timeout
    no_input = subprocess.DEVNULL if guest else None
    with naming_failures(argv, timeout=timeout):
        with spawn(
            argv,
            env,
            stdin=no_input if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        ) as child:
            try:
                who = f"the {guest}'s session" if guest else argv[0]
                captured = capped_output(child, stdin or b"", who, deadline)
                child.wait(seconds_left(deadline))
            except BaseException:
                child.kill()
                raise
    out, err = captured["stdout"], decoded(captured["stderr"])
    result = GuestRun if guest else subprocess.CompletedProcess
    completed = result(
        list(argv), child.returncode, out if binary else decoded(out), err
    )
    if check:
        checked(completed, shlex.join(argv))
    return completed


def decoded(raw: bytes) -> str:
    return raw.decode("utf-8", "replace").replace("\r", "")


def seconds_left(deadline: Optional[float]) -> Optional[float]:
    """The time until `deadline` (of time.monotonic()), never below 0; None for none."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def capped_output(
    child: subprocess.Popen, stdin: bytes, who: str, deadline: Optional[float]
) -> Dict[str, bytes]:
    """What `child` printed on each channel until it closed them all, while `stdin`
    is fed to it. One select loop, no thread, so a deadline ends it even while
    another process (an ssh mux master) keeps a pipe open."""
    captured = {"stdout": bytearray(), "stderr": bytearray()}
    pending = memoryview(stdin)
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ, "stdout")
        selector.register(child.stderr, selectors.EVENT_READ, "stderr")
        if child.stdin is not None:
            os.set_blocking(child.stdin.fileno(), False)
            selector.register(child.stdin, selectors.EVENT_WRITE, None)
        while selector.get_map():
            # Judged before every select, as a tool that prints without a pause
            # is always ready.
            left = seconds_left(deadline)
            ready = [] if left == 0 else selector.select(left)
            if not ready:
                raise subprocess.TimeoutExpired(child.args, 0)
            for key, _ in ready:
                if key.data is None:
                    try:
                        pending = pending[os.write(key.fd, pending) :]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pending = pending[:0]  # its exit code and stderr say why
                    if not pending:
                        selector.unregister(key.fileobj)
                        with contextlib.suppress(BrokenPipeError):
                            child.stdin.close()
                    continue
                chunk = os.read(key.fd, LINE_LIMIT)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                captured[key.data] += chunk
                if len(captured[key.data]) > CAPTURE_LIMIT:
                    raise YoError(
                        f"{who} printed more than {CAPTURE_LIMIT} bytes on "
                        f"{key.data}, so it was killed: {shlex.join(child.args)}"
                    )
    return {name: bytes(data) for name, data in captured.items()}


def show(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    check: bool = False,
) -> int:
    """Run a tool whose output goes straight to the terminal; its exit code."""
    with naming_failures(argv, cwd, timeout):
        code = subprocess.run(
            list(argv), env=tool_env(), cwd=cwd, timeout=timeout
        ).returncode
    if check and code != 0:
        raise YoError(failed_message(shlex.join(argv), code, None))
    return code


def stream_guest(
    argv: Sequence[str],
    out: Callable[[str], None],
    err: Callable[[str], None],
    stdin: Optional[bytes] = None,
) -> subprocess.CompletedProcess:
    """Hand each line a guest session prints to `out` or `err` as it comes. Nothing
    is captured: the result carries the exit code alone."""

    def pump(source: BinaryIO, sink: Callable[[str], None]) -> None:
        for raw in iter(lambda: source.readline(LINE_LIMIT), b""):
            sink(raw.decode("utf-8", "replace").rstrip("\n"))

    feed = None if stdin is None else subprocess.PIPE
    pipe = subprocess.PIPE
    with spawn(argv, stdin=feed, stdout=pipe, stderr=pipe) as child:
        errors = threading.Thread(target=pump, args=(child.stderr, err))
        errors.start()
        if stdin is not None:
            # A session that ended already says why with its exit code and stderr.
            with contextlib.suppress(BrokenPipeError):
                child.stdin.write(stdin)
                child.stdin.close()
        pump(child.stdout, out)
        errors.join()
    return subprocess.CompletedProcess(list(argv), child.returncode, None, None)


def spawn(
    argv: Sequence[str], env: Optional[Dict[str, str]] = None, **popen_kwargs: Any
) -> subprocess.Popen:
    """Start a process in tool_env(env); a missing program is a YoError."""
    with naming_failures(argv):
        return subprocess.Popen(list(argv), env=tool_env(env), **popen_kwargs)


def exec_process(argv: Sequence[str]) -> None:
    # CPython ignores SIGPIPE and exec keeps that, so the exec'd process would see
    # EPIPE from a reader that exited instead of dying.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    with naming_failures(argv):
        os.execvpe(argv[0], list(argv), os.environ)


def checked(
    completed: subprocess.CompletedProcess, what: str, where: str = ""
) -> subprocess.CompletedProcess:
    """`completed`, or the one YoError of a command that failed."""
    if completed.returncode == 0:
        return completed
    captured = completed.stdout is not None or completed.stderr is not None
    said = failure_detail(completed) if captured else None
    raise YoError(failed_message(what, completed.returncode, said, where))


def failed_message(what: str, code: int, said: Optional[str], where: str = "") -> str:
    """`WHAT failed[ WHERE] (exit N)`, then what it said. `said` is None when its
    output went to the terminal, so nothing follows."""
    where = " " + where if where else ""
    ending = "" if said is None else said_suffix(said)
    return f"{what} failed{where} (exit {code}){ending}"


def said_suffix(said: str) -> str:
    """How a message ends in what a process said: a quoted block (a guest's words)
    on its own lines, and an empty one said to be empty."""
    if said.startswith(ui.GUEST_LINE_PREFIX):
        return ":\n" + said
    return ": " + said if said else " with no output"


def what_it_said(completed: subprocess.CompletedProcess) -> str:
    return said_suffix(failure_detail(completed))


def failure_detail(completed: subprocess.CompletedProcess) -> str:
    """What a failed process said: its stderr, else its stdout. A guest session's
    words come back as a quoted block, so they never pass for yo's own."""
    stdout = completed.stdout
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    said = completed.stderr or stdout or ""
    if isinstance(completed, GuestRun):
        return ui.quoted_block(said)
    return said.strip()


def private_dir(path: str) -> None:
    """The directory `path`, readable by the owner alone. Its missing parents are
    made with the default mode."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError as failure:
        raise YoError(
            f"cannot make the directory {path}: {ui.os_error_reason(failure)}"
        )


def is_ascii_number(text: str) -> bool:
    """Whether text is only the digits 0-9 (str.isdigit also admits "²")."""
    return text.isascii() and text.isdigit()
