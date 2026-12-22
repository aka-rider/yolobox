"""The libvirt driver: the domain and its storage, on Linux."""

from __future__ import annotations

import functools
import hashlib
import os
import re
import string
import subprocess
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from typing import BinaryIO, Dict, Iterator, List, NamedTuple, Optional, Tuple

from . import agent, aws, config, driver, libvirt_host, proc, sshconfig, sshx, state, ui
from .common import FACTS, SCRIPT_DIR
from .config import FILE_MODE_PRIVATE, GIB, KIB, LOOPBACK, MIN_MEMORY_GIB
from .driver import Listeners, LocalDriver, Removal, Size, SshAddress, VmState, VmStatus
from .libvirt_host import LIBVIRT_POOL, LIBVIRT_URI, virsh
from .sshx import OPERATOR
from .ui import YoError

# A new box's memory and disk without --memory or --disk.
LIBVIRT_MEMORY_GIB = 16
LIBVIRT_DISK_GIB = 100
# Left to the host: a domain has no balloon, so qemu grows to all of its memory.
HOST_MEMORY_RESERVE_GIB = 4
LIBVIRT_STOP_TIMEOUT = 300
STOP_POLL_SECONDS = 2
# virsh domstate words. "blocked" is a running guest idling on I/O.
STATE_OFF = "shut off"
RUNNING_STATES = ("running", "blocked", "in shutdown")
# `virsh start` when another passt domain's start recomputed PASST_DIR's ACL mask.
PASST_BIND_DENIED = "Failed to bind UNIX domain socket"
# The port inside the guest the domain's one portForward reaches.
GUEST_SSH_PORT = str(FACTS["guest_ssh_port"])
SEED_NAME = "nixos-lima-v0.2.2-x86_64.qcow2"
SEED_URL = (
    "https://github.com/nixos-lima/nixos-lima/releases/download/v0.2.2/" + SEED_NAME
)
SEED_SHA512 = (
    "cdf15475c6f799d3a355da50147fa81316e43e159b1b2e76eb21046f9fe8499770840ef876d"
    "aaf85a2f5eb3a73445c4fa87d0337533fdf6f116d80c40806fbc9"
)
SEED_CHUNK_BYTES = 1 << 20
SEED_CONNECT_TIMEOUT = 60
SIZE_LINE_RE = re.compile(r"^(Capacity|Allocation):\s+(\d+) bytes\s*$", re.M)
MAX_MEMORY_LINE_RE = re.compile(r"^Max memory:\s+(\d+) KiB\s*$", re.M)
# The disk record: BUILDING before the volume exists, BUILT once uploaded and resized.
DISK_BUILDING, DISK_BUILT = "building", "built"


class DomainFacts(NamedTuple):
    """What a machine's domain is defined with, besides the template."""

    uuid: str
    ssh_port: int
    memory_gib: int
    cpus: int


def domain_facts() -> DomainFacts:
    """The facts of the box's definition, which only yo writes."""
    root = require_definition()
    uuid_text, vcpu = root.findtext("uuid"), root.findtext("vcpu")
    memory = root.findtext("memory[@unit='KiB']")
    ports = [
        forward.get("start")
        for forward in root.findall(libvirt_host.FORWARDS)
        if forward.get("to") == GUEST_SSH_PORT
    ]
    try:
        (port,) = map(int, ports)
        gib, rest = divmod(int(memory) * KIB, GIB)
        facts = DomainFacts(uuid_text, port, gib, int(vcpu))
        usable = uuid_text and not rest and min(facts[1:]) > 0
    except (TypeError, ValueError):
        usable = False
    if not usable:
        raise YoError(
            f"domain {state.box.vm_name} is not as yo defines one: uuid {uuid_text!r}, "
            f"memory {memory!r} KiB (whole GiB), vcpu {vcpu!r}, and the host ports "
            f"{ports} for the guest's port {GUEST_SSH_PORT} (exactly one) — "
            + state.recreate_chain()
        )
    return facts


def disk_record_path() -> str:
    return state.in_instance("disk-volume")


def disk_volume() -> str:
    return state.box.vm_name + ".qcow2"


