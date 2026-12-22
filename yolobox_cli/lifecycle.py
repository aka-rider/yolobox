"""Taking the box from whatever it is to UP, and the commands that act on its life."""

from __future__ import annotations

import argparse
import enum
import os
import re
import shlex
import socket
import subprocess
import time
from typing import List, NamedTuple, Optional, Tuple

from . import (
    agent,
    aws,
    driver,
    guest,
    herdr,
    proc,
    release,
    remote,
    sshconfig,
    sshx,
    state,
    ui,
)
from .common import FACTS
from .config import (
    FILE_MODE_PRIVATE,
    HELPER,
    INITRD_SSH_BANNER_MARK,
    LUKS_DEVICE,
    LUKS_KEY_ITEM,
    SSH_UNREACHABLE,
    STAGE2_SSH_BANNER_MARK,
)
from .driver import NO_SIZE, Size, SshFacts, VmState
from .sshx import AGENT, OPERATOR
from .ui import YoError

# The fullest the root may be for the first boot to encrypt it in place.
IN_PLACE_MAX_USED_PERCENT = 90
DISK_FSTYPE_PLAIN = "ext4"
DISK_FSTYPE_LUKS = "crypto_LUKS"
LUKS_MAPPER = FACTS["luks_mapper"]
UNLOCK_HELPER = FACTS["initrd_unlock_helper"]
UNLOCKED_LINE = FACTS["unlock_unlocked_line"]
EXIT_WRONG_KEY = FACTS["unlock_exit_wrong_key"]
EXIT_ENCRYPT_FAILED = FACTS["unlock_exit_encrypt_failed"]
ASK_PASSWORD_DIR = FACTS["ask_password_dir"]
# For the initrd's root shell, builtins only: does an unanswered password ask wait?
ASK_PROBE = (
    f'for f in {ASK_PASSWORD_DIR}/ask.*; do if [ -e "$f" ]; then echo ask=pending; '
    "exit 0; fi; done; echo ask=none"
)
# The wait for UP, restarted by every sign of progress, and the poll interval.
BOOT_SECONDS = 600
POLL_SECONDS = 2
# RFC 4253 section 4.2: the identification line's size cap and shape.
SSH_BANNER_MAX_BYTES = 255
SSH_IDENTIFICATION_RE = re.compile(r"SSH-2\.0-\S+(?: .*)?")


class Sshd(enum.Enum):
    NONE = 1  # nothing answers
    INITRD = 2  # the banner carries the initrd's word
    BOX = 3  # the stage-2 word, or no word (the seed image)
    ALIEN = 4  # not an ssh identification, or not the VM's


class Endpoint(NamedTuple):
    """The port's banner and proved listener, good for one login."""

    facts: SshFacts
    sshd: Sshd
    said: str  # its banner, or what came instead


class State(enum.Enum):
    ABSENT = 1
    OFF = 2
    BOOTING = 3  # running, and no sshd lets the operator in yet
    SEALED = 4  # the initrd answers and refuses root
    BUSY = 5  # the initrd lets root in and asks for nothing: maybe encrypting
    LOCKED = 6  # the initrd asks for the passphrase
    UP = 7
    STUCK = 8  # paused, broken, or a stranger on the port


class Seen(NamedTuple):
    state: State
    message: str  # what the box is and what to do about it, for every command


def read_banner(address: driver.SshAddress) -> Tuple[Sshd, str]:
    """The sshd the port offers, and its line or what came instead. No login."""
    timeout = sshconfig.SSH_CONNECT_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout
    banner, silence = b"", "the connection closed before a line came"
    # TCP may hand the line over in pieces.
    try:
        with socket.create_connection(address, timeout=timeout) as conn:
            while b"\n" not in banner and len(banner) < SSH_BANNER_MAX_BYTES:
                # A timeout of 0 would mean a non-blocking socket.
                conn.settimeout(max(0.001, deadline - time.monotonic()))
                chunk = conn.recv(SSH_BANNER_MAX_BYTES - len(banner))
                if not chunk:
                    break
                banner += chunk
    except (socket.timeout, ConnectionRefusedError, ConnectionResetError) as failure:
        silence = ui.os_error_reason(failure)
    except OSError as failure:
        reason = ui.os_error_reason(failure)
        raise YoError(f"cannot read the ssh banner on {address}: {reason}")
    if not banner:
        return Sshd.NONE, f"no ssh banner: {silence}"
    line = banner.split(b"\n", 1)[0].decode("ascii", "replace")
    if not SSH_IDENTIFICATION_RE.fullmatch(line.rstrip("\r")):
        return Sshd.ALIEN, line
    if INITRD_SSH_BANNER_MARK in line.split():
        return Sshd.INITRD, line
    return Sshd.BOX, line


