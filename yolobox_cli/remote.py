"""A box on another host: the address that names it, its record on this device,
and the driver that stands for it. This device only attaches to it; starting,
unlocking, resizing and stopping stay on the box's host."""

from __future__ import annotations

import os
import re
import socket
import urllib.parse
from typing import List, NamedTuple, Optional

from . import aws, config, driver, proc, state
from .config import FILE_MODE_PRIVATE
from .driver import Removal, SshAddress
from .ui import YoError

SCHEME = "ssh://"
FORM = SCHEME + "[user@]hostname[:port]"
# A box named by the host-name convention has this name on its own host too.
NAME_PREFIX = "yolobox-"
DEFAULT_SSH_PORT = 22
# The file in the instance directory that makes it a remote box: its address.
RECORD = "remote"
# Labels of up to 63 ASCII letters, digits and inner '-', joined by single dots. Python
# cannot look up any other name.
LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
DNS_NAME_RE = re.compile(rf"{LABEL}(?:\.{LABEL})*", re.I)
# This device knows neither the host nor the box's instance name there.
HOST_YO = "ssh -A HOST yo -m INSTANCE"


class Address(NamedTuple):
    """The name this device gives the box, and where ssh reaches it (`user` and
    `port` as the address gave them, None if it did not)."""

    name: str
    user: Optional[str]
    host: str
    port: Optional[int]

    def __str__(self) -> str:
        """The one spelling of the address: what the record holds."""
        user = "" if self.user is None else self.user + "@"
        port = "" if self.port is None else f":{self.port}"
        return SCHEME + user + self.host + port


def is_url(value: str) -> bool:
    """Whether -m names a box by its address; parse does the validation."""
    return value.startswith(SCHEME)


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
        raise refused("the host must be a DNS name")
    if is_ip_address(host):
        raise refused("an IP address would give the box no name; use a DNS name")
    name = host.split(".")[0].removeprefix(NAME_PREFIX)
    if name == config.DEFAULT_INSTANCE:
        raise refused(f"it would name the box {name!r}, as this host's own box is")
    return Address(name, user, host, port)


def is_ip_address(host: str) -> bool:
    """Whether the resolver reads `host` as IPv4, in any form inet_aton takes."""
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


def record_dir(name: str) -> str:
    return state.instance_dir_of(config.STATE_INSTANCES_DIR, name)


def record_path(name: str) -> str:
    return os.path.join(record_dir(name), RECORD)


def recorded(name: str) -> Optional[Address]:
    """The remote box recorded under `name`, None when `name` is not one."""
    text = proc.read_text_file(record_path(name))
    if text is None:
        return None
    try:
        found = parse(text.strip())
        if found.name != name:
            raise YoError(f"it holds {found}, which names the box {found.name}")
    except YoError as refused:
        # No command can select such a box, so `yo destroy` cannot free its name.
        raise YoError(
            f"the record of {name} ({state.tilde(record_path(name))}) is unusable: "
            f"{refused.message}; delete the directory {state.tilde(record_dir(name))} "
            "to forget it"
        )
    return found


def recorded_for(address: Address) -> Optional[Address]:
    """What is recorded under the name of `address`, refused when it is another
    host: the pin of the first would fail with no word of why."""
    held = recorded(address.name)
    if held is not None and held.host != address.host:
        raise YoError(
            f"the name {address.name} is recorded for {held}, and {address} would "
            "point it at another machine; free the name first: "
            f"yo -m {address.name} destroy --yes"
        )
    return held


def record(address: Address) -> None:
    """Record the box, so that `-m NAME` and the ssh config's hook find it."""
    proc.private_dir(record_dir(address.name))
    proc.atomic_write(record_path(address.name), f"{address}\n", FILE_MODE_PRIVATE)


def require_attached(address: Address) -> None:
    if recorded_for(address) != address:
        raise YoError(
            f"{address.name} is not attached on this device at this address; attach "
            f"first: yo -m {address} up"
        )


def refuse_taken_name(address: Address, local: driver.BoxAccess) -> None:
    """Refuse a remote box named like a box of this host: a record in that box's
    directory would make it a remote one."""
    directory = state.instance_dir_of(local.instances_dir, address.name)
    if not os.path.isdir(directory) or os.path.exists(os.path.join(directory, RECORD)):
        return
    refusal = (
        f"this host already has a box named {address.name} ({state.tilde(directory)}), "
        f"and {address} would take that name from its host name; use an address whose "
        "first label differs"
    )
    if os.path.exists(record_path(address.name)):
        forget = state.tilde(record_dir(address.name))
        refusal += f", or delete the directory {forget} to forget the recorded address"
    raise YoError(refusal)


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
        return os.path.exists(state.in_instance(RECORD))

    def listeners(self, port: int) -> None:
        """Nothing here listens for it: first contact is trust on first use."""

    def removals(self) -> List[Removal]:
        return state.instance_dir_removals()

    def hypervisor(self) -> driver.LocalDriver:
        raise YoError(
            f"yo reached the hypervisor of {state.box.name}, a box on another host, "
            "though main() refuses such a command first"
        )