def cidata_volume() -> str:
    return state.box.vm_name + "-cidata.iso"


def cidata_files(account: str, public_key: str, instance: str) -> Dict[str, str]:
    """The cidata ISO's files; the seed's lima-init creates the operator from them."""
    home = f"/home/{account}{FACTS['operator_home_suffix']}"
    return {
        "user-data": (
            "#cloud-config\n"
            "users:\n"
            f"  - name: {account}\n"
            "    ssh-authorized-keys:\n"
            f'      - "{public_key}"\n'
        ),
        "meta-data": (
            f"instance-id: yolobox-{instance}\nlocal-hostname: lima-{instance}\n"
        ),
        # Read line by line with `export "$line"`: no blank lines.
        "lima.env": (
            f"LIMA_CIDATA_USER={account}\n"
            f"LIMA_CIDATA_UID={FACTS['operator_uid']}\n"
            f"LIMA_CIDATA_HOME={home}\n"
            f"LIMA_CIDATA_IID=yolobox-{instance}\n"
        ),
        "etc_environment": "",
    }


def chunks(stream: BinaryIO) -> Iterator[bytes]:
    return iter(lambda: stream.read(SEED_CHUNK_BYTES), b"")


def file_sha512(path: str) -> str:
    digest = hashlib.sha512()
    with open(path, "rb") as handle:
        for chunk in chunks(handle):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_seed() -> str:
    """The pinned seed image, verified on every use."""
    cache = os.path.join(state.home(), ".cache", "yolobox")
    proc.private_dir(cache)
    path = os.path.join(cache, SEED_NAME)
    if os.path.exists(path) and file_sha512(path) != SEED_SHA512:
        ui.err(f"yo: {path} fails its sha512 check; downloading it again")
        proc.remove_file(path)
    if os.path.exists(path):
        return path
    ui.err(f"yo: downloading the seed image {SEED_URL}")
    try:
        with proc.atomic_file(path, FILE_MODE_PRIVATE) as handle:
            with urllib.request.urlopen(SEED_URL, timeout=SEED_CONNECT_TIMEOUT) as body:
                for chunk in chunks(body):
                    handle.write(chunk)
    except OSError as failure:
        raise YoError(f"cannot download {SEED_URL}: {failure}")
    digest = file_sha512(path)
    if digest != SEED_SHA512:
        proc.remove_file(path)
        raise YoError(
            f"the download of {SEED_URL} has sha512 {digest}, not the pinned "
            + SEED_SHA512
        )
    return path


def domain_names(*flags: str) -> List[str]:
    """The domains `virsh list` names: the active ones, or every one with --all."""
    return virsh("list", *flags, "--name").stdout.split()


def domain_query(name: str, subcommand: str, *flags: str) -> Optional[str]:
    """virsh's answer about a domain; None when there is no such domain."""
    asked = virsh(subcommand, *flags, name, check=False)
    if asked.returncode == 0:
        return asked.stdout
    if name in domain_names("--all"):
        proc.checked(asked, f"virsh {subcommand} {name}")
    return None


def definition() -> Optional[ET.Element]:
    """The box's domain, None when there is none. A domain of its name that yo did
    not define is an error."""
    dump = domain_query(state.box.vm_name, "dumpxml", "--inactive")
    if dump is None:
        return None
    root = libvirt_host.domain_root(dump)
    marker = root.findtext("metadata/" + libvirt_host.MARKER_TAG)
    if marker is None or marker.strip() != state.box.name:
        raise YoError(
            f"domain {state.box.vm_name} on {LIBVIRT_URI} is not {state.box.name}'s: "
            "yo defines a domain with a yolobox:instance tag holding the machine's "
            f"name, and this one says {marker!r}. yo never touches a domain it did not "
            "define — rename or remove it with virsh, or pick another machine name (-m)"
        )
    return root


def require_definition() -> ET.Element:
    root = definition()
    if root is None:
        raise YoError(state.not_created())
    return root


def domain_state() -> str:
    """virsh's own word: "running", "in shutdown", "shut off"..."""
    return virsh("domstate", state.box.vm_name).stdout.strip()