def unpinned_argv(remote_command: str, facts: SshFacts, user: str) -> List[str]:
    """ssh that pins nothing: the initrd's host key is new on every boot."""
    options = {
        "IdentityFile": facts.identity_file,
        "IdentitiesOnly": "yes",
        "IdentityAgent": facts.identity_agent,
        "User": user,
        "Port": str(facts.address.port),
        "ControlPath": "none",
        "BatchMode": "yes",
        "ConnectTimeout": str(sshconfig.SSH_CONNECT_TIMEOUT_SECONDS),
        "ServerAliveInterval": str(sshconfig.SSH_ALIVE_INTERVAL_SECONDS),
        "LogLevel": "ERROR",
    }
    argv = ["ssh", "-F", "/dev/null"]
    for key, value in options.items():
        argv += sshconfig.ssh_opt(key, value)
    return argv + guest.FIRST_CONTACT_OPTS + [facts.address.host, remote_command]


def approach() -> Endpoint:
    """Read the banner and, when a sshd answers, prove its listener is the VM's."""
    facts = state.driver().ssh_facts()
    sshd, said = read_banner(facts.address)
    if sshd is Sshd.NONE:
        return Endpoint(facts, sshd, said)
    try:
        found = state.driver().listeners(facts.address.port)
    except YoError as failure:
        raise YoError(
            f"cannot prove that {state.box.name}'s VM holds {facts.address}, so yo "
            f"does not connect: {failure.message}"
        )
    if found is not None and not found.owners:
        return Endpoint(facts, Sshd.NONE, f"nothing listens on {facts.address}")
    if found is not None and set(found.owners) != {found.vm}:
        said = (
            f"{facts.address} is held by {', '.join(found.owners)}, and the VM's own "
            f"process is {found.vm}, so yo does not connect: find the holder with "
            f"`{found.command}`, stop it, and run the command again"
        )
        return Endpoint(facts, Sshd.ALIEN, said)
    if sshd is Sshd.ALIEN:
        said = (
            f"{facts.address} answers {ui.shown(said)}, which is no ssh "
            "identification: something else holds it"
        )
    return Endpoint(facts, sshd, said)


def root_argv(at: Endpoint, remote_command: str) -> List[str]:
    """The one root login. Only a proved initrd gets it."""
    if at.sshd is not Sshd.INITRD:
        raise YoError(f"{state.box.name} is not in its initrd: {ui.shown(at.said)}")
    return unpinned_argv(remote_command, at.facts, "root")


def ssh_words(login: subprocess.CompletedProcess) -> str:
    """What ssh said, on one line and escaped: the words may be the guest's."""
    words = ui.shown(" ".join(login.stderr.split()))
    return f"the probe exited {login.returncode} and ssh said: {words or 'nothing'}"


def observe(held: Optional[state.HeldBox]) -> Seen:
    """What the box is now. The only place that classifies it."""
    name, box, up = state.box.name, state.hypervisor(), state.box_cmd("up")
    status = box.vm_status()
    if status is None:
        return Seen(State.ABSENT, state.not_created())
    if status.state is VmState.OFF:
        return Seen(State.OFF, f"{name} is off: start it with {up}")
    if status.state is VmState.OTHER:
        return Seen(State.STUCK, status.reason)
    at = approach()
    if at.sshd is Sshd.ALIEN:
        return Seen(State.STUCK, f"{at.said} — {box.where_to_look}")
    if at.sshd is Sshd.INITRD:
        return look_inside(held, at)
    said, fix = at.said, ""
    if at.sshd is Sshd.BOX:
        operator = unpinned_argv("true", at.facts, state.host_user())
        login = proc.run(operator, stdin=b"", guest="operator")
        if login.returncode == 0:
            return Seen(State.UP, f"{name} is up")
        said = f"its sshd did not let the operator in: {ssh_words(login)}"
        fix = f"fix {box.login_fix}, then run {up}. Where to look: "
        if STAGE2_SSH_BANNER_MARK not in at.said.split():
            fix = (
                "if it keeps refusing, it is a seed image whose key never landed — "
                f"{state.recreate_chain()}. Where to look: "
            )
    return Seen(
        State.BOOTING,
        f"{name} is running but yo cannot reach it on {at.facts.address} ({said}) — "
        f"{fix}{box.where_to_look}",
    )


