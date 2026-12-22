"""The Lima driver: the instance, its ssh port and its lifecycle on macOS."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import aws, driver, proc, state, ui
from .common import FACTS, SCRIPT_DIR
from .config import DEFAULT_INSTANCE, GIB, LOOPBACK, MAX_PORT
from .driver import (
    BrokenInstance,
    Listeners,
    LocalDriver,
    Removal,
    Size,
    SshAddress,
    SshFacts,
    VmState,
    VmStatus,
)
from .ui import YoError

# Where lima's hostagent listens on the Mac for the default instance.
SSH_LOCAL_PORT = FACTS["ssh_local_port"]
# lima/yolobox.yaml mirrors these guest TCP ports onto the host's 127.0.0.1. Root's
# login, the passphrase and the first host-key fetch check no host key, so the box's
# ssh port must lie outside: another box's listener could answer inside.
MIRRORED_TCP_PORTS = [1024, 49151]
MIN_SSH_LOCAL_PORT = MIRRORED_TCP_PORTS[1] + 1
LIMA_STOP_TIMEOUT = 300
# How long `limactl start` waits for ssh: a first boot encrypts the root first.
LIMA_START_TIMEOUT = "4h"
# Logs in as the operator and, in the initrd, as root.
LIMA_USER_KEY = ".lima/_config/user"
LIMA_STATES = {
    "Running": VmState.RUNNING,
    "Starting": VmState.RUNNING,
    "Installing": VmState.RUNNING,
    # Still holds the memory of the VM: a size can only apply once it is off.
    "Stopping": VmState.RUNNING,
    "Stopped": VmState.OFF,
}
BROKEN = "Broken"
# `lsof -F p` prints a pid line per process, then a line per descriptor.
LSOF_LINE_RE = re.compile(r"[pf][0-9]+")
# st_blocks counts these whatever the filesystem's block size (POSIX).
STAT_BLOCK_BYTES = 512


def limactl(*args: str) -> List[str]:
    # lima's info lines narrate every step yo narrates itself.
    return ["limactl", "--log-level=warn", *args]


def lima_records() -> Dict[str, dict]:
    """limactl's JSON record of every instance, by name."""
    records: Dict[str, dict] = {}
    listing = proc.run(limactl("list", "--json"), check=True).stdout
    for line in listing.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if not isinstance(record, dict):
            raise YoError(
                f"limactl list --json printed {line[:200]!r}, which is not a JSON object"
            )
        records[str(record.get("name"))] = record
    return records


def field(record: dict, kind: type, *keys: str) -> Any:
    """The value under `keys` of a record, which must be a `kind`, a number above 0."""
    value: Any = record
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    if type(value) is not kind or (kind is int and value <= 0):
        raise YoError(
            f"limactl list --json printed {'.'.join(keys)} as {value!r}, not a "
            f"usable {kind.__name__}, for the instance {record.get('name')!r}"
        )
    return value


def require_record() -> dict:
    record = lima_records().get(state.box.name)
    if record is None:
        raise YoError(state.not_created())
    return record


def lima_edit_command(expressions: Sequence[str]) -> str:
    """The pasteable chain that stops the box, edits it and starts it again."""
    argv = ["edit", "--tty=false", state.box.name, "--set", " | ".join(expressions)]
    edit = shlex.join(limactl(*argv))
    return f"{state.yo_cmd('down')} && {edit} && {state.yo_cmd('up')}"


def broken_reason(record: dict) -> str:
    """Why yo cannot drive a Broken instance: the way out, and lima's errors."""
    errors = "; ".join(map(str, record.get("errors") or []))
    said = f"Lima's errors: {ui.shown(errors)}" if errors else "Lima prints no reason"
    return (
        f"lima reports {state.box.name} as Broken, so nothing starts or stops it until "
        f"that is mended: `limactl list {state.box.name}` shows what lima says, and "
        f"{state.box.tilde_dir} holds its files. Do not delete it to make the message "
        f"go away: the disk is in there. {said}."
    )