def active_domains_memory() -> Dict[str, int]:
    """The max memory, in bytes, of every active domain."""
    memory: Dict[str, int] = {}
    for name in domain_names():
        info = domain_query(name, "dominfo")
        if info is None:
            continue
        found = MAX_MEMORY_LINE_RE.search(info)
        if found is None:
            raise YoError(
                f"virsh dominfo {name} printed no Max memory in KiB: {info.strip()}"
            )
        memory[name] = int(found.group(1)) * KIB
    return memory


def require_room(memory_gib: int, asked: bool) -> None:
    """Refuse a start that ends in the host's OOM killer: `memory_gib` must fit
    MemAvailable and, when `asked` for, MemTotal beside the other domains."""
    others = active_domains_memory()
    fields = {"MemAvailable": 0}
    if asked:
        fields = {"MemTotal": sum(others.values()), "MemAvailable": 0}
    for field, taken in fields.items():
        host = libvirt_host.meminfo_bytes(field)
        room = max(0, host - HOST_MEMORY_RESERVE_GIB * GIB - taken)
        if memory_gib * GIB <= room:
            continue
        ways = [f"stop another domain ({', '.join(sorted(others))})"] if others else []
        if room >= MIN_MEMORY_GIB * GIB:
            ways.insert(0, f"ask for at most --memory {room // GIB}")
        if field == "MemAvailable":
            ways.append("free host memory")
        beside = ""
        if taken:
            beside = f" and the other domains may take {driver.gib_tenths(taken)} GiB"
        size = f"--memory {memory_gib}" if asked else f"{memory_gib} GiB of memory"
        raise YoError(
            f"{size} does not fit on this host: {libvirt_host.MEMINFO_FILE} reads "
            f"{field} {driver.gib_tenths(host)} GiB, the host keeps "
            f"{HOST_MEMORY_RESERVE_GIB} GiB{beside}, which leaves "
            f"{driver.gib_tenths(room)} GiB for this box, and a box needs "
            f"{MIN_MEMORY_GIB} — {' or '.join(ways) or 'use a larger host'}"
        )


def volume_names() -> List[str]:
    rows = virsh("vol-list", "--pool", LIBVIRT_POOL).stdout.splitlines()
    separators = [number for number, row in enumerate(rows) if row.startswith("---")]
    if not separators:
        raise YoError("virsh vol-list printed no table: " + "\n".join(rows))
    return [row.split()[0] for row in rows[separators[0] + 1 :] if row.strip()]


def vol(command: str, volume: str, *args: str, **kwargs) -> subprocess.CompletedProcess:
    return virsh(command, "--pool", LIBVIRT_POOL, volume, *args, **kwargs)


def volume_sizes() -> Dict[str, int]:
    """Capacity and Allocation of the disk volume, in bytes."""
    info = virsh("vol-info", "--bytes", "--pool", LIBVIRT_POOL, disk_volume()).stdout
    sizes = {name: int(size) for name, size in SIZE_LINE_RE.findall(info)}
    if len(sizes) != 2:
        raise YoError(f"virsh vol-info printed no sizes: {info.strip()}")
    return sizes


def create_volume(volume: str, fmt: str, source: str) -> None:
    """A pool volume holding the file `source`; never left half-filled."""
    size = str(os.path.getsize(source))
    virsh("vol-create-as", LIBVIRT_POOL, volume, size, "--format", fmt)
    try:
        vol("vol-upload", volume, source)
    except BaseException:
        cleanup = vol("vol-delete", volume, check=False)
        if cleanup.returncode != 0:
            said = cleanup.stderr.strip()
            ui.err(f"yo: removing the partial volume failed too: {said}")
        raise


def disk_volume_built() -> bool:
    """Whether the existing volume is finished, by this host's record of it."""
    record = proc.read_text_file(disk_record_path(), errors="surrogateescape")
    word = (record or "").strip()
    if word in (DISK_BUILT, DISK_BUILDING):
        return word == DISK_BUILT
    raise YoError(
        f"volume {disk_volume()} exists, but this host's yo has no record of building "
        f"it that yo can read ('{ui.shown(word)}'), so it may be no finished disk — "
        + state.recreate_chain()
    )