def look_inside(held: Optional[state.HeldBox], at: Endpoint) -> Seen:
    """Whether the initrd waits for the passphrase, asked under the box lock."""
    name, box, up = state.box.name, state.hypervisor(), state.box_cmd("up")
    if held is None:
        return Seen(
            State.BUSY,
            f"{name} is in its initrd, and another yo is acting on it, so yo does not "
            "look inside",
        )
    asked = proc.run(root_argv(at, ASK_PROBE), stdin=b"", guest="root")
    word = asked.stdout.strip() if asked.returncode == 0 else ""
    if word == "ask=pending":
        return Seen(
            State.LOCKED,
            f"{name} is in its initrd, waiting for the passphrase: {up} sends it",
        )
    force = (
        "If you know nothing is encrypting (the box was bootstrapped before this "
        f"boot), power it off with: {box.force_stop_command}"
    )
    if word == "ask=none":
        look = shlex.join(root_argv(at, "journalctl -b"))
        return Seen(
            State.BUSY,
            f"{name} is in its initrd and nothing there is waiting for the passphrase, "
            f"so it may be encrypting its disk in place. Finish the boot with {up}, "
            f"then {state.box_cmd('down')}. To look inside: {look}. {force}",
        )
    return Seen(
        State.SEALED,
        f"the initrd's sshd on {at.facts.address} does not let yo look inside "
        f"({ssh_words(asked)}), so yo cannot tell whether {name} waits for its "
        f"passphrase or is encrypting its disk. Fix the login ({box.login_fix}), then "
        f"run the command again. {force}",
    )


def unlock(passphrase: agent.PassphraseSource) -> Optional[bool]:
    """Send the passphrase to a proved initrd. True: the disk is open and mounted;
    False: the helper talked and the session ended; None: nothing came of it."""
    # The key first: its prompt can take minutes, and the proof must be fresh.
    key = passphrase()
    at = approach()
    if at.sshd is not Sshd.INITRD:
        return None
    last: List[str] = []
    errors: List[str] = []

    def say(line: str) -> None:
        last[:] = [line]
        ui.guest_out(line)

    argv = root_argv(at, UNLOCK_HELPER)
    code = proc.stream_guest(argv, say, errors.append, key + b"\n").returncode
    stderr = ui.quoted_block("\n".join(errors))
    if code == 0 and last == [UNLOCKED_LINE]:
        if stderr:
            ui.err(stderr)
        return True
    # 255: refused, not listening yet, or cut by switch-root. It repeats every poll.
    if code == SSH_UNREACHABLE:
        if last and stderr:
            ui.err(stderr)
        return False if last else None
    if code == EXIT_WRONG_KEY:
        raise YoError(
            f"the {LUKS_KEY_ITEM} key in 1Password does not open {LUKS_DEVICE} — a "
            "different key encrypted this disk, and there is no recovery slot"
        )
    if code == EXIT_ENCRYPT_FAILED:
        raise YoError(
            f"the in-place encryption of {LUKS_DEVICE} failed in the initrd — "
            f"{state.recreate_chain()}\n{stderr}"
        )
    raise YoError(
        f"the initrd helper failed: it exited {code}, and its last line was "
        f"'{ui.shown(''.join(last))}', not '{UNLOCKED_LINE}'\n{stderr}\n"
        f"look inside: {shlex.join(root_argv(at, 'journalctl -b'))}"
    )


