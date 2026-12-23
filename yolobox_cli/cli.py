"""The command line: the table of commands, the choice of the box and the process
entry point."""

from __future__ import annotations

import argparse
import functools
import os
import re
import signal
import sys
from typing import Any, Callable, Dict, NamedTuple, Sequence, Tuple

from . import (
    aws,
    config,
    cp,
    driver,
    lifecycle,
    proc,
    release,
    remote,
    session,
    sshconfig,
    sshx,
    state,
    status,
    ui,
)
from .common import FACTS
from .config import (
    DEFAULT_INSTANCE,
    ENSURE_FORWARDS_COMMAND,
    MAX_PORT,
    MIN_MEMORY_GIB,
)
from .driver import BoxAccess, LocalDriver
from .remote import RemoteDriver
from .ui import RunTimeout, YoError

EXIT_BROKEN_PIPE = 128 + signal.SIGPIPE
# Lima's own rule for an instance name (identifiers.Validate).
INSTANCE_NAME_RE = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*")
# Long enough to approve 1Password's prompt, short of the two minutes a master
# whose box is paused waits for its keepalive.
ENSURE_FORWARDS_SECONDS = 30
# The commands that act on the VM itself: a box on another host takes them there.
HOST_ONLY_COMMANDS = ("down", "bootstrap", "disk-grow", "port", "status")
# The smallest disk `yo up --disk` creates. The reasons are printed with a refusal.
MIN_DISK_GIB = 40
MIN_DISK_WHY = (
    "the box holds a 16 GiB swapfile plus the nix store of its first build, and "
    "a smaller disk fills up"
)
MIN_MEMORY_WHY = (
    "the box builds its own system, and with less the nix evaluator is OOM-killed "
    "during the first bootstrap, before the box has a swapfile"
)


def instance_name(value: str) -> str:
    """argparse `type=` of -m: a machine name of this host, or an ssh:// address,
    which takes the name its slug gives. Either way the unix sockets of its
    directory must fit. Returned as given."""
    if remote.is_url(value):
        try:
            name = remote.parse(value).slug
        except YoError as refused:
            raise argparse.ArgumentTypeError(refused.message)
        directory = state.instance_dir_of(config.STATE_INSTANCES_DIR, name)
    else:
        # "lima-x" would take the herdr alias that is the ssh host of the box "x".
        if (
            not INSTANCE_NAME_RE.fullmatch(value)
            or value.startswith("lima-")
            # The flake matches the same pattern against YOLOBOX_HOSTNAME.
            or not re.fullmatch(FACTS["hostname_label_re"], state.hostname_for(value))
        ):
            raise argparse.ArgumentTypeError(
                f"{value!r} is not a usable machine name (letters and digits, joined "
                "by single '-', at most 55 characters, not starting with 'lima-')"
            )
        directory = state.instance_dir_of(driver_for(sys.platform).instances_dir, value)
    refusal = state.sockets_refusal(directory, sys.platform)
    if refusal is not None:
        raise argparse.ArgumentTypeError(refusal)
    return value


def driver_for(platform: str) -> LocalDriver:
    """The driver for a host OS. Imported here only: a host ships only its own."""
    if platform == "darwin":
        from . import lima

        return lima.LIMA
    if platform == "linux":
        from . import libvirt

        return libvirt.LIBVIRT
    raise YoError(f"yo drives the box from macOS or Linux, not {platform!r}")


def chosen_box(machine: str) -> Tuple[BoxAccess, str, str]:
    """The driver, the name on this device and the -m word of the box `machine`
    names: this host's own machine, or a box on another host by its address."""
    local = driver_for(sys.platform)
    if not remote.is_url(machine):
        return local, machine, machine
    address = remote.parse(machine)
    return RemoteDriver(address, local), address.slug, str(address)


