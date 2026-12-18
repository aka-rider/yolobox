"""Bringing the VM up, bootstrap, gc and disk growth."""

from __future__ import annotations

import argparse
import shlex
from typing import List, NamedTuple, Optional, Tuple

from . import (
    agent,
    aws,
    common,
    forwards,
    guest,
    proc,
    release,
    remote,
    sshconfig,
    sshx,
    state,
    ui,
    unlock,
)
from .config import LUKS_DEVICE, LUKS_MAPPER
from .driver import NO_SIZE, NewBox, Removal, Size, StopRefused, VmState, VmStatus
from .sshx import AGENT, OPERATOR
from .ui import Report, YoError
from .unlock import BootStage, Endpoint


# The fullest the root may be for the first boot to encrypt it in place.
IN_PLACE_MAX_USED_PERCENT = 90

DISK_FSTYPE_PLAIN = "ext4"
DISK_FSTYPE_LUKS = "crypto_LUKS"


def preflight(
    size: Size, judge_memory: bool, command: str
) -> Tuple[Optional[VmStatus], Optional[NewBox]]:
    """The size flags and the host, judged before the box or the host is
    touched: no creation, resize, start or 1Password prompt is spent on a box
    that was going to be refused. Returns the box's status and the size a
    creation gets: exactly one of the two is None. `judge_memory` says whether
    a start of a box that is off is judged against the host's free memory, at
    the memory it starts with; `command` is the one a refusal tells to run again."""
    driver = state.hypervisor()
    status = driver.vm_status()
    if status is None:
        refuse(driver.creation_refusal(size))
        refuse_start()
        # The default CPU count is decided here, so a host that cannot give one
        # is refused before the passphrase and both drivers create the same box.
        new_box = size.for_creation()
        refuse(driver.memory_refusal(size, exists=False))
        return status, new_box
    if size.asked and status.state is not VmState.OFF:
        raise YoError(started_box_refusal(status, size, command))
    if size.resizes:
        refuse(driver.resize_refusal(size))
    if status.state is not VmState.RUNNING:
        refuse_start()
    if status.state is VmState.OFF and judge_memory:
        refuse(driver.memory_refusal(size, exists=True))
    return status, None


def refuse(refusal: Optional[str]) -> None:
    if refusal is not None:
        raise YoError(refusal)


def refuse_start() -> None:
    refuse(state.hypervisor().start_refusal())


def started_box_refusal(status: VmStatus, size: Size, command: str) -> str:
    """The refusal of a size flag on a box that is not off: a definition applies
    only to a box that starts, and `yo up` restarts nothing. One place builds the
    remedy, which names the command refused and, from the driver's own refusal
    of `yo down` for the state, the way out: `yo down` itself only when it can
    stop the box from there, never a command that would loop."""
    again = state.box_cmd(command, *size.flags())
    stuck = state.hypervisor().stop_refusal(status.word)
    way = (
        "stop it and start it at that size: %s && %s" % (state.box_cmd("down"), again)
        if stuck is None
        else "%s. Once it is stopped, start it at that size: %s" % (stuck, again)
    )
    return "%s is %s, so %s cannot apply to it; %s" % (
        state.box.name,
        status.word,
        " ".join(size.flags()),
        way,
    )


def vm_up(
    held: state.HeldBox,
    run_services: bool = True,
    passphrase: Optional[agent.PassphraseSource] = None,
    size: Size = NO_SIZE,
    command: str = "up",
) -> agent.PassphraseSource:
    """Bring the box up, unlocked, under the caller's box lock, at the size
    asked and judged against the host's free memory at it; the passphrase
    source it used, which derives only when an initrd asks (a plaintext seed
    boots without 1Password). `command` is the one a refusal names."""
    return bring_up(held, run_services, passphrase, size, command, judge_memory=True)


def vm_restart(
    held: state.HeldBox,
    passphrase: agent.PassphraseSource,
    run_services: bool = True,
) -> agent.PassphraseSource:
    """Bring up again a box that this command stopped after it ran at its size:
    bootstrap's reboot, disk-grow's restart. It carries no size and is not judged
    against the host's free memory, since the box held that memory a moment ago."""
    return bring_up(held, run_services, passphrase, NO_SIZE, "up", judge_memory=False)