def converge(
    held: state.HeldBox, passphrase: agent.PassphraseSource, size: Size = NO_SIZE
) -> None:
    """Take the box from whatever it is to UP, one observed step at a time."""
    starter: Optional[subprocess.Popen] = None
    acted = unlocked = False
    deadline = time.monotonic() + BOOT_SECONDS
    try:
        while True:
            # Read before the look: a start that ends during it may have done its work.
            starting = starter is not None and starter.poll() is None
            seen = observe(held)
            if seen.state is State.UP:
                break
            require_started(starter, wait=False)
            if seen.state is State.OFF and not acted:
                starter = state.hypervisor().start(held, size)
                acted, deadline = True, time.monotonic() + BOOT_SECONDS
            elif seen.state in (State.LOCKED, State.BUSY) and not unlocked:
                heard = unlock(passphrase)
                unlocked, acted = heard is True, True
                if heard is not None:
                    deadline = time.monotonic() + BOOT_SECONDS
            elif not acted or seen.state in (State.ABSENT, State.STUCK):
                raise YoError(seen.message)
            elif seen.state is State.OFF and not starting:
                # limactl reports Stopped until its VM exists.
                raise YoError(
                    f"{state.box.name} went off while yo waited for it — "
                    f"{state.hypervisor().where_to_look}"
                )
            if time.monotonic() > deadline:
                raise YoError(
                    f"{state.box.name} did not come up within {BOOT_SECONDS} s on "
                    f"{state.driver().ssh_address()}: " + seen.message
                )
            time.sleep(POLL_SECONDS)
        require_started(starter, wait=True)
    except BaseException:
        if starter is not None and starter.poll() is None:
            starter.terminate()
            starter.wait()
        raise


def require_started(starter: Optional[subprocess.Popen], wait: bool) -> None:
    """Refuse a start that failed; one still running passes unless `wait`."""
    if starter is None:
        return
    code = starter.wait() if wait else starter.poll()
    if code:
        check = state.yo_cmd("status")
        raise YoError(f"{state.box.name} start exited {code} — check: {check}")


def record_encryption() -> None:
    """Record an encrypted root once lsblk says so."""
    if not os.path.exists(state.in_instance(state.ENCRYPTED)) and sshx.bootstrapped():
        root_fstype()


def root_fstype() -> str:
    """The root device's type per lsblk. The only writer of the encryption record."""
    argv = ["lsblk", "-dno", "FSTYPE", LUKS_DEVICE]
    fstype = sshx.on_box(OPERATOR, argv, check=True).stdout.strip()
    if fstype not in (DISK_FSTYPE_LUKS, DISK_FSTYPE_PLAIN):
        raise YoError(
            state.not_up_hint(
                f"lsblk names the type of {LUKS_DEVICE} '{ui.shown(fstype)}', neither "
                f"{DISK_FSTYPE_LUKS} nor {DISK_FSTYPE_PLAIN}"
            )
        )
    record = state.in_instance(state.ENCRYPTED)
    if fstype == DISK_FSTYPE_LUKS and not os.path.exists(record):
        proc.atomic_write(record, "", FILE_MODE_PRIVATE)
    return fstype


def serve() -> None:
    """The services of a box that is up: operator's master, agent check, forwards."""
    if sshx.operator_master(take_over=True):
        problem = sshx.broken_agent_login()
        if problem is not None:
            raise YoError(problem)
        aws.vm_services()
    else:
        ui.err(f"yo: {sshx.not_bootstrapped_message()}")


def bring_up(
    held: state.HeldBox, passphrase: agent.PassphraseSource, size: Size, command: str
) -> None:
    """The one path to UP at `size`: judged, converged, recorded and configured."""
    box = state.hypervisor()
    status = box.vm_status()
    if status is None:
        size = size.for_creation()
        box.check_start(size, exists=False)
        box.create(held, size)
        size = NO_SIZE
    elif status.state is VmState.OFF:
        box.check_start(size, exists=True)
        passphrase.require_key()
    elif size.asked:
        # `yo up` restarts nothing by itself.
        flags = size.flags()
        what, way = f"{state.box.name} is {status.word}", f"{state.box_cmd('down')} && "
        if status.state is VmState.OTHER:
            what, way = status.reason.rstrip("."), "once it is off, "
        raise YoError(
            f"{what}. {' '.join(flags)} applies only to a box that is off; to start it "
            f"at that size: {way}{state.box_cmd(command, *flags)}"
        )
    converge(held, passphrase, size)
    sshconfig.write_ssh_config()
    guest.ensure_guest_known_hosts()
    record_encryption()


