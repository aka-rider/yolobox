"""The AWS credential broker yo runs on the host and the files it pushes to the guest."""

from __future__ import annotations

import configparser
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import threading
from typing import ContextManager, Dict, List, NamedTuple, Optional, Sequence, Tuple

from . import common, proc, sshx, state, ui
from .common import SCRIPT_DIR
from .config import AGENT_HOME, HELPER
from .driver import Removal
from .sshx import AGENT, OPERATOR
from .ui import YoError


GUEST_AWS_CONFIG_PATH = AGENT_HOME + "/.config/yolobox/aws-config"

# The broker forks and answers on its socket within this long of its start.
BROKER_START_SECONDS = 30
# A stale broker ends at SIGTERM as soon as it has removed its socket.
STALE_BROKER_EXIT_SECONDS = 10.0


def checked_pid(value: object) -> Optional[int]:
    # JSON gives whatever its writer put there. os.kill of 0 or 1 would hit a process
    # group or init; True is an int equal to 1, so > 1 refuses it too.
    if isinstance(value, int) and value > 1:
        return value
    return None


def operator_master_pid() -> Optional[int]:
    """The operator's ssh master: the keepalive_pid of a box without a host agent."""
    return checked_pid(sshx.master_pid(OPERATOR))


AWS_REGION_RE = re.compile(r"[a-z]{2,4}(-[a-z]+)+-\d+", re.ASCII)


def aws_config_path() -> str:
    """The AWS config file the host's `aws` reads, so the one yo allow-lists from."""
    # The broker's `aws` inherits AWS_CONFIG_FILE; empty is the default, as for the CLI.
    configured = os.environ.get("AWS_CONFIG_FILE")
    if configured:
        return os.path.expanduser(configured)
    return os.path.join(state.home(), ".aws", "config")