def gib(what: str, floor: int = 1, why: str = "") -> Callable[[str], int]:
    """argparse `type=` of a size: whole GiB, at least `floor` because `why`."""

    def parse(value: str) -> int:
        if not proc.is_ascii_number(value) or int(value) == 0:
            raise argparse.ArgumentTypeError(
                f"{what} must be a whole number of GiB greater than 0, got '{value}'"
            )
        if int(value) < floor:
            raise argparse.ArgumentTypeError(
                f"{what} must be at least {floor} GiB, got {int(value)}: {why}"
            )
        return int(value)

    return parse


def number_up_to(what: str, most: int, value: str) -> int:
    if not proc.is_ascii_number(value) or not 1 <= int(value) <= most:
        raise argparse.ArgumentTypeError(
            f"{what} must be a number from 1 to {most}, got '{value}'"
        )
    return int(value)


def box_cpus(value: str) -> int:
    """argparse `type=` of --cpus: from 1 to one less than the host's CPUs."""
    try:
        most = driver.spare_cpus()
    except YoError as failure:
        raise argparse.ArgumentTypeError(f"--cpus cannot be used: {failure.message}")
    return number_up_to("--cpus", most, value)


# One line serves every machine on both hosts, so the help can name it.
INCLUDE_LINE = f'"{config.SSH_CONFIG_INCLUDE_LINE}"'
EPILOG = """\
enter, code and zed take the directory the same way: with a project argument,
pick among the VM's git repos with fzf; without one, the guest mirror of the
current directory (its deepest existing ancestor, or the guest home when the
cwd is outside $HOME)."""


def argument(*names: str, **kwargs: Any) -> Tuple[Sequence[str], Dict[str, Any]]:
    return names, kwargs


SIZES = (
    argument(
        "--memory",
        metavar="GiB",
        type=gib("--memory", MIN_MEMORY_GIB, MIN_MEMORY_WHY),
        help=f"memory, at least {MIN_MEMORY_GIB}",
    ),
    argument(
        "--disk",
        metavar="GiB",
        type=gib("--disk", MIN_DISK_GIB, MIN_DISK_WHY),
        help=f"disk, at least {MIN_DISK_GIB}; it only grows",
    ),
    argument(
        "--cpus",
        metavar="N",
        type=box_cpus,
        help="CPUs, from 1 to one less than the host's",
    ),
)
PROJECT = (argument("project", nargs="?"),)


class Command(NamedTuple):
    """One command. `defaults` say what main() does before `func` runs: `session`
    brings up the master and the forwards, `ssh_first` writes a missing ssh config
    (a session command, up, bootstrap and disk-grow write it themselves)."""

    name: str
    func: Callable[[argparse.Namespace], None]
    summary: str
    description: str
    arguments: Sequence[Tuple[Sequence[str], Dict[str, Any]]] = ()
    defaults: Sequence[str] = ()