def asked_size(args: argparse.Namespace) -> Size:
    return Size(args.memory, args.disk, args.cpus)


def refuse_shrink(wanted: int) -> int:
    """The box's disk in GiB, refusing to make it smaller."""
    current = state.hypervisor().disk_gib()
    if wanted < current:
        raise YoError(
            f"{state.box.name}'s disk is already {current}GiB and can only grow — ask "
            f"for at least {current}"
        )
    return current


def say_forwarded_agent_served() -> None:
    """A host without 1Password used the agent forwarded to its ssh session."""
    if not state.driver().forwards_op():
        ui.err(
            "yo: this host has no 1Password: the agent forwarded to this ssh session "
            f"({state.driver().op_sock()}) unlocked the box and logged in, and no "
            "1Password forward is declared from this host"
        )


def cmd_up(args: argparse.Namespace) -> None:
    size = asked_size(args)
    with state.box_lock(wait=True) as held, agent.PassphraseSource() as passphrase:
        if size.disk_gib is not None and state.driver().exists():
            disk_grow(held, size.disk_gib, passphrase, size)
        else:
            bring_up(held, passphrase, size, "up")
        serve()
    say_forwarded_agent_served()


def cmd_down(args: argparse.Namespace) -> None:
    with state.box_lock(wait=False) as held:
        stop_box(held)


def stop_box(held: state.HeldBox) -> None:
    """`yo down` under the box lock, judged from the state read under it."""
    seen = observe(held)
    if seen.state is State.OFF:
        return
    if seen.state in (State.BOOTING, State.UP):
        state.hypervisor().stop(held)
        return
    if seen.state is State.LOCKED:
        # The initrd has no ACPI handler, and an unanswered passphrase ask proves that
        # nothing is being written: only then is a power-off safe.
        ui.out(
            f"{state.box.name} is waiting in its initrd for the passphrase, which "
            "cannot shut down; powering it off"
        )
        state.hypervisor().force_stop(held)
        return
    raise YoError(f"not stopping it: {seen.message}")


def destruction_steps() -> List[driver.Removal]:
    """Every piece of this machine that exists now, in the order to remove it."""
    # The masters' sockets live in the instance directory, so they close first. The
    # broker goes before the master it watches.
    steps = (
        sshx.master_removals(AGENT)
        + aws.broker_removals()
        + sshx.master_removals(OPERATOR)
        + state.driver().removals()
        + herdr.removals()
    )
    if not steps:
        ui.out(f"{state.box.name} has nothing to destroy")
    return steps


def cmd_destroy(args: argparse.Namespace) -> None:
    if not args.yes:
        steps = destruction_steps()
        for step in steps:
            ui.out(f"would {step.what}")
        if steps:
            again = state.yo_cmd("destroy", "--yes")
            ui.out(f"{state.driver().destroy_effect} Run {again} to do it.")
        return
    # Listed under the lock: a concurrent `yo up` could create or start the box.
    with state.box_lock(wait=False) as held:
        for step in destruction_steps():
            ui.out(step.what)
            step.remove(held)
        state.remove_box_lock(held)


def say_ok(message: str) -> None:
    ui.out(f"ok:   {message}")


def booted_generations() -> Tuple[str, str]:
    """The profile's generation and the one booted."""
    # Not through yolobox-guest: a fresh nixos-lima image has no helper yet.
    script = (
        "readlink -f /nix/var/nix/profiles/system && readlink -f /run/current-system"
    )
    lines = sshx.on_box(OPERATOR, ["sh", "-c", script], check=True).stdout.splitlines()
    profile, booted = (lines[0] if lines else ""), (lines[1] if len(lines) > 1 else "")
    if not booted:
        raise YoError(state.not_up_hint("cannot read the VM's generations"))
    return profile, booted


def cmd_bootstrap(args: argparse.Namespace) -> None:
    # Locked from the first read on: a `yo down` must not stop the box mid-rebuild.
    with state.box_lock(wait=True) as held, agent.PassphraseSource() as passphrase:
        bootstrap(held, args, passphrase)
    say_forwarded_agent_served()


