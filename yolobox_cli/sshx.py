"""Everything yo runs on the box over ssh: the two roles, the operator's master
and the reverse forwards it carries, their probes and the agent's login."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from . import proc, sshconfig, state, ui
from .common import FACTS
from .config import AGENT_USER, NO_KEY_NOTICE, SSH_UNREACHABLE, YO_SSH_CONFIG
from .driver import Removal
from .ui import YoError

# What the box's build stamps; a box without it is not bootstrapped yet.
VERSION_STAMP = FACTS["version_stamp"]
OP_GUEST_SOCK = FACTS["op_guest_sock"]
AWS_BROKER_GUEST_SOCK = FACTS["aws_broker_guest_sock"]
AGENT_AWS_BROKER_SOCK = FACTS["agent_aws_broker_sock"]


@dataclass(frozen=True)
class Role:
    name: str  # "operator" or the agent's account, for messages
    user: Optional[str]  # None: the user the ssh config names
    socket: str  # its master's, in the instance directory

    @property
    def control_path(self) -> str:
        return state.in_instance(self.socket)


OPERATOR = Role("operator", None, state.OPERATOR_CONTROL_SOCK)
AGENT = Role(AGENT_USER, AGENT_USER, state.AGENT_CONTROL_SOCK)


def ssh_options(role: Role, mux: bool = False) -> List[str]:
    """The options of every ssh and scp that yo spawns for the box."""
    control = role.control_path if mux else "none"
    user = [] if role.user is None else sshconfig.ssh_opt("User", role.user)
    return [
        "-F",
        state.in_instance(YO_SSH_CONFIG),
        *user,
        *sshconfig.ssh_opt("ControlPath", control),
    ]


def ssh_argv(
    role: Role, options: Sequence[str], remote: Sequence[str], mux: bool = False
) -> List[str]:
    """The one place that builds an ssh command line for the box."""
    return ["ssh", *ssh_options(role, mux), *options, state.box.vm_host, *remote]


def c_command(argv: Sequence[str]) -> str:
    """`argv` as the box's shell takes it, under the C locale: yo reads the words
    and the order of what it prints, which the guest's locale would change."""
    return shlex.join(["env", "LC_ALL=C", *argv])


class Unreachable(YoError):
    """ssh could not reach the box (exit 255). `said` is what ssh printed."""

    def __init__(self, role: Role, said: str) -> None:
        # The role and the code, since a command on the box can exit 255 too.
        message = (
            f"cannot reach {state.box.name} as {role.name} (the {role.name}'s ssh "
            f"session exited {SSH_UNREACHABLE}, ssh's own code for no connection)"
        )
        pinned = os.path.exists(state.in_instance(state.KNOWN_HOSTS))
        if "Host key verification failed" in said and not pinned:
            message += f" — its host key is not pinned yet: run {state.yo_cmd('up')}"
        else:
            message = state.not_up_hint(message)
        block = ui.quoted_block(said)
        super().__init__(f"{message}\n{block}" if block else message)
        self.role, self.said = role, said


def lost_or(
    role: Role, completed: subprocess.CompletedProcess
) -> subprocess.CompletedProcess:
    """`completed`, unless the 255 is ssh's own. ssh says why whenever it fails,
    so a 255 with an empty stderr is the command's."""
    if completed.returncode == SSH_UNREACHABLE and completed.stderr != "":
        # None: the session streamed its stderr to the terminal.
        raise Unreachable(role, completed.stderr or "")
    return completed


def _session(
    role: Role,
    argv: Sequence[str],
    *,
    mux: bool = False,
    options: Sequence[str] = (),
    stream: bool = False,
    **run,
) -> subprocess.CompletedProcess:
    if run.get("stdin") is None:
        options = [*options, "-n"]
    command = ssh_argv(role, options, [c_command(argv)], mux)
    if stream:
        return proc.stream_guest(command, ui.guest_out, ui.guest_err)
    return proc.run(command, guest=role.name, **run)