COMMANDS = (
    Command(
        "up",
        lifecycle.cmd_up,
        "Start the VM.",
        """\
Start the VM and unlock its encrypted disk; 1Password is asked (Touch ID) only
when the initrd asks for the passphrase. Safe to run again. The size flags
create a new box at that size, or resize a stopped one, keeping its data, before
it starts (--disk boots it twice, as disk-grow does); a box that is up is
refused them: yo down first. A start needs the box's memory plus 4 GiB free.
On a box another host runs (-m ssh://...), it only attaches this device (ssh
config, host key, herdr machine, forwards) and takes no size flag; down,
bootstrap, disk-grow, port and status run on the box's host.""",
        SIZES,
    ),
    Command(
        "down", lifecycle.cmd_down, "Stop the VM.", "Stop the VM.", (), ("ssh_first",)
    ),
    Command(
        "destroy",
        lifecycle.cmd_destroy,
        "Delete the VM and everything on it.",
        """\
Delete the VM, its disk, yo's files for it and its herdr machine. Everything on
the box is lost; a running box is powered off without asking, and its AWS broker
stopped. The Include line in ~/.ssh/config and the downloaded base image stay.
On a box another host runs, only this device's registration is removed.""",
        (argument("--yes", action="store_true", help="delete; without it, only list"),),
        ("ssh_first",),
    ),
    Command(
        "status",
        status.cmd_status,
        "Describe the VM.",
        """\
Describe the VM and its disk usage on both sides. Exits 1 when a check found
something wrong: an unreachable VM, an unencrypted disk, egress rules not in
force, a dead forward or broker, a yo version that differs from the box's.""",
        (),
        ("ssh_first",),
    ),
    Command(
        "bootstrap",
        lifecycle.cmd_bootstrap,
        "Create and build the VM from the pinned flake ref.",
        """\
Create the VM if needed, build the NixOS configuration of the pinned flake ref
and reboot into it. Safe to run again. The size flags work as in yo up.
The first encrypted boot encrypts the disk in place: the box is unusable until
it finishes, which can take many minutes, and its first minutes (an offline
filesystem shrink) must not be interrupted.""",
        (
            argument(
                "--version",
                metavar="REF",
                type=release.bootstrap_version,
                help="a release (1.7.2), a branch or tag of aka-rider/yolobox, or "
                "github:OWNER/REPO/REF; "
                "default: this yo's release (required on a dev build)",
            ),
        )
        + SIZES,
    ),
    Command(
        "gc",
        lifecycle.cmd_gc,
        "Report and reclaim the VM's disk usage.",
        """\
Report what uses the VM's disk; --yes reclaims caches: journald, coredumps, nix
garbage and download caches, npm, podman, the tool caches under ~/.cache,
cargo's registry and Go's caches at their default paths. The next build is
slower and needs network. Model weights and app data are never touched, and
/tmp scratchpads are only reported. --deep adds per-project build output that
git ignores and that has its manifest beside it: target with a Cargo.toml, .next
and node_modules with a package.json, .venv with a pyproject.toml or a
requirements.txt. Any other directory of these names is kept and named. Run it
from the host.""",
        (
            argument("--deep", action="store_true", help="also per-project output"),
            argument("--yes", action="store_true", help="reclaim; without it, report"),
        ),
        ("ssh_first",),
    ),
    Command(
        "disk-grow",
        lifecycle.cmd_disk_grow,
        "Raise the VM's disk ceiling.",
        """\
Raise the disk ceiling (grow only; the file is sparse) and grow the encrypted
root into it. Restarts the VM when the ceiling moves and needs the disk
passphrase (1Password, Touch ID). Safe to repeat.""",
        (argument("size", type=gib("disk-grow size"), metavar="GiB"),),
    ),
    Command(
        "ssh",
        session.cmd_ssh,
        "Plain shell in the VM as the operator account.",
        "Shell as the operator account (the one with sudo), or run one command.",
        (argument("ssh_cmd", nargs=argparse.REMAINDER, metavar="cmd..."),),
        ("session",),
    ),
    Command(
        "enter",
        session.cmd_enter,
        "Shell in the VM as the agent account.",
        """\
Shell as the unprivileged agent account, in the guest twin of the current
project. 1Password and the AWS broker ride the operator's ssh master; set
AWS_PROFILE to pick an allow-listed profile. An agent started here is invisible
to herdr: run agents on the yolobox herdr machine instead.""",
        PROJECT,
        ("session",),
    ),
    Command(
        "cp",
        cp.cmd_cp,
        "Copy files between the host and the agent account.",
        """\
Copy as scp does. A guest path starts with ":": ":" is the guest twin of the
current directory, ":rel" is under it, ":~/x" under the guest home, ":/abs" must
be under the guest home or /tmp. All sources are on one side, the destination
on the other.""",
        (argument("paths", nargs="+", metavar="path"),),
        ("session",),
    ),
    Command(
        "code",
        session.cmd_code,
        "Open VS Code Remote-SSH in the VM.",
        """\
Open VS Code as the agent account. Needs the ms-vscode-remote.remote-ssh
extension and, in ~/.ssh/config (yo code offers to add it):
%s"""
        % INCLUDE_LINE,
        PROJECT,
        ("session",),
    ),
    Command(
        "zed",
        session.cmd_zed,
        "Open Zed in the VM.",
        """\
Open Zed as the agent account. Needs in ~/.ssh/config (yo zed offers to add it):
%s"""
        % INCLUDE_LINE,
        PROJECT,
        ("session",),
    ),
    Command(
        "port",
        session.cmd_port,
        "Forward a guest port onto the host's loopback (Linux hosts).",
        """\
Forward a guest TCP port to a free port of this host's 127.0.0.1, over the
operator's ssh connection, and print the address; it lasts as long as that
connection. On macOS lima mirrors guest ports, so this exits 64 there.""",
        (
            argument(
                "guest_port",
                type=functools.partial(number_up_to, "guest port", MAX_PORT),
                metavar="GUEST_PORT",
            ),
        ),
    ),
    Command(
        "aws-check",
        session.cmd_aws_check,
        "Heal the AWS broker and check every allow-listed profile from the guest.",
        """\
Start or heal the host AWS credentials broker, push its config into the VM, and
run sts get-caller-identity there for every allow-listed profile.""",
        (),
        ("ssh_first",),
    ),
)