def bootstrap(
    held: state.HeldBox, args: argparse.Namespace, passphrase: agent.PassphraseSource
) -> None:
    ref = args.version if args.version is not None else release.flake_ref()
    size = asked_size(args)
    # Read before the box is created: only a box that exists grows afterwards.
    grows = size.disk_gib is not None and state.driver().exists()
    if grows:
        refuse_shrink(size.disk_gib)
    bring_up(held, passphrase, size, "bootstrap")
    say_ok("VM up")

    if root_fstype() == DISK_FSTYPE_PLAIN:
        usage = guest.guest_root_usage()
        if usage.used_kib * 100 > usage.total_kib * IN_PLACE_MAX_USED_PERCENT:
            raise YoError(
                "%s's root is %d%% full, over the %d%% the in-place encryption allows "
                "— reclaim first: %s"
                % (
                    state.box.name,
                    usage.used_kib * 100 // usage.total_kib,
                    IN_PLACE_MAX_USED_PERCENT,
                    state.yo_cmd("gc", "--deep", "--yes"),
                )
            )
        ui.err(
            f"yo: the next boot encrypts {LUKS_DEVICE} in place. The box is unusable "
            "until it finishes (this can take many minutes on a large disk), and the "
            "first minutes, an offline filesystem shrink, must not be interrupted: "
            f"do not stop the VM or the host until {state.box_cmd('up')} reports "
            f'"unlocked". {state.yo_cmd("gc", "--deep", "--yes")} first shrinks the '
            "work."
        )

    # Resolved first, so a branch that did not move shows before the build.
    source = release.locked_rev(ref)
    say_ok(f"building {ref} at {source.rev} ({source.nar_hash})")
    pinned = release.pinned_ref(ref, source)
    rebuild_argv = release.nixos_rebuild_argv("boot", state.host_user(), pinned)
    rebuild = sshx.on_box(OPERATOR, rebuild_argv, mux=True, stream=True)
    if rebuild.returncode == release.REBUILD_BUSY_EXIT:
        raise YoError(
            f"another nixos-rebuild is already running in {state.box.name} (it holds "
            f"{release.REBUILD_LOCK}), perhaps one an interrupted bootstrap left "
            "behind. Wait for it to finish, see it with "
            f"{state.yo_cmd('ssh', 'pgrep', '-a', 'nixos-rebuild')}, then run this "
            "again"
        )
    proc.checked(rebuild, shlex.join(rebuild_argv))
    say_ok(f"built from {ref}")

    profile, booted = booted_generations()
    if profile == booted:
        say_ok("already running the built generation")
    else:
        # Derived before the VM stops, so a missing 1Password key leaves it running.
        passphrase()
        try:
            state.hypervisor().stop(held)
        except driver.StopFailed as failure:
            force = state.hypervisor().force_stop_command
            raise YoError(
                f"the box did not stop: {failure.reason}\nThe built generation is "
                "installed but not booted. It runs stage 2 (nixos-rebuild just ran in "
                f"it), so a hard power-off cuts no disk encryption: {force}\nThen "
                f"re-run {state.box_cmd('bootstrap')}: it boots the new generation, "
                "sees the two agree, and finishes."
            )
        # Not judged against free memory again: the box just gave its own back.
        converge(held, passphrase)
        record_encryption()
        profile, booted = booted_generations()
        if profile != booted:
            raise YoError(
                "the VM rebooted but is still not running the built generation\n"
                f"profile: {profile}\nbooted:  {booted}\nCheck df /boot in the VM — "
                "a half-failed bootloader install leaves the two disagreeing."
            )
        say_ok("rebooted into the built generation")

    if grows:
        disk_grow(held, size.disk_gib, passphrase, NO_SIZE)
    register_box(held)


def register_box(held: state.HeldBox) -> None:
    """The host side of a bootstrapped box: ssh config, pin, herdr and services."""
    include_present = sshconfig.ensure_ssh_config_include(refuse=False)
    guest.ensure_guest_known_hosts()
    herdr.register(held, include_present)
    sshx.require_agent_account()
    sshx.operator_master(take_over=True)
    aws.vm_services()


def cmd_disk_grow(args: argparse.Namespace) -> None:
    with state.box_lock(wait=True) as held, agent.PassphraseSource() as passphrase:
        disk_grow(held, args.size, passphrase, NO_SIZE)
        serve()


