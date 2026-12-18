"""Reverse forwards into the guest, the operator's ssh master that carries them, and the herdr machine."""

from __future__ import annotations

import argparse
import enum
import json
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from . import aws, common, proc, sshconfig, sshx, state, ui, unlock
from .config import (
    AGENT_AWS_BROKER_SOCK,
    AWS_BROKER_PROXY_UNIT,
    NO_KEY_NOTICE,
    OP_AGENT_PROXY_UNIT,
    SSH_CONFIG_INCLUDE_LINE,
)
from .driver import Removal
from .sshx import AGENT, OPERATOR
from .ui import RunTimeout, YoError
from .unlock import Endpoint


def herdr_machine_id(listing_json: str) -> Optional[str]:
    """The id of the herdr machine whose target is this box's alias, or None.

    `herdr machine remove` takes that id, not the target. A matching entry
    without a usable id is an error, never a guess, for `yo bootstrap` too: it
    exists, but nothing can remove it.
    """
    try:
        entries = json.loads(listing_json)
    except ValueError:
        raise YoError("herdr machine list --json produced unparseable output")
    if not isinstance(entries, list):
        raise YoError("herdr machine list --json did not print a JSON array")
    for entry in entries:
        if isinstance(entry, dict) and entry.get("target") == state.box.herdr_alias:
            machine_id = entry.get("id")
            if not isinstance(machine_id, str) or not machine_id:
                raise YoError(
                    "herdr machine list --json: the entry for %s has no id, so yo "
                    "cannot tell which machine it is. Inspect it with `herdr machine "
                    "list --json` and delete it by hand with `herdr machine remove "
                    "<id>`" % state.box.herdr_alias
                )
            return machine_id
    return None


def herdr_binary() -> Optional[str]:
    return shutil.which("herdr")


def listed_herdr_machine_id(herdr: str) -> Optional[str]:
    listing = proc.run([herdr, "machine", "list", "--json"], check=True)
    return herdr_machine_id(listing.stdout)


def herdr_machine_removals(herdr: str) -> List[Removal]:
    """The herdr machine registered for this box, as a step of `yo destroy`; none
    when herdr has no such machine."""
    machine_id = listed_herdr_machine_id(herdr)
    if machine_id is None:
        return []

    def remove(held: state.HeldBox) -> None:
        proc.run([herdr, "machine", "remove", machine_id], check=True)

    return [Removal("delete the herdr machine %s" % state.box.herdr_alias, remove)]


def ensure_herdr_machine(held: state.HeldBox, ssh_config_includes_the_vm: bool) -> None:
    """Under the box lock, listed and added in one hold: two bootstraps must
    not both add the machine."""
    herdr = herdr_binary()
    if herdr is None:
        ui.err(
            "yo: herdr not found on this host's PATH — skipping herdr machine registration"
        )
        return
    if listed_herdr_machine_id(herdr) is None:
        add_herdr_machine(herdr, ssh_config_includes_the_vm)


def add_herdr_machine(herdr: str, ssh_config_includes_the_vm: bool) -> None:
    if not ssh_config_includes_the_vm:
        # herdr runs `ssh <alias>`, and the alias exists only in the file that
        # ~/.ssh/config includes; without the line ssh cannot resolve it.
        ui.err(
            "yo: not saving the herdr machine %s: ~/.ssh/config does not reach the box's"
            " ssh config, so herdr cannot resolve the host." % state.box.herdr_alias
        )
        ui.err(
            "    Add this line to the top of ~/.ssh/config, then run %s again:"
            % state.hint(state.driver().hints.register_remedy)
        )
        ui.err("        %s" % SSH_CONFIG_INCLUDE_LINE)
        return
    alias = state.box.herdr_alias
    argv = [herdr, "machine", "add", alias, "--label", alias]
    proc.checked(proc.run(argv), shlex.join(argv))


class OpAgent(enum.Enum):
    """What `ssh-add -l` through the 1Password forward said, by the words it
    said: the one reading of that probe."""

    SERVES_KEYS = "serves_keys"
    NO_IDENTITIES = "no_identities"
    DEAD = "dead"
    UNKNOWN = "unknown"


# ssh-add's words: an agent that answers and lists nothing, and a forward that
# leads nowhere (the socket is missing, or nothing listens behind it).
NO_IDENTITIES_WORDS = "The agent has no identities"
DEAD_WORDS = (
    "communication with agent failed",
    "Error connecting to agent",
    "Could not open a connection",
)


