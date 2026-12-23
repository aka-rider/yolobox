"""A box on another host: the address that names it, the name it has on this device,
and the driver that stands for it. This device only attaches to it; starting,
unlocking, resizing and stopping stay on the box's host."""

from __future__ import annotations

import ipaddress
import os
import re
import urllib.parse
from typing import List, NamedTuple, Optional

from . import aws, config, driver, state
from .driver import Removal, SshAddress
from .ui import YoError

SCHEME = "ssh://"
FORM = SCHEME + "[user@]hostname[:port]"
DEFAULT_SSH_PORT = 22
# Labels of up to 63 ASCII letters, digits and inner '-', joined by single dots. Python
# cannot look up any other name.
LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
DNS_NAME_RE = re.compile(rf"{LABEL}(?:\.{LABEL})*", re.I)
# This device knows neither the host nor the box's instance name there.
HOST_YO = "ssh -A HOST yo -m INSTANCE"


class Address(NamedTuple):
    """Where ssh reaches the box, in normal form: the port is None when the address
    gives none or 22, and the host is lower case, an IPv6 one compressed."""

    user: Optional[str]
    host: str
    port: Optional[int]

    def __str__(self) -> str:
        """The one spelling of the address: the -m word that selects the box."""
        user = "" if self.user is None else self.user + "@"
        port = "" if self.port is None else f":{self.port}"
        return SCHEME + user + driver.bracketed(self.host) + port

    @property
    def slug(self) -> str:
        """The box's name on this device: its instance directory, herdr alias and
        `lima-` ssh alias. A local name holds no `_`, so neither takes the other's.
        Never parsed back."""
        port = "" if self.port is None else f"_{self.port}"
        return "ssh_" + self.host.replace(":", "-") + port


def is_url(value: str) -> bool:
    """Whether -m names a box by its address; parse does the validation."""
    return value.startswith(SCHEME)


def ipv6_host(host: str) -> Optional[str]:
    """`host` as an IPv6 address in its normal form, None for anything else. A scope
    (`%eth0`) is no address here: an ssh config expands the `%` in a value."""
    if "%" in host:
        return None
    try:
        return str(ipaddress.IPv6Address(host))
    except ValueError:
        return None


def parse(text: str) -> Address:
    """The box `text` names, or a YoError that says what an address is."""

    def refused(why: str) -> YoError:
        return YoError(f"{text!r} is not the address of a box ({FORM}): {why}")

    # urlsplit silently drops a tab, a CR and a LF, so a value that holds one
    # would name another host than the one typed.
    if not (text.isascii() and text.isprintable()) or " " in text:
        raise refused("it may hold only printable ASCII characters, and no space")
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError as malformed:
        raise refused(str(malformed))
    user, host = parts.username, parts.hostname or ""
    if not is_url(text) or parts.path or parts.query or parts.fragment:
        raise refused("it takes no other scheme, and no path, query or fragment")
    if parts.password is not None or port == 0:
        raise refused(f"it takes no password, and a port from 1 to {config.MAX_PORT}")
    if user is not None:
        try:
            config.operator_account(user)
        except YoError as failure:
            raise refused(failure.message)
    if not DNS_NAME_RE.fullmatch(host):
        host = ipv6_host(host)
        if host is None:
            raise refused("the host must be a DNS name or an IP address")
    return Address(user, host, None if port == DEFAULT_SSH_PORT else port)


def require_attached(box: RemoteDriver) -> None:
    if not box.exists():
        raise YoError(
            f"{box.address} is not attached on this device; attach first: "
            f"{state.yo_cmd('up')}"
        )


def host_only(command: str) -> YoError:
    return YoError(
        f"yo {command} acts on the box itself, which only its host can reach; run it "
        f"on the box's host: {HOST_YO} {command}"
    )


class RemoteDriver(driver.BoxAccess):
    """Only what this device does for a box on another host, with the 1Password
    socket of this device's own driver. It has no VM methods."""

    name = "remote"
    instances_dir = config.STATE_INSTANCES_DIR
    destroy_effect = (
        "Only this device's registration of the box is removed; the box itself is "
        "untouched."
    )
    box_yo = HOST_YO

    def __init__(self, address: Address, local: driver.BoxAccess) -> None:
        self.address = address
        self.op_path = local.op_path
        self.forwarded_agent = local.forwarded_agent

    def operator(self) -> str:
        return self.address.user or super().operator()

    def ssh_address(self) -> SshAddress:
        return SshAddress(self.address.host, self.address.port or DEFAULT_SSH_PORT)

    def keepalive_pid(self) -> Optional[int]:
        return aws.operator_master_pid()

    def exists(self) -> bool:
        """Whether this device has attached the box: the attach writes the ssh config
        before its first login."""
        return os.path.exists(state.in_instance(config.USER_SSH_CONFIG))

    def listeners(self, port: int) -> None:
        """Nothing here listens for it: first contact is trust on first use."""

    def removals(self) -> List[Removal]:
        return state.instance_dir_removals()

    def hypervisor(self) -> driver.LocalDriver:
        raise YoError(
            f"yo reached the hypervisor of {state.box.name}, a box on another host, "
            "though main() refuses such a command first"
        )