def bring_up(
    held: state.HeldBox,
    run_services: bool,
    passphrase: Optional[agent.PassphraseSource],
    size: Size,
    command: str,
    judge_memory: bool,
) -> agent.PassphraseSource:
    passphrase = passphrase or agent.PassphraseSource()
    power_up(held, passphrase, size, judge_memory, command)
    sshconfig.write_ssh_config()
    guest.ensure_guest_known_hosts()
    if run_services:
        # The seed image is up and waits for its bootstrap, so that is said
        # and nothing is served; a bootstrapped box must serve the agent.
        if sshx.operator_master(take_over=True):
            problem = sshx.broken_agent_login()
            if problem is not None:
                raise YoError(problem)
            forwards.vm_services()
        else:
            ui.err("yo: %s" % sshx.not_bootstrapped_message())
    return passphrase


def power_up(
    held: state.HeldBox,
    passphrase: agent.PassphraseSource,
    size: Size,
    judge_memory: bool,
    command: str,
) -> None:
    """Create, start (resized, when the box is off and asked) and unlock the box
    as it needs, judged from what it is now, under the box lock; every check
    that can refuse runs before the first step that changes the box."""
    status, new_box = preflight(size, judge_memory, command)
    if new_box is not None:
        state.hypervisor().create(held, new_box)
        state.hypervisor().start(held, passphrase)
    elif status.state is not VmState.RUNNING:
        # A box that exists may be encrypted, and its initrd asks for the
        # passphrase only after the start: a 1Password that cannot give the
        # key is refused while the box is still off.
        passphrase.require_key()
        # The memory and CPUs asked are part of this start: one definition
        # (libvirt) or one edit (Lima), made just before the box starts.
        state.hypervisor().start(held, passphrase, size)
    else:
        stage = unlock.boot_stage(held)
        if stage.kind is BootStage.UNKNOWN:
            raise YoError(unlock.unknown_stage_message(stage))
        if stage.kind is BootStage.NONE:
            raise YoError(
                "%s is Running but yo cannot reach it on %s%s — %s"
                % (
                    state.box.name,
                    state.driver().ssh_facts().address.hostport,
                    unlock.stage_said(stage),
                    state.hint(state.hypervisor().vm_hints.where_to_look),
                )
            )
        if stage.kind is BootStage.INITRD:
            unlock.unlock_disk(held, passphrase)
            unlock.wait_for_operator()


def luks_device_fstype() -> str:
    """DISK_FSTYPE_LUKS or DISK_FSTYPE_PLAIN, as lsblk names the root device;
    any other answer is an error that shows it."""
    # -d: the device alone. Without it lsblk lists the mapped child too, and on
    # the live box it printed the child's ext4 before the device's crypto_LUKS.
    fstype = sshx.guest_out(["lsblk", "-dno", "FSTYPE", LUKS_DEVICE]).strip()
    if fstype not in (DISK_FSTYPE_LUKS, DISK_FSTYPE_PLAIN):
        raise YoError(
            state.not_up_hint(
                "lsblk names the type of %s '%s', neither %s nor %s"
                % (LUKS_DEVICE, ui.shown(fstype), DISK_FSTYPE_LUKS, DISK_FSTYPE_PLAIN)
            )
        )
    return fstype


def guest_generations() -> Tuple[str, str]:
    # Not through yolobox-guest: bootstrap reads this on a fresh nixos-lima image,
    # which has no helper yet. The same pair as the helper's generations().
    lines = sshx.guest_out(
        [
            "sh",
            "-c",
            "readlink -f /nix/var/nix/profiles/system && readlink -f /run/current-system",
        ]
    ).splitlines()
    return (lines[0] if lines else ""), (lines[1] if len(lines) > 1 else "")


def booted_generations(report: Report) -> Tuple[str, str]:
    """The (profile, booted) generations, or an abort when the booted one is unreadable."""
    profile, booted = guest_generations()
    if not booted:
        raise report.abort(
            state.not_up_hint("cannot read the VM's generations", parenthesized=True)
        )
    return profile, booted


def in_place_encryption_warning() -> str:
    return (
        "yo: the next boot encrypts %s in place. The box is unusable until it finishes "
        "(this can take many minutes on a large disk), "
        "and the first minutes, an offline filesystem shrink, must not be interrupted: "
        'do not stop the VM or the host until %s reports "unlocked". '
        "%s first shrinks the work."
        % (LUKS_DEVICE, state.box_cmd("up"), state.yo_cmd("gc", "--deep", "--yes"))
    )


def asked_size(args: argparse.Namespace) -> Size:
    """The size the --memory, --disk and --cpus of `yo up` or `yo bootstrap` ask for."""
    return Size(args.memory, args.disk, args.cpus)