def ensure_disk_volume(disk_gib: int) -> None:
    """A finished volume is adopted, an unfinished one rebuilt."""
    exists = disk_volume() in volume_names()
    if exists and disk_volume_built():
        return
    proc.private_dir(state.instance_dir())
    # A new disk is not encrypted until lsblk says so.
    proc.remove_file(state.in_instance(state.ENCRYPTED))
    proc.atomic_write(disk_record_path(), DISK_BUILDING + "\n", FILE_MODE_PRIVATE)
    if exists:
        ui.err(f"yo: volume {disk_volume()} was never finished; building it again")
        vol("vol-delete", disk_volume())
    create_volume(disk_volume(), "qcow2", ensure_seed())
    LIBVIRT.resize_disk(disk_gib)
    proc.atomic_write(disk_record_path(), DISK_BUILT + "\n", FILE_MODE_PRIVATE)


def refuse_kept_disk_of_another_size(disk_gib: int) -> None:
    """A finished volume is adopted as it is, so refuse a --disk it would not get.
    `virsh undefine` leaves a domain's volume behind."""
    if disk_volume() not in volume_names() or not disk_volume_built():
        return
    capacity = volume_sizes()["Capacity"]
    if capacity == disk_gib * GIB:
        return
    if disk_gib * GIB > capacity:
        way = "then grow it: " + state.yo_cmd("disk-grow", str(disk_gib))
    else:
        way = (
            "as a disk cannot shrink, or delete it and everything on it: virsh -c "
            f"{LIBVIRT_URI} vol-delete --pool {LIBVIRT_POOL} {disk_volume()}"
        )
    raise YoError(
        f"volume {disk_volume()} already holds a finished disk of "
        f"{driver.gib_tenths(capacity)} GiB, not the --disk {disk_gib} asked for — "
        f"drop --disk to keep that disk, {way}"
    )


def sync_cidata(public_key: str) -> None:
    """Rebuild the cidata volume only on change, keyed by the staged copy."""
    files = cidata_files(LIBVIRT.operator(), public_key, state.box.name)
    staging = state.in_instance("cidata")
    staged = {
        name: proc.read_text_file(os.path.join(staging, name), errors="surrogateescape")
        for name in files
    }
    if staged == files and cidata_volume() in volume_names():
        return
    # xorriso packs the tree, so the ISO lies beside it, not inside.
    work = staging + ".new"
    tree, iso = os.path.join(work, "tree"), os.path.join(work, "cidata.iso")
    proc.delete_tree(work)
    try:
        proc.private_dir(tree)
        for name, text in files.items():
            proc.atomic_write(os.path.join(tree, name), text, 0o644)
        mkisofs = ["xorriso", "-as", "mkisofs", "-V", "cidata", "-J", "-R", "-o", iso]
        proc.run([*mkisofs, tree], check=True)
        if cidata_volume() in volume_names():
            vol("vol-delete", cidata_volume())
        create_volume(cidata_volume(), "raw", iso)
        proc.delete_tree(staging)
        os.rename(tree, staging)
    finally:
        proc.delete_tree(work)


def define_domain(facts: DomainFacts, refused: str) -> None:
    """Define a new domain, or the stopped one again under the same uuid. `refused`
    ends the message when libvirt takes neither."""
    uid, gid = libvirt_host.vm_account()
    template = (SCRIPT_DIR / "libvirt" / "domain.xml").read_text(encoding="utf-8")
    text = string.Template(template).substitute(
        facts._asdict(),
        name=state.box.name,
        guest_ssh_port=GUEST_SSH_PORT,
        uid=uid,
        gid=gid,
    )
    path = state.in_instance("domain.xml")
    proc.atomic_write(path, text, 0o644)
    try:
        virsh("define", path)
    except YoError as failure:
        raise YoError(f"{failure.message} — {refused}")


def allocate_host_port() -> int:
    taken = []
    for name in domain_names("--all"):  # yolobox's or not
        dump = domain_query(name, "dumpxml")
        if dump is not None:
            root = libvirt_host.domain_root(dump)
            taken += libvirt_host.forwarded_host_ports(root)
    return driver.lowest_free_port(libvirt_host.read_port_window(), taken)


