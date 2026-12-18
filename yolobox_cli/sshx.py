"""The ssh roles and the one place that builds an ssh command line for the guest."""

from __future__ import annotations

import re
import shlex
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from . import proc, sshconfig, state, ui
from .config import (
    AGENT_USER,
    AWS_BROKER_GUEST_SOCK,
    OP_GUEST_SOCK,
    SSH_UNREACHABLE,
    VERSION_STAMP,
)
from .driver import Removal, SshFacts, identity_agent
from .sshconfig import FIRST_CONTACT_OPTS
from .ui import YoError


@dataclass(frozen=True)
class SshRole:
    user: Optional[str]
    own_control_path: bool
    pins_host_key: bool = True

    @property
    def name(self) -> str:
        """The account the role logs in as, for a message: "operator" or the agent's."""
        return self.user or "operator"


OPERATOR = SshRole(None, False)
AGENT = SshRole(AGENT_USER, True)
# Only for the first fetch of the guest's host keys (host_key_fetch_role):
# with nothing pinned yet there is nothing to check a key against.
OPERATOR_FIRST_CONTACT = SshRole(None, False, pins_host_key=False)


def host_key_fetch_role() -> SshRole:
    """The role ensure_guest_known_hosts fetches the guest's host keys with.

    First contact only while nothing is pinned: a fresh instance, or a file
    emptied by hand. Once a pin exists the fetch is pinned too, so a key that
    changed under a kept known_hosts (a VM recreated behind yo's back, or
    something else holding the port) is ssh's own REMOTE HOST IDENTIFICATION
    HAS CHANGED refusal, never learned anew and then trusted with the agent
    forward. The pin is keyed on the machine's name (HostKeyAlias), so this
    holds across a change of the ssh port too. The way out of a stale pin is
    to delete the file.
    """
    pin = proc.read_text_file(state.known_hosts_path(), errors="surrogateescape")
    if pin is None or not pin.strip():
        return OPERATOR_FIRST_CONTACT
    return OPERATOR


def proved_ssh_facts() -> SshFacts:
    """The box's ssh facts, read once, with the listener on their port proved
    the VM's (Lima's hostagent, or passt's account). Every connection that
    offers the operator's key or root to a host key nothing checked goes
    through here first: the initrd's gate and the host-key fetch. The caller
    dials the port these facts name, so the port proved is the port reached."""
    facts = state.driver().ssh_facts()
    state.driver().verify_vm_listener(facts.port)
    return facts


def ssh_options(role: SshRole, mux: bool = False) -> List[str]:
    """The options every ssh and scp that yo spawns for the guest starts with."""
    argv = ["-F", state.ssh_cfg()]
    if not role.pins_host_key:
        argv += FIRST_CONTACT_OPTS
    if role.user is not None:
        argv += sshconfig.ssh_opt("User", role.user)
    if not mux:
        argv += sshconfig.ssh_opt("ControlPath", "none")
    elif role.own_control_path:
        argv += sshconfig.ssh_opt("ControlPath", state.agent_control_path())
    return argv


# Before every command yo runs in the guest: yo reads the words and the order
# of what it prints (lsblk, df, ssh-add, sort), which the guest's locale would
# translate. An interactive session keeps the operator's locale.
GUEST_C_LOCALE = ["env", "LC_ALL=C"]


def guest_argv(
    role: SshRole,
    argv: Sequence[str],
    *,
    stdin: bool,
    mux: bool = False,
    ssh_log: Optional[str] = None,
    port: Optional[int] = None,
    connect_timeout: Optional[int] = None,
) -> List[str]:
    """`ssh` running `argv` on the box under the C locale: the one way a
    command yo reads reaches the guest. Without `stdin`, ssh's stdin is
    closed (-n). With `ssh_log`, ssh writes its own messages to that file
    (-E), apart from the guest's stderr, which the guest controls. With
    `port`, ssh dials that port, whatever the ssh config says. With
    `connect_timeout`, ssh gives up dialling after that many seconds, whatever
    the ssh config says."""
    return (
        ["ssh"]
        + ssh_options(role, mux)
        + ([] if stdin else ["-n"])
        + ([] if ssh_log is None else ["-E", ssh_log])
        + ([] if port is None else sshconfig.ssh_opt("Port", str(port)))
        + (
            []
            if connect_timeout is None
            else sshconfig.ssh_opt("ConnectTimeout", str(connect_timeout))
        )
        + [state.box.vm_host, shlex.join(GUEST_C_LOCALE + list(argv))]
    )