class DiskGrowth(NamedTuple):
    """The disk a box that exists is asked to have, and the one it has, in GiB."""

    wanted: int
    current: int


def existing_disk_growth(wanted: int) -> DiskGrowth:
    """The growth of the disk of the box that exists to `wanted` GiB, read once,
    before anything is spent on the box: a smaller disk is refused here."""
    current = state.hypervisor().disk_gib()
    refuse_shrink(wanted, current)
    return DiskGrowth(wanted, current)


def disk_growth(wanted: Optional[int]) -> Optional[DiskGrowth]:
    """The growth a --disk asks of a box that exists, None for no --disk and for
    a box that does not exist, which is created at the disk. The disk the box has
    is a growth too: it runs the root's growth again, which a run that failed
    after the volume grew needs."""
    if wanted is None or state.hypervisor().vm_status() is None:
        return None
    return existing_disk_growth(wanted)


@agent.clearing_passphrases
def cmd_up(args: argparse.Namespace) -> None:
    with state.box_lock(wait=True) as held:
        size = asked_size(args)
        growth = disk_growth(size.disk_gib)
        if growth is None:
            vm_up(held, size=size)
        else:
            grow_disk(held, growth, size)
    say_forwarded_agent_served()


def say_forwarded_agent_served() -> None:
    """The end of a command that unlocked the box: a host without 1Password
    unlocked it with the agent forwarded to its ssh session, and declares no
    1Password forward from this host."""
    if not state.driver().forwards_op():
        ui.err(
            "yo: this host has no 1Password: the agent forwarded to this ssh "
            "session (%s) unlocked the box and logged in, and no 1Password "
            "forward is declared from this host" % state.driver().op_sock()
        )


def initrd_down_refusal(initrd: unlock.InitrdEndpoint) -> str:
    """`yo down` on a box in its initrd with no passphrase ask pending: the seed's
    first boot may be encrypting the disk, and a power cut there destroys it."""
    return (
        "%s is in its initrd and nothing there is waiting for the passphrase, so it "
        "may be encrypting its disk in place; not stopping it. Finish the boot with "
        "%s, then %s. To look inside: %s\n"
        "If you know nothing is encrypting (the box was bootstrapped before this "
        "boot), power it off with: %s"
        % (
            state.box.name,
            state.box_cmd("up"),
            state.box_cmd("down"),
            unlock.initrd_root_ssh_command("journalctl -b", initrd),
            state.hint(state.hypervisor().vm_hints.force_stop_command),
        )
    )


def box_busy_refusal(consequence: str, rerun: str) -> YoError:
    """The refusal of a command that needs the box lock while a yo holds it."""
    return YoError(
        "another yo is acting on %s (%s holds its lock). %s Wait for that command "
        "to finish, then run %s again"
        % (state.box.name, state.box_lock_holders(), consequence, rerun)
    )


def cmd_down(args: argparse.Namespace) -> None:
    try:
        with state.box_lock(wait=False) as held:
            stop_box(held)
    except common.LockBusy:
        raise box_busy_refusal(
            "Not stopping it: an up's answer may start the in-place encryption.",
            state.box_cmd("down"),
        )


def stop_box(held: state.HeldBox) -> None:
    """`yo down` under the box lock, judged from the stage read under it."""
    stage = unlock.boot_stage(held)
    if stage.kind is BootStage.UNKNOWN:
        # Maybe an initrd, which ignores a shutdown request and may be encrypting
        # the disk, so neither stop is safe. On libvirt a dead or locked
        # 1Password is the usual cause.
        raise YoError("not stopping it: %s" % unlock.unknown_stage_message(stage))
    if stage.kind is not BootStage.INITRD:
        state.hypervisor().stop(held)
        return
    # A box parked in its initrd has no ACPI handler, so a polite shutdown would
    # only wait out the stop timeout, and a forced one is safe only while nothing
    # is writing: the first boot's in-place encryption runs in this same initrd.
    # So it is powered off only when proved idle, and otherwise left alone: a
    # polite stop would hang, and a force would be a power cut mid-encryption.
    # The caller's lock spans the probe and the power-off, so no yo can answer
    # the passphrase prompt between the proof and the kill.
    gate = unlock.require_initrd(held)
    if not unlock.initrd_ask_pending(gate):
        raise YoError(initrd_down_refusal(gate))
    ui.out(
        "%s is waiting in its initrd for the passphrase, which cannot shut down; "
        "powering it off" % state.box.name
    )
    state.hypervisor().force_stop(held)