def on_box(
    role: Role,
    argv: Sequence[str],
    *,
    mux: bool = False,
    options: Sequence[str] = (),
    check: bool = False,
    **run,
) -> subprocess.CompletedProcess:
    """Run argv on the box under the C locale. Raises Unreachable on ssh's own
    255, and with `check` when the command failed there. An operator session over
    the master first has the master carry the forwards."""
    if mux and role is OPERATOR:
        operator_master()
    completed = lost_or(role, _session(role, argv, mux=mux, options=options, **run))
    if check:
        proc.checked(completed, shlex.join(argv), "on the box")
    return completed


def control_argv(role: Role, action: str, *spec: str) -> List[str]:
    """`ssh -O action` to the role's master. It reads no config file, so it works
    whatever files the box has."""
    return [
        "ssh",
        "-F",
        "/dev/null",
        *sshconfig.ssh_opt("ControlPath", role.control_path),
        "-O",
        action,
        *spec,
        state.box.vm_host,
    ]


# What `ssh -O check` prints for a master that answers, and for none.
MASTER_PID_RE = re.compile(r"Master running \(pid=(\d+)\)")
NO_MASTER_MARK = "Control socket connect("


def master_pid(role: Role) -> Optional[int]:
    """The pid of the role's ssh master, or None when ssh says none answers."""
    argv = control_argv(role, "check")
    check = proc.run(argv)
    said = check.stderr + check.stdout
    found = MASTER_PID_RE.search(said)
    if check.returncode == 0 and found is not None:
        return int(found.group(1))
    if check.returncode == SSH_UNREACHABLE and NO_MASTER_MARK in said:
        return None
    raise YoError(proc.failed_message(shlex.join(argv), check.returncode, said.strip()))


def stop_master(role: Role, failure: str) -> None:
    """Ask the role's master to quit, and raise `failure` when one still answers."""
    # Its exit code is not judged: a master that died by itself makes it fail.
    exit_run = proc.run(control_argv(role, "exit"))
    if master_pid(role) is not None:
        said = ui.quoted_block(exit_run.stderr)
        raise YoError(
            f"{failure}:\n{said}" if said else f"{failure} (ssh said nothing)"
        )


def master_removals(role: Role) -> List[Removal]:
    """Closing the role's ssh master, if one runs. Its socket is in the instance
    directory, so it must quit before that directory goes."""
    if master_pid(role) is None:
        return []

    def close(held: state.HeldBox) -> None:
        master = f"{state.box.name}'s {role.name} ssh master"
        stop_master(role, f"{master} is still running after `ssh -O exit`")

    return [Removal(f"close the {role.name}'s ssh master", close)]


def forward_agent_opts() -> List[str]:
    """`yo ssh`'s forward of 1Password's agent. ssh forwards only while it holds
    an agent, so it is the identity agent too. A host without its own 1Password
    holds a forwarded agent, which is never forwarded onward."""
    host = state.driver()
    identity = sshconfig.ssh_opt("IdentityAgent", host.identity_agent())
    if not host.forwards_op():
        return identity
    return sshconfig.ssh_opt("ForwardAgent", host.op_sock()) + identity


# A word on stdout: an exit code alone is also a login shell, sudo or ssh failing.
PRESENT, ABSENT = "present", "absent"


def exists_probe(path: str) -> List[str]:
    script = f'if [ -e "$1" ]; then echo {PRESENT}; else echo {ABSENT}; fi'
    return ["sh", "-c", script, "sh", path]


def path_verdict(role: Role, path: str, completed: subprocess.CompletedProcess) -> bool:
    """Whether an exists_probe says `path` exists; any other answer is an error."""
    probe = shlex.join(exists_probe(path))
    word = proc.checked(completed, probe, "on the box").stdout.strip()
    if word not in (PRESENT, ABSENT):
        raise YoError(
            f"cannot tell whether {path} exists on {state.box.name}: asked as "
            f"{role.name}, the box answered '{ui.shown(word)}'"
        )
    return word == PRESENT


def guest_path_exists(role: Role, path: str, *, mux: bool) -> bool:
    return path_verdict(role, path, on_box(role, exists_probe(path), mux=mux))


