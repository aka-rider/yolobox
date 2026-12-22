"""What the Linux host must hold for a box, and the reads of a domain's XML."""

from __future__ import annotations

import errno
import os
import pwd
import re
import subprocess
import xml.etree.ElementTree as ET
from typing import List, Tuple

from . import proc, ui
from .common import FACTS, SCRIPT_DIR
from .config import KIB, MAX_PORT
from .ui import YoError

LIBVIRT_URI = "qemu:///system"
LIBVIRT_POOL = "default"
LIBVIRT_MIN_VERSION = (12, 2, 0)
# The static account every domain runs as, and the unit that loads its table.
VM_USER = FACTS["vm_user"]
HOST_UNIT = "yolobox-host.service"
# Where libvirt puts passt's sockets; host-setup gives VM_USER write access there.
PASST_DIR = FACTS["passt_dir"]
# The domain metadata that marks a domain as a yolobox's.
MARKER_TAG = f"{{{FACTS['domain_ns']}}}instance"
# The host ports a domain's passt takes, and the guest ports they reach.
FORWARDS = "devices/interface/portForward/range"
# The host resolver passt hands the guest, and the one SELinux type passt_t may read.
RESOLV_CONF = FACTS["host_resolv_conf"]
RESOLV_CONF_TYPE = FACTS["host_resolv_conf_type"]
PORT_RANGE_FILE = "/proc/sys/net/ipv4/ip_local_port_range"
MEMINFO_FILE = "/proc/meminfo"
# IANA's registered ports end at 49151.
DYNAMIC_PORTS_START = 49152
DAEMON_VERSION_RE = re.compile(
    r"^\s*Running against daemon:\s*(\d+(?:\.\d+)*)\s*$", re.M | re.I
)
LISTENER_UID_RE = re.compile(r"\buid:(\d+)\b")
LISTENER_INODE_RE = re.compile(r"\bino:\d+\b")
HOST_SETUP = f"run: sudo bash {SCRIPT_DIR / 'linux' / 'host-setup.sh'}"