def destruction_steps() -> List[Removal]:
    """Every piece of this machine that exists now, in the order to remove it.
    Both ssh masters close first, since their sockets live in the instance
    directory, and the broker goes before the master it watches: one that ends
    with its box's keepalive process unlinks its sockets while that directory
    is being deleted."""
    steps = (
        sshx.master_removals(AGENT)
        + aws.broker_removals()
        + sshx.master_removals(OPERATOR)
        + state.driver().removals()
    )
    herdr = forwards.herdr_binary()
    if herdr is not None:
        steps += forwards.herdr_machine_removals(herdr)
    return steps


def cmd_destroy(args: argparse.Namespace) -> None:
    if not args.yes:
        list_destruction()
        return
    # The lock comes before the list: a yo up can create or start the box, and a
    # list made earlier would leave pieces behind or a box running at its
    # undefine. The listing alone changes nothing, so it takes no lock.
    try:
        with state.box_lock(wait=False) as held:
            destroy(held)
            state.remove_box_lock(held)
    except common.LockBusy:
        raise box_busy_refusal("Not destroying it.", state.yo_cmd("destroy", "--yes"))


def list_destruction() -> None:
    steps = destruction_steps()
    if not steps:
        ui.out("%s has nothing to destroy" % state.box.name)
        return
    ui.out("Destroying %s would:" % state.box.name)
    for step in steps:
        ui.out("  - %s" % step.what)
    ui.out(
        "%s Run %s to do it."
        % (
            state.hint(state.driver().hints.destroy_effect),
            state.yo_cmd("destroy", "--yes"),
        )
    )


def destroy(held: state.HeldBox) -> None:
    steps = destruction_steps()
    if not steps:
        ui.out("%s has nothing to destroy" % state.box.name)
    for step in steps:
        ui.out(step.what)
        step.remove(held)


@agent.clearing_passphrases
def cmd_bootstrap(args: argparse.Namespace) -> None:
    # Under the box lock from the first read to the last step: a `yo down`
    # must not stop the box mid-rebuild or between its stop and its start.
    with state.box_lock(wait=True) as held:
        bootstrap(held, args)
    say_forwarded_agent_served()


def bootstrap(held: state.HeldBox, args: argparse.Namespace) -> None:
    report = Report()
    ref = args.version if args.version is not None else release.flake_ref(None)

    size = asked_size(args)
    # Read before the box is created or resized: a box that exists and is asked
    # for a disk grows it once its root is encrypted, below.
    growth = disk_growth(size.disk_gib)
    passphrase = vm_up(held, run_services=False, size=size, command="bootstrap")
    report.ok("VM up")

    if luks_device_fstype() == DISK_FSTYPE_PLAIN:
        usage = guest.guest_root_usage()
        total, used = usage.total_kib, usage.used_kib
        if used * 100 > total * IN_PLACE_MAX_USED_PERCENT:
            raise YoError(
                "%s's root is %d%% full, over the %d%% the in-place encryption allows "
                "— reclaim first: %s"
                % (
                    state.box.name,
                    used * 100 // total,
                    IN_PLACE_MAX_USED_PERCENT,
                    state.yo_cmd("gc", "--deep", "--yes"),
                )
            )
        ui.err(in_place_encryption_warning())

    # Resolved in the box first, so a branch that did not move, or one nix
    # would have served from an old fetch, shows before the build; then that
    # very commit is built, whatever the branch does meanwhile.
    source = release.locked_rev(ref)
    report.ok("building %s at %s (%s)" % (ref, source.rev, source.nar_hash))
    pinned = release.pinned_ref(ref, source)
    rebuild_argv = release.nixos_rebuild_argv("boot", release.host_user(), pinned)
    # Streamed, so every line nix prints shows behind the guest prefix like a gc
    # tier's; the session has no tty either way, and the exit code is read as is.
    rebuild = sshx.ssh_run(OPERATOR, rebuild_argv, mux=True, filtered=True)
    if rebuild.returncode == release.REBUILD_BUSY_EXIT:
        raise YoError(release.rebuild_busy_message())
    proc.checked(rebuild, shlex.join(rebuild_argv))
    report.ok("built from %s" % ref)

    profile, booted = booted_generations(report)
    if profile == booted:
        report.ok("already running the built generation")
    else:
        # Derived before the VM stops, so a missing 1Password key leaves the box
        # running; the reboot's initrd asks for it to encrypt the plain root.
        passphrase()

        def stop_aborted(detail: str) -> YoError:
            # The box just ran nixos-rebuild, so it is in stage 2: say what
            # happened, then this context's recovery, never `yo down`'s
            # "do not force" advice beside a force that is safe here.
            return report.abort(
                "the box did not stop: %s" % detail,
                "The built generation is installed but not booted; the herdr machine",
                "and the 1Password/AWS forwards did not run.",
                "It runs stage 2 (nixos-rebuild just ran in it), so a hard power-off",
                "cuts no disk encryption: %s"
                % state.hint(state.hypervisor().vm_hints.force_stop_command),
                "Then re-run %s: it boots the new generation, sees the two agree, "
                "and finishes." % state.box_cmd("bootstrap"),
            )

        try:
            state.hypervisor().stop(held)
        except StopRefused as e:
            raise stop_aborted(e.reason)
        except YoError as e:
            raise stop_aborted(e.message)
        vm_restart(held, passphrase, run_services=False)
        profile, booted = booted_generations(report)
        if profile != booted:
            raise report.abort(
                "the VM rebooted but is still not running the built generation",
                "profile: %s" % profile,
                "booted:  %s" % booted,
                "Check df /boot in the VM — a half-failed bootloader install leaves the two",
                "generations disagreeing.",
            )
        report.ok("rebooted into the built generation")

    if growth is not None:
        # After the encrypting reboot, since only an encrypted root can grow,
        # and with the passphrase this command already derived. The services
        # come last, as they do without a disk.
        grow_disk(held, growth, passphrase=passphrase, run_services=False)

    register_box(held)