def interactive_argv(
    role: SshRole, options: Sequence[str], remote: Sequence[str]
) -> List[str]:
    """`ssh` for a session the operator types into: `remote` reaches the guest's
    shell as given, in the operator's locale."""
    return ["ssh"] + ssh_options(role) + list(options) + [state.box.vm_host, *remote]


def control_path(role: SshRole) -> str:
    """The socket of the role's master: the agent's own, or the operator's."""
    if role.own_control_path:
        return state.agent_control_path()
    return state.operator_control_path()


def control_argv(role: SshRole, action: str, *spec: str) -> List[str]:
    """`ssh -O action` to the role's master: no command reaches the guest. It
    reads no config file, as the socket alone reaches the master, so ssh's
    own answer says whether one runs, whatever files the box has."""
    return (
        ["ssh", "-F", "/dev/null"]
        + sshconfig.ssh_opt("ControlPath", control_path(role))
        + ["-O", action, *spec, state.box.vm_host]
    )


# What `ssh -O check` prints: the master's pid when one answers, and, when
# none does, the failed connect to its socket (no socket, or a stale one).
MASTER_PID_RE = re.compile(r"Master running \(pid=(\d+)\)")
NO_MASTER_MARK = "Control socket connect("


def master_pid(role: SshRole) -> Optional[int]:
    """The pid of the role's ssh master, or None when ssh says none answers its
    socket. Any other answer is an error that shows it: an exit code alone
    cannot tell a missing master from an ssh that failed for another reason."""
    argv = control_argv(role, "check")
    check = proc.run(argv)
    said = check.stderr + check.stdout
    found = MASTER_PID_RE.search(said)
    if check.returncode == 0 and found is not None:
        return int(found.group(1))
    if check.returncode == SSH_UNREACHABLE and NO_MASTER_MARK in said:
        return None
    raise YoError(proc.failed_message(shlex.join(argv), check.returncode, said.strip()))


def master_alive(role: SshRole) -> bool:
    return master_pid(role) is not None


def stop_master(role: SshRole, failure: str) -> None:
    """Ask the role's ssh master to quit, and raise `failure` (then ssh's stderr)
    when one still answers. What counts is that none is left: a master that died
    on its own since the caller looked makes the exit fail, and that is fine."""
    exit_run = proc.run(control_argv(role, "exit"))
    if master_alive(role):
        said = ui.quoted_block(exit_run.stderr)
        raise YoError(
            "%s:\n%s" % (failure, said) if said else "%s (ssh said nothing)" % failure
        )


def master_removals(role: SshRole) -> List[Removal]:
    """Closing the role's ssh master, if one runs. Both roles' mux sessions open
    one (ControlMaster auto, ControlPersist yes) at a socket inside the
    instance directory, so it must quit before that directory goes."""
    if not master_alive(role):
        return []

    def close(held: state.HeldBox) -> None:
        stop_master(
            role,
            "%s's %s ssh master is still running after `ssh -O exit`"
            % (state.box.name, role.name),
        )

    return [Removal("close the %s's ssh master" % role.name, close)]


def forward_agent_opts() -> List[str]:
    """`yo ssh`'s forward of 1Password's agent. ssh requests a forward only
    while it holds an agent itself, and the ssh config gives the Lima roles
    IdentityAgent none, so the forwarded agent is the identity agent too;
    IdentitiesOnly in the config keeps the login on the instance's own key. A host
    that has no 1Password of its own holds a forwarded agent, which is never
    forwarded onward: the login only reads its keys."""
    host = state.driver()
    identity = sshconfig.ssh_opt("IdentityAgent", identity_agent(host))
    if not host.forwards_op():
        return identity
    return sshconfig.ssh_opt("ForwardAgent", host.op_sock()) + identity