STUCK = {
    "paused": (
        "{0} is paused, which qemu does when the host's disk is full, so its disk "
        "image cannot grow (`virsh -c {1} domstate --reason {0}` says why; "
        "`domblkerror` shows the disk): free space on the host, then `virsh -c {1} "
        "resume {0}`, and run this command again. Do not force it off: it may be in "
        "its initrd, encrypting its disk"
    ),
    "pmsuspended": (
        "{0} is suspended by its guest, so it does not answer until it is woken: "
        "`virsh -c {1} dompmwakeup {0}`, then run this command again"
    ),
}


class LibvirtDriver(LocalDriver):
    """Linux: one libvirt domain per machine, on the system connection."""

    name = "libvirt"
    instances_dir = config.STATE_INSTANCES_DIR
    op_path = ".1password/agent.sock"
    login_fix = "1Password running and unlocked, its prompt approved"

    @property
    def force_stop_command(self) -> str:
        return f"virsh -c {LIBVIRT_URI} destroy {state.box.vm_name}"

    @property
    def where_to_look(self) -> str:
        # `virsh console` keeps no history and the initrd writes to tty0.
        return (
            f"`virsh -c {LIBVIRT_URI} domstate --reason {state.box.vm_name}` says why "
            "(a guest that went off by itself was possibly killed by the host's OOM "
            "killer: check `journalctl -k -g oom`); a domain that runs while nothing "
            "answers never brought its initrd sshd up, which a missing or unreadable "
            f"cidata disk ({cidata_volume()}) causes; then run this command again"
        )

    def require_tool(self) -> None:
        super().require_tool()
        libvirt_host.check_libvirt_host()

    @functools.lru_cache(maxsize=None)
    def forwarded_agent(self) -> Optional[str]:
        """Only inside an ssh session, and only without a 1Password of this host.
        Decided once a run: 1Password may start or quit meanwhile."""
        if os.path.exists(os.path.join(state.home(), self.op_path)):
            return None
        if not os.environ.get("SSH_CONNECTION"):
            return None
        return os.environ.get("SSH_AUTH_SOCK") or None

    def ssh_address(self) -> SshAddress:
        return SshAddress(LOOPBACK, domain_facts().ssh_port)

    def forward_port(self, guest_port: int) -> int:
        require_definition()
        sshconfig.ensure_ssh_config_files()
        sshx.operator_master()
        with self.port_lock():
            host_port = allocate_host_port()
            spec = f"{LOOPBACK}:{host_port}:{LOOPBACK}:{guest_port}"
            argv = sshx.control_argv(OPERATOR, "forward", "-L", spec)
            proc.run(argv, check=True)
        return host_port

    def keepalive_pid(self) -> Optional[int]:
        return aws.operator_master_pid()

    def vm_status(self) -> Optional[VmStatus]:
        if definition() is None:
            return None
        word = domain_state()
        if word in RUNNING_STATES:
            return VmStatus(VmState.RUNNING, word)
        if word == STATE_OFF:
            return VmStatus(VmState.OFF, word)
        if word in STUCK:
            reason = STUCK[word].format(state.box.vm_name, LIBVIRT_URI)
            return VmStatus(VmState.OTHER, word, reason)
        return self.undrivable(word)

    def check_start(self, size: Size, exists: bool) -> None:
        if not exists and size.disk_gib is not None:
            refuse_kept_disk_of_another_size(size.disk_gib)
        kept_gib = domain_facts().memory_gib if exists else LIBVIRT_MEMORY_GIB
        require_room(size.memory_gib or kept_gib, size.memory_gib is not None)
        # Only a start needs passt to bind its socket and read the resolver.
        libvirt_host.require_passt_dir()
        libvirt_host.require_resolver_label()

    def disk_bytes(self) -> int:
        require_definition()
        return volume_sizes()["Capacity"]

    def listeners(self, port: int) -> Listeners:
        """The port is passt's, which runs as the box's account."""
        match = f"sport = :{port}"
        listing = proc.run(["ss", "-ltnHe", match], check=True).stdout
        owners = [f"uid {uid}" for uid in libvirt_host.listener_uids(listing)]
        uid, _ = libvirt_host.vm_account()
        return Listeners(owners, f"uid {uid}", f"ss -ltnp '{match}'")

    def resize_disk(self, gib: int) -> None:
        vol("vol-resize", disk_volume(), f"{gib}G")

    def create(self, held: state.HeldBox, size: Size) -> None:
        public_key = agent.write_operator_pub(self.op_sock())
        ensure_disk_volume(size.disk_gib or LIBVIRT_DISK_GIB)
        sync_cidata(public_key)
        # The port is picked after the slow upload, and locked until the domain
        # claims it.
        with self.port_lock():
            memory_gib = size.memory_gib or LIBVIRT_MEMORY_GIB
            new = str(uuid.uuid4()), allocate_host_port(), memory_gib, size.cpus
            define_domain(DomainFacts(*new), state.recreate_chain())

    def start(self, held: state.HeldBox, size: Size) -> None:
        # Again: a restart within a command skips check_start, and a guest without
        # DNS would not say why.
        libvirt_host.require_resolver_label()
        facts = domain_facts()
        facts = facts._replace(
            memory_gib=size.memory_gib or facts.memory_gib,
            cpus=size.cpus or facts.cpus,
        )
        sync_cidata(agent.write_operator_pub(self.op_sock()))
        define_domain(facts, f"{state.box.name} keeps its old definition")
        disk = volume_sizes()
        self.say_start(
            facts.memory_gib * GIB, facts.cpus, disk["Allocation"], disk["Capacity"]
        )
        # No foreground process: the domain is Running once `virsh start` returns.
        started = virsh("start", state.box.vm_name, check=False)
        if started.returncode != 0:
            if PASST_BIND_DENIED not in started.stderr:
                proc.checked(started, f"virsh start {state.box.vm_name}")
            libvirt_host.require_passt_dir()
            virsh("start", state.box.vm_name)

    def stop(self, held: state.HeldBox) -> None:
        """Ask for a shutdown and poll the state until the domain is off."""
        name = state.box.vm_name
        virsh("shutdown", name)
        deadline = time.monotonic() + LIBVIRT_STOP_TIMEOUT
        while domain_state() != STATE_OFF:
            status = self.vm_status()
            if status is not None and status.state is VmState.OTHER:
                raise driver.StopFailed(f"{name} is {status.word}", status.reason)
            if time.monotonic() > deadline:
                raise driver.StopFailed(
                    f"{name} did not shut down within {LIBVIRT_STOP_TIMEOUT} s",
                    "It may be in its initrd, which ignores the shutdown request, or "
                    f"busy shutting down; run {state.yo_cmd('down')} again. Do not "
                    "force it off while its disk may be encrypting",
                )
            time.sleep(STOP_POLL_SECONDS)

    def force_stop(self, held: state.HeldBox) -> None:
        if domain_state() != STATE_OFF:
            virsh("destroy", state.box.vm_name)

    def removals(self) -> List[Removal]:
        steps: List[Removal] = []

        def undefine(held: state.HeldBox) -> None:
            self.force_stop(held)
            virsh("undefine", "--nvram", state.box.vm_name)

        if self.exists():
            what = (
                f"undefine domain {state.box.vm_name} with its nvram, powering it off"
            )
            steps.append(Removal(what + " first if it runs", undefine))
        volumes = volume_names()
        for volume in (disk_volume(), cidata_volume()):
            if volume in volumes:
                steps.append(
                    Removal(
                        f"delete volume {volume}",
                        lambda held, volume=volume: vol("vol-delete", volume),
                    )
                )
        return steps + state.instance_dir_removals()

    def status_argv(self) -> List[str]:
        return ["virsh", "-c", LIBVIRT_URI, "dominfo", state.box.vm_name]

    def disk_image(self) -> Optional[Tuple[str, int]]:
        if disk_volume() not in volume_names():
            return None
        label = f"pool {LIBVIRT_POOL} volume {disk_volume()}"
        return label, volume_sizes()["Allocation"]


LIBVIRT = LibvirtDriver()