def op_agent_answer(completed: subprocess.CompletedProcess) -> OpAgent:
    """The `ssh-add -l` probe, decided only from exit 0 and from words it
    prints; any other answer is UNKNOWN (judge_op_agent shows its words)."""
    said = completed.stdout + completed.stderr
    if completed.returncode == 0:
        return OpAgent.SERVES_KEYS
    if completed.returncode == 1 and NO_IDENTITIES_WORDS in said:
        return OpAgent.NO_IDENTITIES
    if any(words in said for words in DEAD_WORDS):
        return OpAgent.DEAD
    return OpAgent.UNKNOWN


@dataclass(frozen=True)
class ForwardVerdict:
    """What a forward's probe says: `failure`, why the agent cannot use the
    forward (None when it can), and `notice`, a line to show although it can."""

    failure: Optional[str] = None
    notice: Optional[str] = None


def probe_said(completed: subprocess.CompletedProcess) -> str:
    said = " ".join((completed.stderr or completed.stdout or "").split())
    return proc.said_suffix(ui.shown(said))


def exited(completed: subprocess.CompletedProcess) -> ForwardVerdict:
    return ForwardVerdict(
        failure="its probe exited %d%s" % (completed.returncode, probe_said(completed))
    )


def judge_op_agent(completed: subprocess.CompletedProcess) -> ForwardVerdict:
    answer = op_agent_answer(completed)
    if answer is OpAgent.SERVES_KEYS:
        return ForwardVerdict()
    if answer is OpAgent.NO_IDENTITIES:
        return ForwardVerdict(notice=NO_KEY_NOTICE)
    if answer is OpAgent.DEAD:
        return exited(completed)
    return ForwardVerdict(
        failure="its probe exited %d with words yo does not know%s"
        % (completed.returncode, probe_said(completed))
    )


def judge_aws_broker(completed: subprocess.CompletedProcess) -> ForwardVerdict:
    if completed.returncode == 0:
        return ForwardVerdict()
    return exited(completed)


# How long the broker probe waits for an answer through the forward.
BROKER_PROBE_SECONDS = 5


@dataclass(frozen=True)
class ReverseForward:
    """A forward into the guest: `unit` names the guest's proxy of it, a
    socket unit and the path unit that starts it once the forward exists."""

    name: str
    unit: str
    probe: Tuple[str, ...]
    judge: Callable[[subprocess.CompletedProcess], ForwardVerdict]
    # Where a forward that is down shows why: what answers at the host's end.
    host_end: str


# `ssh-add -l` with SIGPIPE ignored, so a dead forward is ssh-add's own exit 1,
# never a death by SIGPIPE that ssh would report as 255.
OP_PROBE = ("sh", "-c", "trap '' PIPE; exec ssh-add -l")


def one_password_forward() -> ReverseForward:
    return ReverseForward(
        "1password",
        OP_AGENT_PROXY_UNIT,
        OP_PROBE,
        judge_op_agent,
        "the 1Password agent at %s" % state.driver().op_sock(),
    )


def op_forward() -> Optional[ReverseForward]:
    """The 1Password forward this device's box has, None on a host without a
    1Password of its own: it holds a forwarded agent, which no box is handed."""
    return one_password_forward() if state.driver().forwards_op() else None


def aws_broker_forward() -> ReverseForward:
    return ReverseForward(
        "aws-broker",
        AWS_BROKER_PROXY_UNIT,
        (
            "curl",
            "-sS",
            "--max-time",
            str(BROKER_PROBE_SECONDS),
            "--unix-socket",
            AGENT_AWS_BROKER_SOCK,
            "http://broker/health",
        ),
        judge_aws_broker,
        "the AWS broker, whose log is %s" % state.aws_broker_log(),
    )


def judge_forward(forward: ReverseForward, *, mux: bool = False) -> ForwardVerdict:
    """What the probe of a forward says, for `yo status` and require_forwards to
    show. The one probe of a forward. With `mux` it rides the agent's master, as
    a session command's own logins do. A login ssh could not make is
    Unreachable, never a probe's answer."""
    return forward.judge(sshx.probe(AGENT, list(forward.probe), mux=mux))


def path_unit_load(unit: str) -> subprocess.CompletedProcess:
    """`systemctl show -p LoadState` of the proxy's path unit, on the box."""
    return sshx.probe(
        OPERATOR, ["systemctl", "show", "-p", "LoadState", "--value", unit + ".path"]
    )