def bootstrapped() -> bool:
    """Whether the box carries the version stamp its build writes; the seed image
    has none. A login of its own, which declares no forward."""
    return guest_path_exists(OPERATOR, VERSION_STAMP, mux=False)


def not_bootstrapped_message() -> str:
    return (
        f"{state.box.name} is not bootstrapped yet: it has no agent account, and "
        f"nothing is forwarded into it; build it with: {state.box_cmd('bootstrap')}"
    )


# SIGPIPE ignored: a dead forward is then ssh-add's exit 1, not ssh's 255.
OP_PROBE = ("sh", "-c", "trap '' PIPE; exec ssh-add -l")
AWS_PROBE = ("curl", "-sS", "--max-time", "5", "--unix-socket", AGENT_AWS_BROKER_SOCK)
AWS_PROBE += ("http://broker/health",)


@dataclass(frozen=True)
class Forward:
    """A host socket the operator's master carries into the guest."""

    name: str
    guest_sock: str
    host_sock: str
    probe: Tuple[str, ...]
    host_end: str  # where a forward that is down shows why

    @property
    def spec(self) -> str:
        ends = map(sshconfig.forward_path, (self.guest_sock, self.host_sock))
        return ":".join(ends)


def op_forward() -> Optional[Forward]:
    """The 1Password forward, None on a host without a 1Password of its own."""
    if not state.driver().forwards_op():
        return None
    sock = state.driver().op_sock()
    host_end = f"the 1Password agent at {sock}"
    return Forward("1Password", OP_GUEST_SOCK, sock, OP_PROBE, host_end)


def aws_broker_forward() -> Forward:
    sock = state.in_instance(state.AWS_BROKER_SOCK)
    host_end = f"the AWS broker, whose log is {state.in_instance(state.AWS_BROKER_LOG)}"
    return Forward("AWS broker", AWS_BROKER_GUEST_SOCK, sock, AWS_PROBE, host_end)


# What `ssh -O cancel` prints, exiting 0, for a forward its master does not carry.
CANCEL_NOT_CARRIED = (
    "mux_client_forward: forwarding request failed: port not forwarded",
    "muxclient: master cancel forward request failed",
)


def ask_master(action: str, spec: str, deadline: Optional[float]) -> Optional[str]:
    """Ask the operator's master to "cancel" or "forward" `spec`. None when done,
    else why not."""
    argv = control_argv(OPERATOR, action, "-R", spec)
    done = proc.run(argv, timeout=proc.seconds_left(deadline))
    if done.returncode != 0:
        detail = proc.failure_detail(done)
        return proc.failed_message(shlex.join(argv), done.returncode, detail)
    if action == "cancel":
        said = tuple(line.strip() for line in done.stderr.splitlines() if line.strip())
        if said not in ((), CANCEL_NOT_CARRIED):
            answer = proc.said_suffix(" ".join(said))
            return f"{shlex.join(argv)} gave an answer yo cannot read{answer}"
    return None


def operator_master(within: Optional[float] = None, *, take_over: bool = False) -> bool:
    """Open the operator's master and declare both reverse forwards on it. True
    when the box is bootstrapped; one that is not gets the master alone.

    Each forward is declared every time: a master that carries it sends nothing
    to the guest, so a forward another device bound since stays theirs. Only
    `take_over` (`yo up`, `yo bootstrap`) cancels it first, to win the socket
    back: the hook taking over would make two devices fight on every ssh. A
    refused forward does not stop the next; one error names each. With `within`,
    all of it ends in that many seconds (RunTimeout)."""
    deadline = None if within is None else time.monotonic() + within
    options = []
    if within is not None:
        dial = str(sshconfig.SSH_CONNECT_TIMEOUT_SECONDS)
        options = sshconfig.ssh_opt("ConnectTimeout", dial)
    # One login opens the master and reads the stamp; not on_box, which calls this.
    login = _session(
        OPERATOR,
        exists_probe(VERSION_STAMP),
        mux=True,
        options=options,
        timeout=proc.seconds_left(deadline),
    )
    if not path_verdict(OPERATOR, VERSION_STAMP, lost_or(OPERATOR, login)):
        return False
    refused = []
    for forward in filter(None, (op_forward(), aws_broker_forward())):
        spec = forward.spec
        failure = (take_over and ask_master("cancel", spec, deadline)) or ask_master(
            "forward", spec, deadline
        )
        if failure:
            refused.append(f"the {forward.name} forward: {failure}")
    if refused:
        raise YoError("; ".join(refused))
    return True