def disk_grow(
    held: state.HeldBox, wanted: int, passphrase: agent.PassphraseSource, size: Size
) -> None:
    """Grow the disk to `wanted` GiB and the encrypted root into it. `size` applies
    at the first start."""
    box = state.hypervisor()
    current = refuse_shrink(wanted)
    recorded = os.path.exists(state.in_instance(state.ENCRYPTED))
    if box.vm_status().state is VmState.OFF and not recorded:
        raise YoError(
            f"{state.box.name} is off and has no record of an encrypted root, so "
            "starting it could encrypt a plain root in place: run "
            f"{state.box_cmd('bootstrap')} to build it, or {state.yo_cmd('up')} if it "
            "is already built and encrypted"
        )
    bring_up(held, passphrase, size, "up")
    if root_fstype() != DISK_FSTYPE_LUKS:
        raise YoError(
            f"{LUKS_DEVICE} is not encrypted yet, so there is no mapping to grow — "
            f"run: {state.box_cmd('bootstrap')}"
        )
    before = guest.guest_root_usage()
    # Derived before the stop, so a missing 1Password key leaves the box running.
    key = passphrase()
    if wanted > current:
        box.stop(held)
        # The partition grows at the next boot (boot.growPartition).
        box.grow_disk(held, wanted)
        converge(held, passphrase)
    try:
        # systemd-growfs cannot resize a keyring-keyed LUKS2 mapping. Both commands
        # are no-ops at full size.
        sshx.on_box(
            OPERATOR,
            ["sudo", "cryptsetup", "resize", "--key-file", "-", LUKS_MAPPER],
            stdin=key,
            check=True,
        )
        sshx.on_box(
            OPERATOR, ["sudo", "resize2fs", f"/dev/mapper/{LUKS_MAPPER}"], check=True
        )
    except YoError as failed:
        # The disk has grown, so the same command finishes the root's growth.
        raise YoError(
            f"{failed.message}\nrun {state.box_cmd('disk-grow', str(wanted))} to "
            "finish",
            failed.code,
        )
    after = guest.guest_root_usage()
    ui.out(f"before: {before.human_line}")
    ui.out(f"after:  {after.human_line}")


def cmd_gc(args: argparse.Namespace) -> None:
    apply_flag = ["--apply"] if args.yes else []
    deep_flag = ["--deep"] if args.deep else []
    machine = sshx.on_box(
        OPERATOR, [HELPER, "gc-machine", *apply_flag], mux=True, stream=True
    )
    sshx.require_agent_account()
    user = sshx.on_box(
        AGENT, [HELPER, "gc-user", *apply_flag, *deep_flag], mux=True, stream=True
    )
    if machine.returncode != 0 or user.returncode != 0:
        raise YoError(None, code=1)


def not_answering(said: str) -> YoError:
    """The refusal of an attach to a box that did not answer or let us in."""
    return YoError(
        f"cannot reach {state.driver().ssh_address()} ({said}): the box may be stopped, "
        "may be waiting for its passphrase, or may not admit this device's login; for "
        f"the first two, run on the box's host: {state.box_cmd('up')}"
    )


def require_answering_box() -> None:
    """Refuse to attach unless a bootstrapped box's stage-2 sshd answers."""
    address = state.driver().ssh_address()
    sshd, said = read_banner(address)
    if sshd is not Sshd.BOX:
        raise not_answering(ui.shown(said))
    # A typo that names the box's host, or a box not bootstrapped.
    if STAGE2_SSH_BANNER_MARK not in said.split():
        raise YoError(
            f"{address} answers as an ssh server that is not a yolobox "
            f"({ui.shown(said)}); check the address"
        )


def cmd_attach(address: remote.Address, args: argparse.Namespace) -> None:
    """`yo up` on another host's box. It never starts, unlocks or resizes it."""
    with state.box_lock(wait=True) as held:
        known = remote.recorded_for(address)
        require_answering_box()
        agent.write_operator_pub(state.driver().op_sock())
        # A first attach keeps its name even when it fails; a re-attach replaces
        # a good record only once the new address has let us in.
        if known is None:
            remote.record(address)
        try:
            register_box(held)
        except sshx.Unreachable as lost:
            raise not_answering(ui.last_line(lost.said))
        remote.record(address)