def register_box(held: state.HeldBox) -> List[str]:
    """The host side of a box that is up and bootstrapped, which `yo bootstrap`
    ends with and `yo up` on a box of another host is: its ssh config and pin,
    its herdr machine, then its master, forwards and services. The pin's lines."""
    include_present = sshconfig.ensure_ssh_config_include(refuse=False)
    pin = guest.ensure_guest_known_hosts()
    forwards.ensure_herdr_machine(held, include_present)

    sshx.require_agent_account()
    sshx.operator_master(take_over=True)
    forwards.vm_services()
    return pin


def require_answering_box() -> None:
    """Refuse the attach to a box of another host before anything changes, unless
    a yolobox's sshd answers at its address: the banner says, as it does before
    every login yo makes. A box on another host is always bootstrapped, and
    only a bootstrapped box's sshd carries the stage-2 mark, to every client."""
    facts = state.driver().ssh_facts()
    banner = unlock.endpoint_kind(facts.address)
    if banner.kind is Endpoint.STAGE2:
        return
    if banner.kind is Endpoint.UNMARKED:
        raise remote.not_a_box(facts, ui.shown(banner.said))
    if banner.kind is Endpoint.INITRD:
        raise remote.not_answering(facts, "its initrd answers")
    raise remote.not_answering(facts, ui.shown(banner.said))


def cmd_attach(address: remote.Address, args: argparse.Namespace) -> None:
    """`yo up` on a box another host runs: this device attaches to it. It never
    starts, unlocks or resizes the box, which only its host does. A box this
    device did not know stays unknown when its attach fails, whatever the
    error: the removals of `yo destroy` undo what the attach wrote. An
    interrupt undoes nothing, and the same `yo up` finishes the attach. The
    first attach pins the host key on first use, so it says each key's
    fingerprint for the operator to compare with the box's own."""
    with state.box_lock(wait=True) as held:
        first = remote.recorded_for(address) is None
        require_answering_box()
        try:
            pin = attach(held, address)
            notices = guest.fingerprint_notices(pin) if first else []
        except Exception as refused:
            if first:
                undo_first_attach(held, refused)
            raise
    for notice in notices:
        ui.err(notice)


def attach(held: state.HeldBox, address: remote.Address) -> List[str]:
    """The box answered: take the operator's key from the agent, record the box
    under its name, and register it as the end of `yo bootstrap` does. The
    lines of the host key pin."""
    agent.write_operator_pub(state.driver().op_sock())
    remote.record(address)
    try:
        return register_box(held)
    except sshx.Unreachable as lost:
        raise remote.not_answering(state.driver().ssh_facts(), ui.last_line(lost.said))


