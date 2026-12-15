"""The AWS credential broker yo runs on the host and the files it pushes to the guest."""

from __future__ import annotations

import configparser
import http.client
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import time
from typing import (
    Any,
    ContextManager,
    Dict,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from . import common, proc, sshx, state, ui
from .config import AGENT_HOME, FILE_MODE_PRIVATE, HELPER, SCRIPT_DIR
from .driver import Removal
from .sshx import AGENT, OPERATOR
from .ui import YoError


GUEST_AWS_CONFIG_PATH = AGENT_HOME + "/.config/yolobox/aws-config"

# The broker's READY line, or its ERROR=..., arrives within this long of its start.
BROKER_HANDSHAKE_SECONDS = 30
# One read of the handshake pipe: far more than the one short line it carries.
HANDSHAKE_READ_BYTES = 4096
# A stale broker exits at SIGTERM as soon as it has closed its socket.
STALE_BROKER_EXIT_SECONDS = 10.0
# A /health round trip over a unix socket; a broker that needs longer is not healthy.
HEALTH_TIMEOUT_SECONDS = 2.0


class Handshake(NamedTuple):
    lines: List[str]
    closed: bool  # the broker closed its stdout: it has exited, or is about to


def read_handshake(child: subprocess.Popen, deadline: float) -> Handshake:
    fd = child.stdout.fileno()
    buffer = b""
    closed = False
    while b"\n" not in buffer:
        remaining = deadline - time.monotonic()
        # Past the deadline, one last poll: what the broker already wrote, or its
        # closed stdout, is read whatever the clock says, but nothing is waited for.
        ready, _, _ = select.select([fd], [], [], max(0.0, remaining))
        if not ready:
            break
        chunk = os.read(fd, HANDSHAKE_READ_BYTES)
        if not chunk:
            closed = True
            break
        buffer += chunk
        if remaining <= 0:
            break
    return Handshake(buffer.decode("utf-8", "replace").splitlines(), closed)


def checked_pid(value: object) -> Optional[int]:
    # JSON gives us whatever the other side wrote. pid 0 or 1 would make os.kill
    # act on a process group or on init; True is an int equal to 1, so > 1 also
    # refuses it.
    if isinstance(value, int) and value > 1:
        return value
    return None


def operator_master_pid() -> Optional[int]:
    """The pid of the operator's ssh master, which the broker of a box without a
    host agent lives with (a driver's keepalive_pid); None when none answers."""
    return checked_pid(sshx.master_pid(OPERATOR))


AWS_REGION_RE = re.compile(r"[a-z]{2,4}(-[a-z]+)+-\d+", re.ASCII)


def aws_config_path() -> str:
    """The AWS config file the host's `aws` reads, so the one yo allow-lists from.

    The broker inherits yo's environment, so its `aws configure
    export-credentials` honours AWS_CONFIG_FILE; the allowlist must come from
    the same file or the two disagree on which profiles exist. An empty
    variable is the default, as the CLI treats it.
    """
    configured = os.environ.get("AWS_CONFIG_FILE")
    if configured:
        return os.path.expanduser(configured)
    return os.path.join(state.home(), ".aws", "config")


def aws_allowlist() -> List[Tuple[str, str]]:
    config_path = aws_config_path()
    shown = state.tilde(config_path)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        # parser.read() skips a file it cannot open, which would read an
        # unreadable config as "no SSO profiles" and tear the broker down.
        try:
            with open(config_path) as handle:
                parser.read_file(handle)
        except FileNotFoundError:
            return []
        except OSError as failure:
            raise YoError(
                "cannot read %s: %s" % (config_path, ui.os_error_reason(failure))
            )
        # profile name -> its section. [default] and [profile default] both name
        # "default"; botocore's build_profile_map lets the later section win,
        # and the broker's `aws configure export-credentials` follows botocore.
        defined_by: Dict[str, str] = {}
        for section in parser.sections():
            if section == "default":
                name = "default"
            elif section.startswith("profile "):
                name = section[len("profile ") :]
            else:
                continue
            if not common.PROFILE_NAME_RE.fullmatch(name):
                ui.err(
                    "yo: profile '%s' has a name yo will not pass to the guest — excluded from the guest AWS config"
                    % name
                )
                continue
            if name in defined_by:
                ui.err(
                    "yo: [%s] and [%s] in %s both name the profile '%s' — "
                    "using [%s], ignoring the earlier one"
                    % (defined_by[name], section, shown, name, section)
                )
            defined_by[name] = section
        allowed: List[Tuple[str, str]] = []
        for name, section in defined_by.items():
            if not (
                parser.has_option(section, "sso_session")
                or parser.has_option(section, "sso_start_url")
            ):
                continue
            region = parser.get(section, "region", fallback="")
            if not region:
                ui.err(
                    "yo: profile '%s' has no region in %s — excluded from the guest AWS config"
                    % (name, shown)
                )
                continue
            if not AWS_REGION_RE.fullmatch(region):
                ui.err(
                    "yo: profile '%s' has region %r in %s, which is not an AWS region name — excluded from the guest AWS config"
                    % (name, region, shown)
                )
                continue
            allowed.append((name, region))
    except configparser.Error as failure:
        raise YoError("cannot parse %s: %s" % (config_path, failure))
    except UnicodeDecodeError as failure:
        raise YoError("cannot read %s: %s" % (config_path, failure))
    return allowed


def guest_aws_config_text(allowed: Sequence[Tuple[str, str]]) -> str:
    return "".join(
        "[profile %s]\nregion = %s\ncredential_process = %s aws-creds %s\n"
        % (name, region, HELPER, name)
        for name, region in allowed
    )


class UnixSocketHTTPConnection(http.client.HTTPConnection):
    # http.client has no unix-socket transport of its own; overriding connect()
    # to dial an AF_UNIX socket instead of AF_INET is the documented way to add one.
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.unix_path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


HTTP_OK = 200


def health_on(sock_path: str, timeout: float) -> Optional[Dict[str, Any]]:
    """The /health JSON object a broker answers on `sock_path`; None when no
    broker listens there (no socket, or one nothing accepts on). Any other
    answer, or any other failure, is a YoError that shows it: a broker that
    answers wrong is still running and holds the socket."""
    conn = UnixSocketHTTPConnection(sock_path, timeout)
    try:
        try:
            conn.connect()
        except (FileNotFoundError, ConnectionRefusedError):
            return None
        conn.request("GET", "/health")
        response = conn.getresponse()
        data = response.read()
    except (OSError, http.client.HTTPException) as failure:
        raise YoError(
            "cannot ask the aws-broker on %s for /health: %s" % (sock_path, failure)
        )
    finally:
        conn.close()
    try:
        info = json.loads(data.decode())
    except ValueError:
        info = None
    if response.status != HTTP_OK or not isinstance(info, dict):
        raise YoError(
            "the aws-broker on %s answered /health with HTTP %d and %s, not its "
            "JSON; stop it by hand"
            % (sock_path, response.status, ui.shown(repr(data[:200])))
        )
    return info


def aws_broker_health(
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """The broker's /health JSON, asked on its control socket, which the guest
    cannot crowd out; None when no broker listens (health_on)."""
    return health_on(state.aws_broker_ctl_sock(), timeout)


def stop_broker(pid: int) -> None:
    """SIGTERM the broker at `pid` and wait for its exit; one that is gone
    already is stopped."""
    try:
        watch = common.pid_exit_watch(pid)
    except ProcessLookupError:
        return
    except OSError as failure:
        raise YoError("cannot watch pid %d for its exit: %s" % (pid, failure))
    try:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            raise YoError(
                "cannot signal the stale aws-broker (pid %d): permission denied" % pid
            )
        if not watch.wait(STALE_BROKER_EXIT_SECONDS):
            raise YoError(
                "stale aws-broker (pid %d) did not exit within %gs"
                % (pid, STALE_BROKER_EXIT_SECONDS)
            )
    finally:
        watch.close()


def start_aws_broker(watch_pid: int, allowed_names: Sequence[str]) -> None:
    proc.private_dir(state.aws_broker_dir())
    log_path = os.path.join(state.aws_broker_dir(), "broker.log")
    # The previous broker's log is kept one generation: it holds why that
    # broker was replaced, and a fresh start must not erase that evidence.
    try:
        os.replace(log_path, log_path + ".1")
    except FileNotFoundError:
        pass
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE_PRIVATE)
    with os.fdopen(log_fd, "wb") as log:
        child = proc.spawn(
            [
                str(SCRIPT_DIR / "aws-broker"),
                "--socket",
                state.aws_broker_sock(),
                "--control-socket",
                state.aws_broker_ctl_sock(),
                "--watch-pid",
                str(watch_pid),
                "--allow",
                *allowed_names,
                "--log",
                log_path,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=log,
            start_new_session=True,
            bufsize=0,
        )

    deadline = time.monotonic() + BROKER_HANDSHAKE_SECONDS
    handshake = read_handshake(child, deadline)
    child.stdout.close()
    line = handshake.lines[0] if handshake.lines else ""
    if line.startswith("ERROR="):
        child.wait()
        raise YoError("aws-broker failed: %s" % line.removeprefix("ERROR="))
    if line == "READY":
        return
    closed_silently = handshake.closed and not line
    if closed_silently:
        # EOF means every writer closed the pipe, not that the broker exited:
        # wait only as long as the handshake has left.
        try:
            code = child.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        else:
            raise YoError(
                "aws-broker %s before its handshake — see %s"
                % (describe_exit(code), log_path)
            )
    child.terminate()
    child.wait()
    if closed_silently:
        raise YoError(
            "aws-broker closed its output without exiting, so it sent no handshake "
            "— see %s" % log_path
        )
    if not line:
        raise YoError(
            "aws-broker produced no handshake within %ds — see %s"
            % (BROKER_HANDSHAKE_SECONDS, log_path)
        )
    raise YoError(
        "aws-broker produced an unexpected handshake %r — see %s" % (line, log_path)
    )


def describe_exit(code: int) -> str:
    """How a Popen return code reads in a message: negative is a signal's number."""
    if code >= 0:
        return "exited with code %d" % code
    try:
        return "was killed by %s" % signal.Signals(-code).name
    except ValueError:
        return "was killed by signal %d" % -code


def push_config_argv(config_path: str, text: str) -> List[str]:
    """`sh -c` that installs `text` as `config_path` whole or not at all.

    The text travels as an argument, not on stdin: a dropped ssh connection
    gives `cat` a clean EOF, which installed an empty config, or a failure,
    which left the temp file. An argument arrives whole or the command does
    not run. mktemp and mv make the write atomic for a credential_process
    reading the file, and the trap removes the temp file if printf or mv fail.
    """
    config_dir = os.path.dirname(config_path)
    script = (
        'mkdir -p "$1" && tmp=$(mktemp "$1/.aws-config.XXXXXX") && '
        "trap 'rm -f \"$tmp\"' EXIT && "
        'printf "%s" "$3" >"$tmp" && mv "$tmp" "$2"'
    )
    return ["sh", "-c", script, "sh", config_dir, config_path, text]


def push_aws_guest_files(allowed: Sequence[Tuple[str, str]]) -> None:
    # Over the agent's own master, which these pushes open or ride: every
    # session command declares the services, and a login each time would be a
    # handshake each time (a 1Password signature on Linux).
    sshx.ssh_run(
        AGENT,
        push_config_argv(GUEST_AWS_CONFIG_PATH, guest_aws_config_text(allowed)),
        check=True,
        mux=True,
    )
    if sshx.guest_path_exists(AGENT, AGENT_HOME + "/.aws/config", mux=True):
        ui.err(
            "yo: %s/.aws/config exists in the VM but AWS_CONFIG_FILE=%s hides it"
            % (AGENT_HOME, GUEST_AWS_CONFIG_PATH)
        )


def kill_broker_in(health: Optional[Dict[str, Any]]) -> None:
    if health is None:
        return
    stale_pid = checked_pid(health.get("pid"))
    if stale_pid is None:
        raise YoError(
            "the aws-broker on %s answered /health without a usable pid (%r), so yo "
            "cannot stop it — kill it by hand"
            % (state.aws_broker_ctl_sock(), health.get("pid"))
        )
    stop_broker(stale_pid)


# yo's own lock, not the broker's: the broker flocks <socket>.lock while it
# starts, and a yo holding that one would make every broker it starts fail.
YO_BROKER_LOCK_NAME = "yo.lock"


def broker_lock() -> ContextManager[None]:
    """Held across everything that reads or changes this box's broker and the
    guest's AWS config. Two yos racing through read-allowlist, health, kill,
    start and push would each see no broker and the second start would fail
    on the first's, or push a config naming other profiles than the broker
    serves."""
    proc.private_dir(state.aws_broker_dir())
    return common.held_flock(
        os.path.join(state.aws_broker_dir(), YO_BROKER_LOCK_NAME), wait=True
    )


def disable_aws_broker() -> None:
    """No broker running and no guest AWS config: idempotent. The caller holds
    the broker lock, so the removal cannot land between another yo's start and
    its push and leave a broker running with no guest config."""
    kill_broker_in(aws_broker_health())
    sshx.ssh_run(AGENT, ["rm", "-f", GUEST_AWS_CONFIG_PATH], check=True, mux=True)


def broker_removals() -> List[Removal]:
    """Stopping this box's broker, as a step of `yo destroy`; none when no
    broker answers. The step asks again under the broker lock, since a
    session command may have started or stopped one since the listing."""
    if aws_broker_health() is None:
        return []

    def stop(held: state.HeldBox) -> None:
        with broker_lock():
            kill_broker_in(aws_broker_health())

    return [Removal("stop the AWS broker of %s" % state.box.name, stop)]


def broker_needs_restart(
    health: Optional[Dict[str, Any]], watch_pid: int, allowed_names: Sequence[str]
) -> bool:
    if health is None:
        return True
    if checked_pid(health.get("watch_pid")) != watch_pid:
        return True
    if health.get("allow") != list(allowed_names):
        return True
    return False


def ensure_aws_broker() -> bool:
    """A broker serving today's allowlist and a guest config naming it, or
    neither when there is nothing to allow-list. True when the guest has AWS."""
    with broker_lock():
        # AWS is optional: a host without it gets no broker, silently here;
        # `yo status` says it is disabled and why.
        allowed: List[Tuple[str, str]] = (
            [] if shutil.which("aws") is None else aws_allowlist()
        )
        if not allowed:
            disable_aws_broker()
            return False
        pid = state.driver().keepalive_pid()
        if pid is None:
            raise YoError(
                state.not_up_hint(
                    "cannot read the pid of %s's %s"
                    % (state.box.name, state.driver().hints.keepalive_name)
                )
            )
        allowed_names = sorted(name for name, _ in allowed)
        health = aws_broker_health()
        if broker_needs_restart(health, pid, allowed_names):
            kill_broker_in(health)
            start_aws_broker(pid, allowed_names)
        push_aws_guest_files(allowed)
        return True