def excluded(name: str, why: str) -> None:
    ui.err(f"yo: profile '{name}' {why} — excluded from the guest AWS config")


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
            raise YoError(f"cannot read {config_path}: {ui.os_error_reason(failure)}")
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
                excluded(name, "has a name yo will not pass to the guest")
                continue
            if name in defined_by:
                ui.err(
                    f"yo: [{defined_by[name]}] and [{section}] in {shown} both name "
                    f"the profile '{name}' — using [{section}], ignoring the earlier "
                    "one"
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
                excluded(name, f"has no region in {shown}")
            elif not AWS_REGION_RE.fullmatch(region):
                why = "has region %r in %s, which is not an AWS region name"
                excluded(name, why % (region, shown))
            else:
                allowed.append((name, region))
    except configparser.Error as failure:
        raise YoError(f"cannot parse {config_path}: {failure}")
    except UnicodeDecodeError as failure:
        raise YoError(f"cannot read {config_path}: {failure}")
    return allowed


def guest_aws_config_text(allowed: Sequence[Tuple[str, str]]) -> str:
    return "".join(
        "[profile %s]\nregion = %s\ncredential_process = %s aws-creds %s\n"
        % (name, region, HELPER, name)
        for name, region in allowed
    )


class Broker(NamedTuple):
    pid: int
    watch_pid: int
    allow: List[str]


def broker_lock_path() -> str:
    """The file a live broker holds a flock on, with a Broker written in it."""
    return os.path.join(state.in_instance(state.AWS_BROKER_DIR), "broker.lock")


def running_broker() -> Optional[Broker]:
    """The broker that holds broker.lock, or None when the lock is free."""
    # Only under yo.lock: trying the lock could make a starting broker fail.
    path = broker_lock_path()
    try:
        with open(path, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                text = lock.read()
    except FileNotFoundError:
        return None
    except OSError as failure:
        raise YoError(f"cannot read {path}: {ui.os_error_reason(failure)}")
    try:
        written = json.loads(text)
        broker = Broker(written["pid"], written["watch_pid"], written["allow"])
    except (ValueError, KeyError, TypeError):
        broker = None
    if broker is None or checked_pid(broker.pid) is None:
        raise YoError(
            f"the AWS broker of {state.box.name} is still starting; run this again"
        )
    return broker


def observed_broker() -> Optional[Broker]:
    """running_broker for a caller that does not hold yo.lock."""
    # A box that never had a broker gets no directory for the asking.
    if not os.path.exists(broker_lock_path()):
        return None
    with broker_lock():
        return running_broker()


def stop_running_broker() -> None:
    """SIGTERM the broker, if one runs, and wait until it has let go of its lock."""
    broker = running_broker()
    if broker is None:
        return
    # Its pid cannot be a stranger's while the lock it was written in is still held.
    # Gone between the read and the signal: the wait below sees the free lock.
    with contextlib.suppress(ProcessLookupError):
        try:
            os.kill(broker.pid, signal.SIGTERM)
        except PermissionError:
            raise YoError(
                f"cannot signal the stale aws-broker (pid {broker.pid}): permission "
                "denied"
            )

    # The thread owns the descriptor: macOS blocks a close() of one another thread
    # waits on, so yo would hang instead of giving up.
    def wait_for_lock() -> None:
        with open(broker_lock_path(), "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)

    freed = threading.Thread(target=wait_for_lock, daemon=True)
    freed.start()
    freed.join(STALE_BROKER_EXIT_SECONDS)
    if freed.is_alive():
        raise YoError(
            f"stale aws-broker (pid {broker.pid}) did not exit within "
            f"{STALE_BROKER_EXIT_SECONDS:g}s"
        )


def start_broker(watch_pid: int, allowed_names: Sequence[str]) -> None:
    directory = state.in_instance(state.AWS_BROKER_DIR)
    proc.private_dir(directory)
    # Emptied first, so the last broker's pid is never read as the new one's.
    with contextlib.suppress(FileNotFoundError):
        os.truncate(broker_lock_path(), 0)
    argv = [str(SCRIPT_DIR / "aws-broker"), "--dir", directory]
    argv += ["--watch-pid", str(watch_pid), "--allow", *allowed_names]
    # The broker forks: the exit code says whether it serves.
    proc.checked(proc.run(argv, timeout=BROKER_START_SECONDS), "aws-broker")


def push_config_argv(config_path: str, text: str) -> List[str]:
    """`sh -c` that installs `text` as `config_path` whole or not at all."""
    # The text is an argument, not stdin: a dropped ssh connection gives `cat` a clean
    # EOF, which installed an empty config. mktemp and mv make the write atomic for a
    # credential_process reading the file.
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
    sshx.on_box(
        AGENT,
        push_config_argv(GUEST_AWS_CONFIG_PATH, guest_aws_config_text(allowed)),
        check=True,
        mux=True,
    )
    if sshx.guest_path_exists(AGENT, AGENT_HOME + "/.aws/config", mux=True):
        ui.err(
            f"yo: {AGENT_HOME}/.aws/config exists in the VM but "
            f"AWS_CONFIG_FILE={GUEST_AWS_CONFIG_PATH} hides it"
        )


# yo's own lock, not the broker's: broker.lock is the broker's sign of life.
YO_BROKER_LOCK_NAME = "yo.lock"


def broker_lock() -> ContextManager[None]:
    """Held across all that reads or changes this box's broker or the guest config."""
    proc.private_dir(state.in_instance(state.AWS_BROKER_DIR))
    return common.held_flock(
        os.path.join(state.in_instance(state.AWS_BROKER_DIR), YO_BROKER_LOCK_NAME),
        wait=True,
    )


def disable_aws_broker() -> None:
    """No broker and no guest AWS config: idempotent. The caller holds yo.lock."""
    stop_running_broker()
    sshx.on_box(AGENT, ["rm", "-f", GUEST_AWS_CONFIG_PATH], check=True, mux=True)


def broker_removals() -> List[Removal]:
    """Stopping this box's broker, as a step of `yo destroy`; none when none runs."""
    if observed_broker() is None:
        return []

    def stop(held: state.HeldBox) -> None:
        # Asked again: a session command may have changed it since the listing.
        with broker_lock():
            stop_running_broker()

    return [Removal(f"stop the AWS broker of {state.box.name}", stop)]


def ensure_aws_broker() -> bool:
    """A broker and a guest config for today's allowlist, if any. True when so."""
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
                    f"cannot read the pid of {state.box.name}'s "
                    f"{state.driver().keepalive_name}"
                )
            )
        allowed_names = sorted(name for name, _ in allowed)
        broker = running_broker()
        wanted = (pid, allowed_names)
        if broker is None or (broker.watch_pid, broker.allow) != wanted:
            stop_running_broker()
            start_broker(pid, allowed_names)
        push_aws_guest_files(allowed)
        return True


def vm_services() -> bool:
    """The host services of a bootstrapped box past the operator's master: the
    broker, then a probe of each forward, so that a down one never keeps another
    from coming up. True when the guest has AWS."""
    has_aws = ensure_aws_broker()
    used = [sshx.op_forward(), sshx.aws_broker_forward() if has_aws else None]
    sshx.require_forwards([forward for forward in used if forward is not None])
    return has_aws