def undo_first_attach(held: state.HeldBox, refused: Exception) -> None:
    """Remove what a refused first attach wrote. An undo that fails is no
    reason to hide the refusal: the error names both."""
    try:
        destroy(held)
    except YoError as stuck:
        raise YoError(
            "%s; and undoing the attach failed: %s" % (refused, stuck.message)
        ) from refused


def cmd_gc(args: argparse.Namespace) -> None:
    apply_flag = ["--apply"] if args.yes else []
    deep_flag = ["--deep"] if args.deep else []
    failed = False

    machine = guest.guest_helper(
        OPERATOR, "gc-machine", apply_flag, mux=True, stream=True
    )
    failed = failed or machine.returncode != 0

    sshx.require_agent_account()
    user = guest.guest_helper(
        AGENT, "gc-user", apply_flag + deep_flag, mux=True, stream=True
    )
    failed = failed or user.returncode != 0

    if failed:
        raise YoError(None, code=1)


def require_encrypted_root() -> None:
    """Only a bootstrapped box grows: the seed image has no mapping to grow."""
    if luks_device_fstype() != DISK_FSTYPE_LUKS:
        raise YoError(
            "%s is not encrypted yet, so there is no mapping to grow — run: %s"
            % (LUKS_DEVICE, state.box_cmd("bootstrap"))
        )


def grow_mapping_and_filesystem(passphrase: agent.Passphrase) -> None:
    """Grow the LUKS mapping and the filesystem to the partition; both are
    no-ops at full size, so a grow that failed halfway is run again as is."""
    # systemd-growfs cannot resize a keyring-keyed LUKS2 mapping, so the
    # mapping and then the filesystem are grown here, with the passphrase.
    sshx.ssh_run(
        OPERATOR,
        ["sudo", "cryptsetup", "resize", "--key-file", "-", LUKS_MAPPER],
        stdin=passphrase,
        check=True,
    )
    sshx.ssh_run(
        OPERATOR, ["sudo", "resize2fs", "/dev/mapper/%s" % LUKS_MAPPER], check=True
    )


def refuse_shrink(wanted: int, current: int) -> None:
    if wanted < current:
        raise YoError(
            "%s's disk is already %dGiB and %s can only grow it — ask for at least %d"
            % (state.box.name, current, state.driver().name, current)
        )


@agent.clearing_passphrases
def cmd_disk_grow(args: argparse.Namespace) -> None:
    # Under the box lock from the size read to the resize: a `yo down` must not
    # stop the box mid-resize, and no other yo may grow it meanwhile.
    with state.box_lock(wait=True) as held:
        grow_disk(held, existing_disk_growth(args.size))


def grow_disk(
    held: state.HeldBox,
    growth: DiskGrowth,
    size: Size = NO_SIZE,
    passphrase: Optional[agent.PassphraseSource] = None,
    run_services: bool = True,
) -> None:
    """Grow the box's disk, and the encrypted root into it: the one path of
    `yo disk-grow`, of `yo up --disk` and of a bootstrap asked for a disk. `size`
    is the memory and CPUs asked besides, applied by the box's first start; a
    disk to grow takes a stop and a second start, and `passphrase`, one source
    for both boots, derives once. At the disk the box has there is no stop, and
    the root's growth, which is a no-op at full size, runs again as it is."""
    grows = growth.wanted != growth.current
    # The box up first, at the size asked and judged at it: the reads below need
    # its guest. A box that has no encrypted root is refused right after, having
    # only been started. The services wait for the last start.
    passphrase = vm_up(
        held,
        run_services=run_services and not grows,
        passphrase=passphrase,
        size=size,
    )
    require_encrypted_root()
    before = guest.guest_root_usage()
    # Derived before the stop, so a missing 1Password key leaves the box running.
    key = passphrase()
    if grows:
        state.hypervisor().stop(held)
        # The partition grows at the next boot (boot.growPartition).
        state.hypervisor().grow_disk(held, growth.wanted)
        vm_restart(held, passphrase, run_services=run_services)
    try:
        grow_mapping_and_filesystem(key)
    except YoError as failed:
        # The disk has grown, so what is left is the root's growth, which the
        # same command runs again as it is.
        raise YoError(
            "%s\nrun %s to finish"
            % (failed.message, state.box_cmd("disk-grow", str(growth.wanted))),
            failed.code,
        )
    after = guest.guest_root_usage()
    ui.out("before: %s" % before.human_line)
    ui.out("after:  %s" % after.human_line)
