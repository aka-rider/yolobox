"""Running and spawning processes, and small file and string helpers."""

from __future__ import annotations

import contextlib
import io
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
    """The file's text, or `missing` when there is no such file.

    Any other failure to read it is a YoError, so a file that exists but cannot
    be read is never taken for one that is absent.
    """
    try:
        with open(path, "r", errors=errors) as handle:
            return handle.read()
    except FileNotFoundError:
        return missing
    except OSError as failure:
        raise YoError("cannot read %s: %s" % (path, failure))


def atomic_write(path: str, content: str, mode: int) -> None:
    """Write `content` to `path` in one step (atomic_file)."""
    with atomic_file(path, mode) as handle:
        handle.write(content.encode("utf-8", "surrogateescape"))


@contextlib.contextmanager
def atomic_file(path: str, mode: int) -> Iterator[BinaryIO]:
    """A binary handle on a temporary file beside `path`, which becomes `path` in
    one step when the block ends: synced to disk, given `mode`, renamed over it,
    and the directory synced so the new name survives a crash. A block that
    raises leaves `path` as it was. Either way no temporary file is left, and a
    failure of these steps is a YoError naming `path`. Every file yo writes for
    another process or a later run to read is written here."""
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
        # The block's own error is the one to raise; the temporary file is
        # already gone after the rename.
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


@contextlib.contextmanager
def naming_write_failures(path: str) -> Iterator[None]:
    try:
        yield
    except OSError as failure:
        raise YoError("cannot write %s: %s" % (path, ui.os_error_reason(failure)))