def virsh(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return proc.run(["virsh", "-c", LIBVIRT_URI, *args], check=check, **kwargs)


def daemon_version() -> Tuple[int, ...]:
    """The daemon's version, not the client's: the daemon starts passt."""
    said = virsh("version", "--daemon").stdout
    found = DAEMON_VERSION_RE.search(said)
    if found is None:
        raise YoError(
            f"cannot find the daemon's version in `virsh version --daemon`: {said!r}"
        )
    return tuple(int(field) for field in found.group(1).split("."))


def read_host_file(path: str) -> str:
    try:
        with open(path, "r") as handle:
            return handle.read()
    except OSError as failure:
        raise YoError(f"cannot read {path}: {ui.os_error_reason(failure)}")


def read_port_window() -> range:
    """The host ports yo may bind: above the kernel's ephemeral range and above any
    registered service, so a picked port collides with neither."""
    text = read_host_file(PORT_RANGE_FILE)
    fields = text.split()
    if len(fields) != 2 or not all(map(proc.is_ascii_number, fields)):
        raise YoError(f"{PORT_RANGE_FILE} holds {text!r}, not two port numbers")
    first = max(int(fields[1]) + 1, DYNAMIC_PORTS_START)
    if first > MAX_PORT:
        raise YoError(
            f"the kernel's ephemeral port range ends at {fields[1]} "
            f"({PORT_RANGE_FILE}), so no host port is left above it for the box's ssh "
            "forward; lower the range's end with sysctl net.ipv4.ip_local_port_range"
        )
    return range(first, MAX_PORT + 1)


def require_resolver_label() -> None:
    """passt_t may read only net_conf_t: a resolv.conf an editor replaced keeps the
    editor's label, and the guest then gets no DNS server. No SELinux, no label."""
    target = os.path.realpath(RESOLV_CONF)
    try:
        raw = os.getxattr(target, "security.selinux")
    except OSError as failure:
        if failure.errno in (errno.ENODATA, errno.EOPNOTSUPP):
            return
        reason = ui.os_error_reason(failure)
        raise YoError(f"cannot read the SELinux label of {target}: {reason}")
    # `user:role:type:level`, NUL-terminated.
    label = raw.rstrip(b"\0").decode("utf-8", "replace")
    if label.split(":")[2:3] != [RESOLV_CONF_TYPE]:
        raise YoError(
            f"passt cannot read the host resolver {target}, labelled "
            f"'{ui.shown(label)}' instead of type {RESOLV_CONF_TYPE}, so the guest "
            "would get no DNS — fix it with: sudo restorecon -F "
            f'"$(readlink -f {RESOLV_CONF})"'
        )


def forwarded_host_ports(root: ET.Element) -> List[int]:
    """Every host port a domain's <portForward> takes. Lenient: not yo's XML."""
    ports: List[int] = []
    for forward in root.findall(FORWARDS):
        start = forward.get("start", "")
        if proc.is_ascii_number(start):
            ports += range(int(start), int(forward.get("end") or start) + 1)
    return ports


def meminfo_bytes(field: str) -> int:
    """The `field` line of /proc/meminfo, in bytes; no other field stands in."""
    found = re.search(rf"^{field}:[ \t]+(\d+) kB$", read_host_file(MEMINFO_FILE), re.M)
    if found is None:
        raise YoError(f"{MEMINFO_FILE} has no {field} line in kB")
    return int(found.group(1)) * KIB


def domain_root(xml_text: str) -> ET.Element:
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError as failure:
        raise YoError(f"virsh dumpxml printed unparseable XML: {failure}")


def vm_account() -> Tuple[int, int]:
    try:
        account = pwd.getpwnam(VM_USER)
    except KeyError:
        raise YoError(f"the account {VM_USER} does not exist — {HOST_SETUP}")
    return account.pw_uid, account.pw_gid


def listener_uids(ss_output: str) -> List[int]:
    """The owner uid of each socket in `ss -ltnHe` output."""
    uids = []
    for line in filter(str.strip, ss_output.splitlines()):
        found = LISTENER_UID_RE.search(line)
        # ss prints no uid: for root; its ino: shows the details are there.
        if found is None and LISTENER_INODE_RE.search(line) is None:
            raise YoError(
                "`ss -ltnHe` printed a listener without its details (no ino:), so yo "
                f"cannot tell who owns it: {ui.shown(line.strip())}"
            )
        uids.append(int(found.group(1)) if found else 0)
    return uids


def require_passt_dir() -> None:
    """VM_USER must be able to write in PASST_DIR. libvirt recomputes the ACL mask at
    every passt start, which can cut VM_USER's entry down."""
    proc.require_tool("getfacl", "install the acl package")
    listing = proc.run(["getfacl", "--absolute-names", PASST_DIR])
    if listing.returncode != 0:
        said = proc.what_it_said(listing)
        raise YoError(f"cannot read the ACL of {PASST_DIR}{said} — {HOST_SETUP}")
    # The kernel gives an entry only what the mask has too.
    lines = [line.split("#")[0].strip() for line in listing.stdout.splitlines()]
    acl = dict(line.rsplit(":", 1) for line in lines if line.count(":") == 2)
    entry, mask = acl.get(f"user:{VM_USER}"), acl.get("mask:")
    if entry is None or mask is None or "w" not in entry or "w" not in mask:
        raise YoError(
            f"passt cannot bind its socket in {PASST_DIR}: it has "
            f"{'no ACL entry' if entry is None else f'the ACL entry {entry}'} for "
            f"{VM_USER} and {'no mask' if mask is None else f'the mask {mask}'}; fix "
            f"it with: sudo setfacl -m u:{VM_USER}:rwx,m::rwx {PASST_DIR}; to keep it "
            "fixed when libvirt starts another passt domain, install the libvirt hook: "
            + HOST_SETUP
        )


def check_libvirt_host() -> None:
    """Cheap presence checks only: every command that talks to a box runs this."""
    proc.require_tool("virsh", HOST_SETUP)
    connect = virsh("uri", check=False)
    if connect.returncode != 0:
        said = proc.what_it_said(connect)
        raise YoError(f"cannot connect to {LIBVIRT_URI}{said} — {HOST_SETUP}")
    version = daemon_version()
    if version < LIBVIRT_MIN_VERSION:
        raise YoError(
            f"the libvirt daemon {'.'.join(map(str, version))} is older than "
            f"{'.'.join(map(str, LIBVIRT_MIN_VERSION))}; passt needs the interface "
            f"route option (after an upgrade, restart virtqemud) — {HOST_SETUP}"
        )
    unit = proc.run(["systemctl", "is-active", HOST_UNIT]).stdout.strip()
    if unit != "active":
        raise YoError(
            f"{HOST_UNIT} is {unit or 'not active'}, so the host's firewall table for "
            f"the box is not loaded — {HOST_SETUP}"
        )
    vm_account()
    read_port_window()