def session_run(
    role: SshRole,
    argv: Sequence[str],
    *,
    stdin: Optional[bytes] = None,
    env: Optional[Dict[str, str]] = None,
    mux: bool = False,
    capture: bool = True,
    check: bool = False,
    merge_stderr: bool = False,
    binary: bool = False,
    filtered: bool = False,
    ssh_log: Optional[str] = None,
    port: Optional[int] = None,
    connect_timeout: Optional[int] = None,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    """One ssh session running `argv` on the box, as it is, killed after
    `timeout` seconds when given. Only ssh_run and operator_master call it."""
    return proc.run(
        guest_argv(
            role,
            argv,
            stdin=stdin is not None,
            mux=mux,
            ssh_log=ssh_log,
            port=port,
            connect_timeout=connect_timeout,
        ),
        capture=capture,
        check=check,
        stdin=stdin,
        env=env,
        merge_stderr=merge_stderr,
        binary=binary,
        filtered=filtered,
        timeout=timeout,
        guest=role.name,
    )


def ssh_run(
    role: SshRole, argv: Sequence[str], **kwargs
) -> subprocess.CompletedProcess:
    """session_run, as every command yo runs on the box. A session of the
    operator over its master first has the master carry the forwards
    (operator_master), so no command that opens the master leaves it without
    them."""
    if kwargs.get("mux") and role is OPERATOR:
        operator_master()
    return session_run(role, argv, **kwargs)


class Unreachable(YoError):
    """ssh could not reach the box (exit 255), as opposed to a command that failed
    there. `said` is what ssh printed, for a caller that shows less of it."""

    def __init__(self, message: str, said: str = "") -> None:
        super().__init__(message)
        self.said = said


def unreachable(role: SshRole, said: Optional[str] = None) -> Unreachable:
    """The role's session exited 255, with what ssh printed (`said`); None when
    its stderr was streamed to the terminal instead. The message says whose
    session and which code, since a command the agent runs on the box can exit
    255 too: the reader can then tell the two apart."""
    message = state.not_up_hint(
        "cannot reach %s as %s (the %s's ssh session exited %d, ssh's own code for "
        "no connection)" % (state.box.name, role.name, role.name, SSH_UNREACHABLE)
    )
    block = ui.quoted_block(said or "")
    return Unreachable("%s\n%s" % (message, block) if block else message, said or "")


def lost_or(
    role: SshRole, completed: subprocess.CompletedProcess
) -> subprocess.CompletedProcess:
    """`completed`, for a caller that reads the exit code as the command's. ssh's
    own 255 is raised as Unreachable first. ssh says why whenever it fails, so a
    255 with an empty stderr is the command's own: it exited 255, or a signal
    ended it."""
    if completed.returncode == SSH_UNREACHABLE and completed.stderr != "":
        raise unreachable(role, completed.stderr)
    return completed


def probe(role: SshRole, argv: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    """ssh_run for a caller that reads the exit code as the command's (lost_or)."""
    return lost_or(role, ssh_run(role, argv, **kwargs))


def guest_out(argv: Sequence[str], **kwargs) -> str:
    """What a command printed on the box. Unreachable when the box is lost, YoError with
    the command's stderr when it failed there: its output is a fact only if it succeeded."""
    return proc.checked(
        probe(OPERATOR, argv, **kwargs), shlex.join(argv), "on the box"
    ).stdout


# What an exists_probe prints: one of the two words, nothing else.
PRESENT, ABSENT = "present", "absent"


def exists_probe(path: str) -> List[str]:
    """A guest command that names whether `path` exists: a word, because an
    exit code alone is also a login shell, sudo or ssh failing."""
    return [
        "sh",
        "-c",
        'if [ -e "$1" ]; then echo %s; else echo %s; fi' % (PRESENT, ABSENT),
        "sh",
        path,
    ]


STAMP_PROBE = exists_probe(VERSION_STAMP)


def path_verdict(said: str, path: str, role: SshRole) -> bool:
    """Whether the word an exists_probe printed says `path` exists; any other
    word is an error that shows it."""
    word = said.strip()
    if word not in (PRESENT, ABSENT):
        raise YoError(
            "cannot tell whether %s exists on %s: asked as %s, the box answered '%s'"
            % (path, state.box.name, role.name, ui.shown(word))
        )
    return word == PRESENT


def guest_path_exists(role: SshRole, path: str, *, mux: bool) -> bool:
    """Whether `path` exists on the box, as `role` sees it. The answer is a
    word on stdout, so a session that fails is an error, never a verdict.
    Unreachable when the role cannot log in."""
    argv = exists_probe(path)
    said = proc.checked(
        probe(role, argv, mux=mux), shlex.join(argv), "on the box"
    ).stdout
    return path_verdict(said, path, role)


def bootstrapped() -> bool:
    """Whether the box carries the version stamp its build writes: the box's
    own declaration that `yo bootstrap` built it. The seed image has none. The
    probe is a login of its own, apart from the operator's master: for a
    caller that declares nothing (operator_master reads the stamp too)."""
    return guest_path_exists(OPERATOR, VERSION_STAMP, mux=False)


def reverse_forwards() -> List[Tuple[str, str]]:
    """The reverse forwards of the operator's master, each its name for a
    message and its `-R` spec, `guest socket:host socket`: 1Password's agent,
    and the AWS broker's socket. A host that has no 1Password of its own
    declares only the second: it holds a forwarded agent, which no box may be
    handed on."""
    op = [("1Password", OP_GUEST_SOCK, state.driver().op_sock())]
    pairs = (op if state.driver().forwards_op() else []) + [
        ("AWS broker", AWS_BROKER_GUEST_SOCK, state.aws_broker_sock())
    ]
    return [
        (name, "%s:%s" % (sshconfig.forward_path(guest), sshconfig.forward_path(host)))
        for name, guest, host in pairs
    ]


# What `ssh -O cancel` prints for a forward its master does not carry, as a
# master that git or an editor opened. ssh exits 0 then too.
CANCEL_NOT_CARRIED = (
    "mux_client_forward: forwarding request failed: port not forwarded",
    "muxclient: master cancel forward request failed",
)


def cancel_refusal(spec: str, deadline: Optional[float]) -> Optional[str]:
    """Cancels the master's forward `spec`, so that asking for it again binds
    it anew. None when it is cancelled or the master carried none; otherwise
    why not: a failed ssh, or an answer yo cannot read."""
    argv = control_argv(OPERATOR, "cancel", "-R", spec)
    completed = proc.run(argv, timeout=proc.seconds_left(deadline))
    if completed.returncode != 0:
        return proc.failed_message(
            shlex.join(argv), completed.returncode, proc.failure_detail(completed)
        )
    said = tuple(line.strip() for line in completed.stderr.splitlines() if line.strip())
    if said not in ((), CANCEL_NOT_CARRIED):
        return "%s gave an answer yo cannot read%s" % (
            shlex.join(argv),
            proc.said_suffix(" ".join(said)),
        )
    return None


def forward_refusal(
    spec: str, deadline: Optional[float], take_over: bool
) -> Optional[str]:
    """Asks the operator's master for the forward `spec`, cancelling it first
    when `take_over`. None when the master carries it, else why not."""
    if take_over:
        refusal = cancel_refusal(spec, deadline)
        if refusal is not None:
            return refusal
    argv = control_argv(OPERATOR, "forward", "-R", spec)
    completed = proc.run(argv, timeout=proc.seconds_left(deadline))
    if completed.returncode != 0:
        return proc.failed_message(
            shlex.join(argv), completed.returncode, proc.failure_detail(completed)
        )
    return None


def operator_master(within: Optional[float] = None, *, take_over: bool = False) -> bool:
    """The one place the operator's ssh master is opened and its forwards are
    declared: after it the master answers and carries both reverse forwards.
    True when the box is bootstrapped. A box not bootstrapped yet has no
    directory to bind them in and nothing to serve, so it gets the master
    alone. Every operator session over the master (ssh_run) and every command
    that needs only the master comes here, so no master of yo's lacks them.

    The login opens the master when none answers, rides it otherwise, and names
    the box's state in the same answer; it never goes through ssh_run, as it is
    the step that declares the forwards. Both forwards are then declared every
    time, whoever opened the master (git, an editor, a bare ssh): a master that
    already carries a forward answers success and sends nothing to the guest.
    So a session of another device that bound the same guest socket since
    keeps it, and only `take_over` (`yo up`, `yo bootstrap`) cancels each
    forward first, so that its bind is new and, the guest's sshd running with
    StreamLocalBindUnlink, wins the socket back. The hook and the session
    commands never take over, or two devices would fight over the sockets on
    every ssh. The same StreamLocalBindUnlink replaces a socket a dead master
    left. A forward that is refused does not keep the other from being asked
    for; one error then names each refused.

    With `within`, ssh gives up dialling after SSH_CONNECT_TIMEOUT_SECONDS, and
    the whole of it ends within that many seconds (RunTimeout): a master whose
    box is paused answers nothing until its keepalive gives up."""
    deadline = None if within is None else time.monotonic() + within
    dial = None if within is None else sshconfig.SSH_CONNECT_TIMEOUT_SECONDS
    session = session_run(
        OPERATOR,
        STAMP_PROBE,
        mux=True,
        connect_timeout=dial,
        timeout=proc.seconds_left(deadline),
    )
    said = proc.checked(
        lost_or(OPERATOR, session), shlex.join(STAMP_PROBE), "on the box"
    ).stdout
    if not path_verdict(said, VERSION_STAMP, OPERATOR):
        return False
    refused = []
    for name, spec in reverse_forwards():
        failure = forward_refusal(spec, deadline, take_over)
        if failure is not None:
            refused.append("the %s forward: %s" % (name, failure))
    if refused:
        raise YoError("; ".join(refused))
    return True


def not_bootstrapped_message() -> str:
    return (
        "%s is not bootstrapped yet: it has no agent account, and nothing is "
        "forwarded into it; build it with: %s"
        % (state.box.name, state.box_cmd("bootstrap"))
    )


# What the agent's login prints once its session ran: the proof sshd let it in.
AGENT_LOGIN_WORD = "yolobox-agent-login"
# ssh's own line when sshd refused every key it offered (OpenSSH's
# sshconnect2.c: "%s@%s: Permission denied (%s)."). It is judged only in
# ssh's log (-E), which the guest cannot write: the agent's rc files can print
# the same words on the session's stderr and exit 255.
SSH_KEY_REFUSED_RE = re.compile(r"[^@\s]+@\S+: Permission denied \([a-z,-]+\)\.")


def broken_agent_login() -> Optional[str]:
    """Why a bootstrapped box's agent account cannot be used, or None when its
    login runs a command; Unreachable when ssh cannot reach the box at all.
    The caller knows the box is bootstrapped, or asks only once this fails.

    Each failure is named by whose words say it, kept apart by ssh's -E: in
    ssh's own log, sshd refusing the key is the account's, which `yo
    bootstrap` declares again, and any other line beside ssh's 255 is the box
    out of reach; with nothing there, the login ran, and the agent's shell
    failed it."""
    with tempfile.NamedTemporaryFile(prefix="yo-ssh-", suffix=".log") as log:
        completed = ssh_run(AGENT, ["echo", AGENT_LOGIN_WORD], ssh_log=log.name)
        ssh_said = log.read().decode("utf-8", "replace")
    if completed.returncode == 0 and completed.stdout.strip() == AGENT_LOGIN_WORD:
        return None
    if completed.returncode == SSH_UNREACHABLE and ssh_said.strip():
        refused = any(
            SSH_KEY_REFUSED_RE.fullmatch(line.strip()) for line in ssh_said.splitlines()
        )
        if not refused:
            raise unreachable(AGENT, ssh_said)
        return (
            "%s is bootstrapped, but its sshd refuses the agent's login; run %s, "
            "which declares the account again: %s"
            % (state.box.name, state.box_cmd("bootstrap"), ssh_said.strip())
        )
    return (
        "%s is bootstrapped, but the agent's login shell does not run `echo %s`: "
        "the agent's own rc files, or the box's build; look with %s, or rebuild "
        "with %s\nits session exited %d%s"
        % (
            state.box.name,
            AGENT_LOGIN_WORD,
            state.yo_cmd("ssh"),
            state.box_cmd("bootstrap"),
            completed.returncode,
            proc.what_it_said(completed),
        )
    )


def require_agent_account() -> None:
    """The gate of every command that needs the agent. The stamp is read only
    when the login fails, to name why: the seed image has no agent account,
    and a bootstrapped box whose agent cannot log in is broken. A refused
    agent is ssh's 255 like a lost box; reading the stamp is the operator's
    login, which raises Unreachable when the box is gone."""
    problem = broken_agent_login()
    if problem is not None:
        raise YoError(problem if bootstrapped() else not_bootstrapped_message())