def add_machine(parser: argparse.ArgumentParser, default: str) -> None:
    parser.add_argument(
        "-m",
        "--machine",
        metavar="NAME",
        type=instance_name,
        default=default,
        help=(
            f"machine to drive (default: {DEFAULT_INSTANCE}), or "
            "ssh://[user@]host[:port] of a box on another host (IPv6 in brackets)"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    raw = functools.partial(
        argparse.ArgumentParser,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser = raw(
        prog="yo",
        description="yo — thin host-side CLI for the NixOS-VM yolobox.",
        epilog=EPILOG,
    )
    parser.add_argument(
        "--version", "-V", action="version", version=f"yolobox {config.YO_VERSION}"
    )
    add_machine(parser, DEFAULT_INSTANCE)
    parser.set_defaults(
        needs_driver=True,
        needs_tool=True,
        session=False,
        ssh_first=False,
    )
    # A metavar of its own: the default lists every command, the hidden one too.
    subparsers = parser.add_subparsers(
        dest="command", required=True, metavar="command", parser_class=raw
    )

    def cmd_help(args: argparse.Namespace) -> None:
        target = parser if args.topic is None else subparsers.choices[args.topic]
        target.print_help()

    names = [command.name for command in COMMANDS] + ["help"]
    help_command = Command(
        "help",
        cmd_help,
        "Print the help of a command, or of yo itself.",
        "Print the help of a command, or of yo itself. yo help gc is yo gc --help.",
        (argument("topic", nargs="?", choices=names),),
    )
    for command in COMMANDS + (help_command,):
        sub = subparsers.add_parser(
            command.name, help=command.summary, description=command.description
        )
        # SUPPRESS: a subparser default would overwrite a -m before the command.
        add_machine(sub, argparse.SUPPRESS)
        for flags, kwargs in command.arguments:
            sub.add_argument(*flags, **kwargs)
        sub.set_defaults(
            func=command.func,
            needs_driver=command is not help_command,
            **dict.fromkeys(command.defaults, True),
        )
    # Hidden: no help, so no listing. The ssh config's hook runs it, from a client
    # whose PATH may lack limactl, and it needs ssh alone: no tool check.
    hook = subparsers.add_parser(ENSURE_FORWARDS_COMMAND)
    hook.add_argument(
        "machine", metavar="BOX", type=instance_name, help=argparse.SUPPRESS
    )
    hook.set_defaults(func=cmd_ensure_forwards, needs_tool=False, ssh_first=True)
    return parser


def cmd_ensure_forwards(args: argparse.Namespace) -> None:
    """What the ssh config's hook runs before an ssh to the box. It never waits
    for the box lock: its holder declares what it needs itself, and none may open
    a master while the box is destroyed. Every failure is one prefixed line."""
    try:
        ensure_forwards()
    except state.BoxBusy:
        return
    except YoError as failure:
        raise YoError(
            f"forwards not set up: {' '.join((failure.message or '').split())}"
        )


def ensure_forwards() -> None:
    try:
        with state.box_lock(wait=False):
            sshx.operator_master(within=ENSURE_FORWARDS_SECONDS)
    except RunTimeout:
        raise YoError(
            f"{state.box.name} did not answer within {ENSURE_FORWARDS_SECONDS} s"
        )
    except sshx.Unreachable as failure:
        raise YoError(unreachable_reason(failure))


def unreachable_reason(failure: sshx.Unreachable) -> str:
    """Why ssh could not reach the box, in one line. A box in its initrd says so,
    read off its banner at the address yo's own ssh config names."""
    if lifecycle.read_banner(sshconfig.written_endpoint())[0] is lifecycle.Sshd.INITRD:
        return (
            f"{state.box.name} is in its initrd: finish its boot with: "
            f"{state.box_cmd('up')}"
        )
    head = " ".join((failure.message or "").splitlines()[0].split())
    said = ui.last_line(failure.said)
    return f"{head} (ssh said: {said})" if said else head


def remote_command(
    parser: argparse.ArgumentParser, args: argparse.Namespace, box: RemoteDriver
) -> Callable[[argparse.Namespace], None]:
    """What the command does for a box on another host, decided before anything
    is written."""
    if args.command in HOST_ONLY_COMMANDS:
        raise remote.host_only(args.command)
    if args.func is not lifecycle.cmd_up:
        remote.require_attached(box)
        return args.func
    if lifecycle.asked_size(args).asked:
        parser.error(
            "--memory, --disk and --cpus size a box its host runs: give them "
            "to yo up there"
        )
    return lifecycle.cmd_attach


def open_session_services() -> None:
    """Declare again what `yo up` declares, so that any session command restores a
    master, a forward or a broker that died. A failure is said and the session
    still starts: `yo ssh` is the way into a box whose forwards are broken."""
    try:
        sshconfig.write_ssh_config()
        if sshx.operator_master():
            aws.vm_services()
    except YoError as failure:
        lost = isinstance(failure, sshx.Unreachable) and failure.role is sshx.OPERATOR
        what = (
            f"{state.box.name} does not take the operator's login, so nothing is "
            "forwarded into this session"
            if lost
            else "this session runs without what is not up"
        )
        ui.err(f"yo: {what}: {failure.message}")


def main(argv: Sequence[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.needs_driver:
        box_driver, name, machine = chosen_box(args.machine)
        state.set_box(box_driver, name, machine)
        # Before any tool runs: the name reaches the box's cidata and sshd config.
        config.operator_account(state.driver().operator())
        if isinstance(box_driver, RemoteDriver):
            args.func = remote_command(parser, args, box_driver)
        if args.needs_tool:
            state.driver().require_tool()
        if args.ssh_first:
            sshconfig.ensure_ssh_config_files()
        # Refused before the session services, which contact the box.
        if args.func is session.cmd_enter and not session.on_terminal():
            raise YoError(
                "enter opens an interactive shell, and stdin or stdout is not a "
                "terminal"
            )
        if args.session:
            open_session_services()
    args.func(args)
    return 0


def entry(argv: Sequence[str]) -> int:
    """Run `yo` with `argv` and return its exit code: the launcher's whole job."""
    try:
        return main(argv)
    except YoError as failure:
        if failure.message:
            ui.err(f"yo: {failure.message}")
        return failure.code
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # The interpreter's own flush at exit would fail again.
        os._exit(EXIT_BROKEN_PIPE)