class LimaDriver(LocalDriver):
    """macOS: one Lima instance per machine, run by the vz driver."""

    name = "lima"
    instances_dir = ".lima"
    op_path = "Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"
    keepalive_name = "host agent"
    login_fix = f"lima's key, ~/{LIMA_USER_KEY}, unchanged since the box was created"

    @property
    def force_stop_command(self) -> str:
        return f"limactl stop --force {state.box.name}"

    @property
    def where_to_look(self) -> str:
        directory = state.box.tilde_dir
        return (
            "`limactl list` shows its state, lima's hostagent log says why "
            f"({directory}/ha.stderr.log) and the guest's console shows how far it got "
            f"({directory}/serialv.log); then run this command again"
        )

    def require_tool(self) -> None:
        super().require_tool()
        proc.require_tool("limactl", "brew install lima")

    def ssh_address(self) -> SshAddress:
        return SshAddress(LOOPBACK, self.ssh_port())

    def ssh_facts(self) -> SshFacts:
        key = os.path.join(state.home(), LIMA_USER_KEY)
        return SshFacts(self.ssh_address(), self.operator(), key, "none")

    def ssh_port(self) -> int:
        """Where lima's hostagent listens on the Mac for this instance's sshd."""
        if state.box.name == DEFAULT_INSTANCE:
            return SSH_LOCAL_PORT
        record = require_record()
        if record.get("status") == BROKEN:
            raise BrokenInstance(broken_reason(record))
        port = field(record, dict, "config", "ssh").get("localPort")
        if type(port) is not int or not 0 < port <= MAX_PORT:
            raise YoError(
                f"{state.box.name} has ssh.localPort {port!r}, which is not a fixed "
                "port, and yo must know it before the first start — "
                + state.recreate_chain()
            )
        if port < MIN_SSH_LOCAL_PORT:
            raise YoError(
                f"{state.box.name} has ssh.localPort {port}, which another box's "
                "listener can claim: lima mirrors every guest TCP port up to "
                f"{MIRRORED_TCP_PORTS[1]} onto the host's 127.0.0.1, and yo logs in as "
                "root and sends the disk passphrase on this port without checking a "
                f"host key. Move it to a free port in {MIN_SSH_LOCAL_PORT}-{MAX_PORT} "
                "while it is stopped:\n"
                f"    {lima_edit_command(['.ssh.localPort=<PORT>'])}\n"
                "or, because a new box picks its port itself, " + state.recreate_chain()
            )
        return port

    def keepalive_pid(self) -> Optional[int]:
        record = lima_records().get(state.box.name, {})
        return aws.checked_pid(record.get("hostAgentPID"))

    def vm_status(self) -> Optional[VmStatus]:
        record = lima_records().get(state.box.name)
        if record is None:
            return None
        word = field(record, str, "status")
        if word == BROKEN:
            return VmStatus(VmState.OTHER, word, broken_reason(record))
        if word not in LIMA_STATES:
            return self.undrivable(word)
        return VmStatus(LIMA_STATES[word], word)

    def check_start(self, size: Size, exists: bool) -> None:
        """An ssh port lima would mirror, and more memory than the Mac has: macOS has
        no reliable figure of the memory that is free."""
        if size.memory_gib is not None:
            said = proc.run(["sysctl", "-n", "hw.memsize"], check=True).stdout.strip()
            if not proc.is_ascii_number(said):
                raise YoError(
                    f"sysctl -n hw.memsize printed {said!r}, not a number of bytes"
                )
            most = int(said) // GIB
            if size.memory_gib > most:
                raise YoError(
                    f"--memory {size.memory_gib} is more than this Mac has: ask for at "
                    f"most --memory {most}"
                )
        if exists:
            self.ssh_port()

    def disk_bytes(self) -> int:
        return field(require_record(), int, "disk")

    def listeners(self, port: int) -> Listeners:
        argv = ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"]
        hostagent = f"pid {self.keepalive_pid()}"
        listed = proc.run([*argv, "-Fp"])
        # lsof says "nothing listens" with exit 1 and both streams empty.
        if listed.returncode == 1 and not (listed.stdout + listed.stderr).strip():
            return Listeners([], hostagent, shlex.join(argv))
        lines = proc.checked(listed, shlex.join(argv)).stdout.splitlines()
        owners = [f"pid {line[1:]}" for line in lines if line.startswith("p")]
        if not owners or not all(map(LSOF_LINE_RE.fullmatch, lines)):
            raise YoError(
                f"`{shlex.join(argv)} -Fp` printed no listener's pid but "
                f"'{ui.shown(listed.stdout.strip())}'"
            )
        return Listeners(owners, hostagent, shlex.join(argv))

    def ssh_port_flags(self) -> List[str]:
        """A new named instance gets the lowest free port above the mirrored range."""
        if state.box.name == DEFAULT_INSTANCE:
            return []
        # An instance of the user's own has port 0 until lima picks one at its start.
        records = lima_records().values()
        taken = [
            field(record, dict, "config", "ssh").get("localPort") for record in records
        ]
        window = range(MIN_SSH_LOCAL_PORT, MAX_PORT + 1)
        port = driver.lowest_free_port(window, [SSH_LOCAL_PORT, *taken])
        return ["--set", f".ssh.localPort={port}"]

    def create(self, held: state.HeldBox, size: Size) -> None:
        # Locked until `limactl create` has written the port into the record.
        with self.port_lock():
            argv = ["--tty=false", "--name", state.box.name, *self.ssh_port_flags()]
            yaml = str(SCRIPT_DIR / "lima" / "yolobox.yaml")
            proc.show(limactl("create", *argv, *size.flags(), yaml), check=True)

    def forward_port(self, guest_port: int) -> int:
        first, last = MIRRORED_TCP_PORTS
        raise YoError(
            f"lima already mirrors the guest's TCP ports {first}-{last} onto the "
            "host's 127.0.0.1; yo port is for Linux hosts",
            code=FACTS["usage_exit"],
        )

    def refuse_unsafe_settings(self, record: dict) -> None:
        """Refuse mounts, which expose the host, and vsock ssh, which locks out."""
        config = field(record, dict, "config")
        ssh = field(record, dict, "config", "ssh")
        problems: List[Tuple[str, str]] = []
        if config.get("mounts") not in (None, []):
            problems.append(("mounts host directories into the VM", ".mounts = []"))
        if ssh.get("overVsock") is not False:
            why = (
                "lets lima ssh over vsock, where the initrd cannot answer and the "
                "operator is locked out"
            )
            problems.append((why, ".ssh.overVsock = false"))
        if problems:
            whys, edits = zip(*problems)
            raise YoError(
                f"instance {state.box.name} {'; '.join(whys)}. Fix it while it is "
                f"stopped: {lima_edit_command(edits)}"
            )

    def start(self, held: state.HeldBox, size: Size) -> subprocess.Popen:
        self.refuse_unsafe_settings(require_record())
        resize = size._replace(disk_gib=None)
        if resize.asked:
            self.edit_instance(resize.flags())
        record = require_record()
        image = self.disk_image()
        self.say_start(
            field(record, int, "memory"),
            field(record, int, "cpus"),
            image[1] if image else 0,  # lima makes the file at the first start
            field(record, int, "disk"),
        )
        # It blocks until lima's own ssh works, which needs the disk unlocked, so the
        # caller's converge runs beside it and reaps it.
        argv = ["--tty=false", "--timeout", LIMA_START_TIMEOUT, state.box.name]
        return proc.spawn(limactl("start", *argv))

    def stop(self, held: state.HeldBox) -> None:
        reboot = state.yo_cmd("ssh", "sudo", "systemctl", "reboot")
        self.limactl_stop(
            [],
            f"If {state.yo_cmd('ssh', 'true')} succeeds (exits 0 and prints nothing), "
            f"the box is past its initrd: recover with {reboot}, then kill -9 any "
            f"leftover 'limactl hostagent' for {state.box.name}, then "
            f"{state.yo_cmd('up')}. If it fails in any way, the box may be in its "
            f"initrd, encrypting its disk: run {state.yo_cmd('status')}, and do not "
            "kill the hostagent",
        )

    def force_stop(self, held: state.HeldBox) -> None:
        self.limactl_stop(
            ["--force"],
            f"Recover with: kill -9 any 'limactl hostagent' for {state.box.name} (that "
            "also ends the VM) and any child it left spinning, then "
            + state.yo_cmd("up"),
        )

    def limactl_stop(self, flags: List[str], recovery: str) -> None:
        argv = limactl("stop", *flags, state.box.name)
        try:
            proc.show(argv, timeout=LIMA_STOP_TIMEOUT, check=True)
        except YoError as failure:
            hangs = "limactl stop hangs on the vz driver sometimes."
            raise driver.StopFailed(failure.message, f"{hangs} {recovery}")

    def removals(self) -> List[Removal]:
        if not self.exists():
            return []

        def delete(held: state.HeldBox) -> None:
            proc.show(limactl("delete", "--force", state.box.name), check=True)

        what = (
            f"delete the Lima instance {state.box.name} and {state.box.tilde_dir}, "
            "powering it off first if it runs"
        )
        return [Removal(what, delete)]

    def status_argv(self) -> List[str]:
        return limactl("list", state.box.name)

    def disk_image(self) -> Optional[Tuple[str, int]]:
        path = state.in_instance("disk")
        try:
            return state.tilde(path), os.stat(path).st_blocks * STAT_BLOCK_BYTES
        except FileNotFoundError:
            return None
        except OSError as failure:
            raise YoError(f"cannot stat {path}: {ui.os_error_reason(failure)}")

    def edit_instance(self, flags: Sequence[str]) -> None:
        # lima leaves a rejected edit in the directory it runs in.
        argv = limactl("edit", "--tty=false", state.box.name, *flags)
        proc.show(argv, cwd=state.instance_dir(), check=True)

    def resize_disk(self, gib: int) -> None:
        self.edit_instance(["--disk", str(gib)])


LIMA = LimaDriver()