def down_proxy_remedy(unit: str, path_load: subprocess.CompletedProcess) -> str:
    """What brings back the proxy `unit` while its forward is down, decided by
    `path_load`, what path_unit_load said: `yo up` declares the forward and
    the path unit starts the socket, but a box built before the path units
    has none, which no `yo up` adds. The one decision, for `yo status` and
    require_forwards."""
    word = path_load.stdout.strip() if path_load.returncode == 0 else None
    if word == "loaded":
        return "restore with: %s" % state.yo_cmd("up")
    if word == "not-found":
        return (
            "the box has no %s.path, which starts %s.socket once its forward "
            "exists: the box was built before that unit; %s"
            % (unit, unit, state.recreate_chain())
        )
    return "yo cannot tell whether the box has %s.path: systemctl show exited %d%s" % (
        unit,
        path_load.returncode,
        proc.what_it_said(path_load),
    )


def require_forwards(batch: Sequence[ReverseForward]) -> None:
    """Probes every forward of `batch`, says each notice, then raises once,
    naming each that is down with what its probe said and its host end to look
    at, and what brings it back (down_proxy_remedy), each remedy once."""
    down = []
    remedies: List[str] = []
    for forward in batch:
        verdict = judge_forward(forward, mux=True)
        if verdict.notice is not None:
            ui.err("yo: %s" % verdict.notice)
        if verdict.failure is not None:
            down.append(
                "the %s guest forward is down (%s) — its host end is %s"
                % (forward.name, verdict.failure, forward.host_end)
            )
            remedy = down_proxy_remedy(forward.unit, path_unit_load(forward.unit))
            if remedy not in remedies:
                remedies.append(remedy)
    if down:
        raise YoError("%s — %s" % ("; ".join(down), "; ".join(remedies)))


def vm_services() -> bool:
    """The box's host-side services past the operator's master, which the
    caller declared on a bootstrapped box (sshx.operator_master): the AWS
    broker serving today's allowlist, or stopped, declared before any forward
    is probed, so one that is down never keeps another from coming up. Then
    each forward the guest uses is probed, and one error names every one that
    is down. True when the guest has AWS. They serve the agent, whose login the
    caller has checked."""
    has_aws = aws.ensure_aws_broker()
    op = op_forward()
    used = [] if op is None else [op]
    if has_aws:
        used.append(aws_broker_forward())
    require_forwards(used)
    return has_aws


# How long `yo _ensure-forwards` may take in all: long enough for an operator
# to approve 1Password's prompt for the key that opens the master, short of
# the two minutes a master whose box is paused waits for its keepalive.
ENSURE_FORWARDS_SECONDS = 30


def cmd_ensure_forwards(args: argparse.Namespace) -> None:
    """`yo _ensure-forwards BOX`, which the box's ssh config runs before an ssh
    to one of its names (Match exec), from a herdr pane, an editor or a bare
    ssh: the master carries the forwards, and what went wrong is one line.

    Another yo that holds the box's lock is acting on the box (up, bootstrap,
    destroy, ...) and declares what it needs itself, so this returns at once:
    panes that reconnect together open one master, and none is opened while
    the box is being destroyed. The AWS broker is left to the next yo session
    command, which starts it and pushes the guest's profiles. Every failure,
    the reading of why included, is the one prefixed line."""
    try:
        ensure_forwards()
    except common.LockBusy:
        return
    except YoError as failure:
        raise YoError(
            "forwards not set up: %s" % " ".join((failure.message or "").split())
        )


def ensure_forwards() -> None:
    try:
        with state.box_lock(wait=False):
            sshx.operator_master(within=ENSURE_FORWARDS_SECONDS)
    except RunTimeout:
        raise YoError(
            "%s did not answer within %d s" % (state.box.name, ENSURE_FORWARDS_SECONDS)
        )
    except sshx.Unreachable as failure:
        raise YoError(unreachable_reason(failure))


def unreachable_reason(failure: sshx.Unreachable) -> str:
    """Why ssh could not reach the box, in one line: a box in its initrd says
    so and names the unlock, read off its banner as `yo status` reads it, at
    the host and port yo's own ssh config names, so the hook needs ssh alone; any
    other failure is yo's own first line and the last line ssh said, not the
    whole of ssh's banner."""
    if unlock.endpoint_kind(sshconfig.written_endpoint()).kind is Endpoint.INITRD:
        return "%s; unlock it with: %s" % (
            unlock.waiting_in_initrd(),
            state.box_cmd("up"),
        )
    head = " ".join((failure.message or "").splitlines()[0].split())
    said = ui.last_line(failure.said)
    return "%s (ssh said: %s)" % (head, said) if said else head