NO_IDENTITIES_WORDS = "The agent has no identities"
# ssh-add's words for a forward that leads nowhere.
DEAD_WORDS = (
    "communication with agent failed",
    "Error connecting to agent",
    "Could not open a connection",
)


def forward_problem(forward: Forward, *, mux: bool = False) -> Optional[str]:
    """Why the agent cannot use `forward`, or None. An agent that lists no key is
    usable, and gets NO_KEY_NOTICE. Unreachable when ssh cannot log in."""
    done = on_box(AGENT, forward.probe, mux=mux)
    if done.returncode == 0:
        return None
    said = done.stdout + done.stderr
    unknown = ""
    if forward.probe == OP_PROBE:
        if done.returncode == 1 and NO_IDENTITIES_WORDS in said:
            ui.err(f"yo: {NO_KEY_NOTICE}")
            return None
        if not any(words in said for words in DEAD_WORDS):
            unknown = " with words yo does not know"
    words = " ".join((done.stderr or done.stdout).split())
    suffix = proc.said_suffix(ui.shown(words))
    return f"its probe exited {done.returncode}{unknown}{suffix}"


def require_forwards(batch: Sequence[Forward]) -> None:
    """Probe every forward of `batch`, then raise once, naming each that is down."""
    down = []
    for forward in batch:
        problem = forward_problem(forward, mux=True)
        if problem is not None:
            down.append(
                f"the {forward.name} forward is down ({problem}) — its host end is "
                f"{forward.host_end}"
            )
    if down:
        raise YoError(f"{'; '.join(down)} — restore with: {state.yo_cmd('up')}")


AGENT_LOGIN_WORD = "yolobox-agent-login"
# ssh's line when sshd refused every key (OpenSSH, sshconnect2.c).
SSH_KEY_REFUSED_RE = re.compile(r"[^@\s]+@\S+: Permission denied \([a-z,-]+\)\.")


def broken_agent_login() -> Optional[str]:
    """Why a bootstrapped box's agent account cannot be used, or None when its
    login runs a command; Unreachable when ssh cannot reach the box."""
    # ssh's own log (-E) tells whose words a failure is: the agent's rc files can
    # print anything on stderr, a refused key's line too.
    with tempfile.NamedTemporaryFile(prefix="yo-ssh-", suffix=".log") as log:
        done = _session(AGENT, ["echo", AGENT_LOGIN_WORD], options=["-E", log.name])
        ssh_said = log.read().decode("utf-8", "replace")
    if done.returncode == 0 and done.stdout.strip() == AGENT_LOGIN_WORD:
        return None
    if done.returncode == SSH_UNREACHABLE and ssh_said.strip():
        lines = ssh_said.splitlines()
        if not any(SSH_KEY_REFUSED_RE.fullmatch(line.strip()) for line in lines):
            raise Unreachable(AGENT, ssh_said)
        return (
            f"{state.box.name} is bootstrapped, but its sshd refuses the agent's "
            f"login; run {state.box_cmd('bootstrap')}, which declares the account "
            f"again: {ssh_said.strip()}"
        )
    return (
        f"{state.box.name} is bootstrapped, but the agent's login shell does not run "
        f"`echo {AGENT_LOGIN_WORD}`: the agent's own rc files, or the box's build; "
        f"look with {state.yo_cmd('ssh')}, or rebuild with "
        f"{state.box_cmd('bootstrap')}\nits session exited "
        f"{done.returncode}{proc.what_it_said(done)}"
    )


def require_agent_account() -> None:
    """The gate of every command that needs the agent."""
    problem = broken_agent_login()
    if problem is not None:
        # The stamp is read only now, to name why.
        raise YoError(problem if bootstrapped() else not_bootstrapped_message())