def remove_file(path: str) -> None:
    """Delete the file; one already gone is the wanted end state, any other
    failure a YoError."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as failure:
        raise YoError("cannot delete %s: %s" % (path, ui.os_error_reason(failure)))


def delete_tree(path: str) -> None:
    """Delete the directory and all in it. One already gone is the wanted end
    state; any other failure is a YoError, whose text names the nested path that
    failed."""
    try:
        rmtree_naming_the_failed_path(path)
    except FileNotFoundError:
        pass
    except OSError as failure:
        # A failure inside a tree carries the nested path that failed.
        reason = ui.os_error_reason(failure)
        where = "" if failure.filename in (None, path) else " at %s" % failure.filename
        raise YoError("cannot delete %s: %s%s" % (path, reason, where))


def rmtree_naming_the_failed_path(path: str) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path)
        return

    # Python 3.9-3.11 raise from inside the tree with the bare entry name as the
    # error's filename; only onerror is told the full path, 3.12+ sets it.
    def name_the_path(
        _function: Callable[..., Any], failed_path: str, exc_info: Any
    ) -> None:
        failure = exc_info[1]
        failure.filename = failed_path
        raise failure

    shutil.rmtree(path, onerror=name_the_path)


def require_tool(name: str, hint: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise YoError("%s not found (%s)" % (name, hint))
    return path


# A captured channel of a guest session holds at most this many bytes: the
# agent owns what a session prints, and an unbounded read would let `yes` fill
# the host's memory. Past it the session is killed and named.
GUEST_CAPTURE_LIMIT = 1 << 20
# A streamed guest line is read in pieces of at most this many bytes; a longer
# line continues as the next piece, each shown behind the guest prefix.
GUEST_LINE_LIMIT = 64 * 1024


def tool_env(env: Optional[Dict[str, str]]) -> Dict[str, str]:
    """The environment of every tool yo runs and reads: `env` (else yo's own)
    in the C locale, because yo matches the words tools print and compares their
    sort order, and a translated virsh or ssh says something else."""
    return dict(os.environ if env is None else env, LC_ALL="C")


class GuestRun(subprocess.CompletedProcess):
    """A finished guest session: what it printed is the guest's, so a message
    shows it only as a quoted block (failure_detail)."""


def run(
    argv: Sequence[str],
    *,
    capture: bool = True,
    check: bool = False,
    stdin: Optional[bytes] = None,
    env: Optional[Dict[str, str]] = None,
    merge_stderr: bool = False,
    binary: bool = False,
    filtered: bool = False,
    timeout: Optional[float] = None,
    guest: Optional[str] = None,
    cwd: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """Run `argv` to completion, in the directory `cwd` (None: yo's own). `guest`
    names the account whose session on the box this is ("operator", "root", the
    agent's name); None is a host tool. A guest session's captured channels are
    capped at GUEST_CAPTURE_LIMIT bytes, and its result is a GuestRun."""
    if filtered:
        unsupported = [
            name
            for name, given in (
                ("stdin", stdin is not None),
                ("env", env is not None),
                ("timeout", timeout is not None),
                ("merge_stderr", merge_stderr),
                ("binary", binary),
            )
            if given
        ]
        if unsupported:
            # A programming error, not an operator's: run_filtered streams the
            # child's output as it comes and would drop these without a word.
            raise ValueError(
                "run(filtered=True) cannot honour %s" % ", ".join(unsupported)
            )
    try:
        if filtered:
            completed = run_filtered(argv, cwd)
        elif capture and guest is not None:
            completed = run_capped(argv, stdin, env, merge_stderr, guest, cwd, timeout)
        else:
            completed = subprocess.run(
                list(argv),
                input=stdin,
                stdout=subprocess.PIPE if capture else None,
                stderr=(subprocess.STDOUT if merge_stderr else subprocess.PIPE)
                if capture
                else None,
                env=tool_env(env),
                timeout=timeout,
                cwd=cwd,
            )
    except FileNotFoundError as missing:
        # A missing directory to run in names itself as the file that is missing.
        if cwd is not None and missing.filename == cwd:
            raise YoError(
                "cannot run %s in %s: the directory does not exist" % (argv[0], cwd)
            )
        raise YoError("%s not found on PATH" % argv[0])
    except subprocess.TimeoutExpired:
        raise RunTimeout(
            "%s did not finish within %d s" % (shlex.join(argv), timeout or 0)
        )
    if capture and not filtered:
        completed.stdout = completed.stdout or b""
        if not binary:
            completed.stdout = decoded(completed.stdout)
        if completed.stderr is not None:
            completed.stderr = decoded(completed.stderr)
    if check:
        checked(completed, shlex.join(argv))
    return completed


def run_capped(
    argv: Sequence[str],
    stdin: Optional[bytes],
    env: Optional[Dict[str, str]],
    merge_stderr: bool,
    guest: str,
    cwd: Optional[str],
    timeout: Optional[float],
) -> GuestRun:
    """subprocess.run for a guest session that reads at most GUEST_CAPTURE_LIMIT
    bytes per channel. A channel that overflows kills the session, and the
    overflow is a YoError naming the account and the channel. With `timeout`
    the session is killed after that many seconds (subprocess.TimeoutExpired),
    whoever else holds its pipes: an ssh mux client hands them to its master."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        env=tool_env(env),
        cwd=cwd,
        bufsize=0,
    ) as child:
        try:
            captured = capped_output(child, stdin or b"", guest, deadline)
            child.wait(seconds_left(deadline))
        except BaseException:
            child.kill()
            raise
    return GuestRun(
        list(argv), child.returncode, captured["stdout"], captured.get("stderr")
    )


def seconds_left(deadline: Optional[float]) -> Optional[float]:
    """The time until `deadline` (a time.monotonic() value), never below 0;
    None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def capped_output(
    child: subprocess.Popen, stdin: bytes, guest: str, deadline: Optional[float]
) -> Dict[str, bytes]:
    """What `child` printed on each channel until it closed them all, while
    `stdin` is fed to it. One select loop, no thread, so a deadline ends it
    even while another process keeps a pipe open."""
    channels = {child.stdout: "stdout"}
    if child.stderr is not None:
        channels[child.stderr] = "stderr"
    captured = {name: bytearray() for name in channels.values()}
    pending = memoryview(stdin)
    with selectors.DefaultSelector() as selector:
        for source, name in channels.items():
            selector.register(source, selectors.EVENT_READ, name)
        if child.stdin is not None:
            os.set_blocking(child.stdin.fileno(), False)
            selector.register(child.stdin, selectors.EVENT_WRITE, None)
        while selector.get_map():
            # Judged before every select, as a session that prints without a
            # pause is always ready.
            left = seconds_left(deadline)
            ready = [] if left == 0 else selector.select(left)
            if not ready:
                raise subprocess.TimeoutExpired(child.args, 0)
            for key, _ in ready:
                if key.data is None:
                    pending = fed(key.fd, pending)
                    if not pending:
                        selector.unregister(key.fileobj)
                        # A session that ended first breaks the pipe; its exit
                        # code and stderr say why.
                        with contextlib.suppress(BrokenPipeError):
                            child.stdin.close()
                    continue
                chunk = os.read(key.fd, GUEST_LINE_LIMIT)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                captured[key.data] += chunk
                if len(captured[key.data]) > GUEST_CAPTURE_LIMIT:
                    raise YoError(
                        "the %s's session printed more than %d bytes on %s, so it "
                        "was killed: %s"
                        % (guest, GUEST_CAPTURE_LIMIT, key.data, shlex.join(child.args))
                    )
    return {name: bytes(data) for name, data in captured.items()}


def fed(fd: int, pending: memoryview) -> memoryview:
    """What is left of `pending` after one write to the non-blocking `fd`;
    nothing when the reader is gone, since its exit code says why."""
    try:
        return pending[os.write(fd, pending) :]
    except BlockingIOError:
        return pending
    except BrokenPipeError:
        return pending[len(pending) :]


def checked(
    completed: subprocess.CompletedProcess, what: str, where: str = ""
) -> subprocess.CompletedProcess:
    """`completed`, or the one YoError of a command that failed: `WHAT failed[
    WHERE] (exit N)` and what it said (nothing when its output went to the
    terminal). Every caller that reads an exit code and then gives up raises
    through here."""
    if completed.returncode == 0:
        return completed
    captured = completed.stdout is not None or completed.stderr is not None
    raise YoError(
        failed_message(
            what,
            completed.returncode,
            failure_detail(completed) if captured else None,
            where,
        )
    )


def decoded(raw: bytes) -> str:
    return raw.decode("utf-8", "replace").replace("\r", "")


def failed_message(what: str, code: int, said: Optional[str], where: str = "") -> str:
    """The one spelling of a failed command: `WHAT failed[ WHERE] (exit N)`, then what
    it said (said_suffix). `said` is None when its output went to the terminal, so
    nothing follows."""
    return "%s failed%s (exit %d)%s" % (
        what,
        " " + where if where else "",
        code,
        "" if said is None else said_suffix(said),
    )


def said_suffix(said: str) -> str:
    """How a message ends in what a process said: `: SAID` on the same line, a
    quoted block (a guest session's words) on the lines after a colon, and an empty
    one said to be empty rather than ending the message on a bare colon."""
    if said.startswith(ui.GUEST_LINE_PREFIX):
        return ":\n" + said
    if said:
        return ": " + said
    return " with no output"


def what_it_said(completed: subprocess.CompletedProcess) -> str:
    """said_suffix of failure_detail: for a message that ends in what a failed
    process said."""
    return said_suffix(failure_detail(completed))


def failure_detail(completed: subprocess.CompletedProcess) -> str:
    """What a failed process said, for a message: its stderr, else its stdout (bytes
    from a binary run included). A guest session's words come back as a quoted
    block (ui.quoted_block), so they never pass for yo's own; a host tool's as
    they are, stripped."""
    stdout = completed.stdout
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    said = completed.stderr or stdout or ""
    if isinstance(completed, GuestRun):
        return ui.quoted_block(said)
    return said.strip()


def spawn(
    argv: Sequence[str], env: Optional[Dict[str, str]] = None, **popen_kwargs: Any
) -> subprocess.Popen:
    """Start a process that outlives the call, in tool_env(env); a missing
    program is a YoError."""
    try:
        return subprocess.Popen(list(argv), env=tool_env(env), **popen_kwargs)
    except FileNotFoundError:
        raise YoError("%s not found on PATH" % argv[0])


def run_filtered(
    argv: Sequence[str], cwd: Optional[str]
) -> subprocess.CompletedProcess:
    """Stream the guest session's output live, each line behind ui.GUEST_LINE_PREFIX
    through out() and err(), so a project path or a Makefile recipe it prints is
    filtered like any other guest text and can never pass for a line of yo's own.
    A line longer than GUEST_LINE_LIMIT bytes continues as the next. Nothing is
    captured: the result carries the exit code alone."""

    def pump(source: io.BufferedReader, sink: Callable[[str], None]) -> None:
        for raw in iter(lambda: source.readline(GUEST_LINE_LIMIT), b""):
            sink(ui.quoted_line(raw.decode("utf-8", "replace").rstrip("\n")))

    with subprocess.Popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=tool_env(None),
        cwd=cwd,
    ) as child:
        errors = threading.Thread(target=pump, args=(child.stderr, ui.err))
        errors.start()
        pump(child.stdout, ui.out)
        errors.join()
    return subprocess.CompletedProcess(list(argv), child.returncode, None, None)


def exec_process(argv: Sequence[str], env: Optional[Dict[str, str]] = None) -> None:
    # CPython starts with SIGPIPE ignored and exec preserves an ignored
    # disposition, so a pipeline reader that exits would leave the exec'd
    # process seeing EPIPE instead of dying, unlike bash's `exec ssh`.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        os.execvpe(argv[0], list(argv), env if env is not None else os.environ)
    except FileNotFoundError:
        raise YoError("%s not found on PATH" % argv[0])


def private_dir(path: str) -> None:
    """The directory `path`, readable by the owner alone. Its missing parents are
    made with the default mode: only `path` itself is private."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError as failure:
        raise YoError(
            "cannot make the directory %s: %s" % (path, ui.os_error_reason(failure))
        )


def is_ascii_number(text: str) -> bool:
    """Whether text is only the digits 0-9 (str.isdigit also admits "²" and "１２")."""
    return text.isascii() and text.isdigit()
