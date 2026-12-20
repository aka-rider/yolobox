"""A box on another host: the ssh address that names it, the record of it on
this device, and the driver that stands for it.

A remote box has no hypervisor here. This device only attaches to it: it
writes the box's ssh config, pins its host key, adds its herdr machine and
holds its forwards. Starting, unlocking, resizing and stopping stay on the
box's host."""

from __future__ import annotations

import os
import socket
import urllib.parse
from typing import List, NamedTuple, Optional

from . import aws, config, driver, proc, state
from .config import FILE_MODE_PRIVATE
from .driver import Removal, SshFacts
from .ui import YoError

SCHEME_NAME = "ssh"
SCHEME = SCHEME_NAME + "://"
FORM = SCHEME + "[user@]hostname[:port]"
# The box's name is its host's first label without this prefix, which is how
# a box that follows the host-name convention is named on its own host.
NAME_PREFIX = "yolobox-"
DEFAULT_SSH_PORT = 22

# The file in the instance directory that makes it a remote box: its address.
RECORD = "remote"


class Address(NamedTuple):
    """A box on another host: the name this device gives it, and where ssh
    reaches it (`user` and `port` as the address gave them, None if it did not)."""

    name: str
    user: Optional[str]
    host: str
    port: Optional[int]


def is_url(value: str) -> bool:
    """Whether -m names a box by its address rather than by its name. It only
    routes: parse does the whole validation."""
    return value.startswith(SCHEME)


def parse(text: str) -> Address:
    """The box `text` names, or a YoError that says what an address is."""

    def refused(why: str) -> YoError:
        return YoError("%r is not the address of a box (%s): %s" % (text, FORM, why))

    # urlsplit silently drops a tab, a carriage return and a line feed, so a
    # value that holds one would name another host than the one typed.
    if not text or not (text.isascii() and text.isprintable()) or " " in text:
        raise refused("it may hold only printable ASCII characters, and no space")
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError as malformed:
        raise refused(str(malformed))
    if parts.scheme != SCHEME_NAME:
        raise refused("the scheme must be ssh")
    if parts.path or parts.query or parts.fragment:
        raise refused("it takes no path, query or fragment")
    if parts.password is not None:
        raise refused("it takes no password")
    if port == 0:
        raise refused("the port must be from 1 to %d" % config.MAX_PORT)
    user = parts.username
    if user is not None and not config.OPERATOR_ACCOUNT_RE.fullmatch(user):
        raise refused(
            "the user must match %s, as the operator's account in the box does"
            % config.OPERATOR_ACCOUNT_RE.pattern
        )
    if user == config.AGENT_USER:
        raise refused(
            "the user %r is the box's agent account; give the operator's account "
            "on that host, as in ssh://<operator>@<host>" % user
        )
    host = parts.hostname
    if not host or not is_dns_name(host):
        raise refused("the host must be a DNS name")
    if is_ip_address(host):
        raise refused("an IP address would give the box no name; use a DNS name")
    name = host.split(".")[0].removeprefix(NAME_PREFIX)
    if name == config.DEFAULT_INSTANCE:
        raise refused(
            "it would name the box %r, which is the name of this host's own box" % name
        )
    return Address(name, user, host, port)


def is_ip_address(host: str) -> bool:
    """Whether the resolver reads `host` as an IPv4 address, in any of the
    forms inet_aton takes: `2130706433`, `0x7f.1` and `1.2.3` among them. An
    IPv6 literal never gets here: it is no DNS name."""
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


def is_dns_name(host: str) -> bool:
    """Whether `host`, as urlsplit hands it over in lower case, is a DNS name:
    labels of ASCII letters, digits and inner '-', joined by single dots."""
    return all(
        label.isascii()
        and label.replace("-", "").isalnum()
        and not label.startswith("-")
        and not label.endswith("-")
        for label in host.split(".")
    )


def spelled(address: Address) -> str:
    """The address of the box in one spelling: what the record holds."""
    return "%s%s%s%s" % (
        SCHEME,
        "" if address.user is None else address.user + "@",
        address.host,
        "" if address.port is None else ":%d" % address.port,
    )


def named_instance_dir(name: str) -> str:
    """The instance directory of the box `name` on this device, whose `RECORD`
    makes it a box on another host."""
    return state.instance_dir_of(config.STATE_INSTANCES_DIR, name)


def broken_record(name: str, why: str) -> YoError:
    """The refusal of a record that does not hold the box `name`: the box is
    forgotten by deleting its directory, which `yo destroy` cannot do for a
    box it cannot select."""
    return YoError(
        "the record of %s (%s) is unusable: %s; delete the directory %s to forget it"
        % (
            name,
            state.tilde(os.path.join(named_instance_dir(name), RECORD)),
            why,
            state.tilde(named_instance_dir(name)),
        )
    )


def recorded(name: str) -> Optional[Address]:
    """The remote box this device recorded under `name`, None when `name` is
    not one."""
    text = proc.read_text_file(os.path.join(named_instance_dir(name), RECORD))
    if text is None:
        return None
    try:
        found = parse(text.strip())
    except YoError as refused:
        raise broken_record(name, refused.message)
    if found.name != name:
        raise broken_record(
            name, "it holds %s, which names the box %s" % (spelled(found), found.name)
        )
    return found


def recorded_for(address: Address) -> Optional[Address]:
    """What this device recorded under the name of `address`, refused when it
    is another host: the name would then lead to another machine, and the pin
    of the first would fail with no word of why."""
    held = recorded(address.name)
    if held is not None and held.host != address.host:
        raise YoError(
            "the name %s is recorded for %s, and %s would point it at another "
            "machine; free the name first: yo -m %s destroy --yes"
            % (address.name, spelled(held), spelled(address), address.name)
        )
    return held


def record(address: Address) -> None:
    """Record the box under its name, so that `-m NAME` and the ssh config's
    hook find it again. A change of user or port overwrites the record."""
    if recorded_for(address) == address:
        return
    directory = named_instance_dir(address.name)
    proc.private_dir(directory)
    proc.atomic_write(
        os.path.join(directory, RECORD), spelled(address) + "\n", FILE_MODE_PRIVATE
    )


def require_attached(address: Address) -> None:
    """Refuse a command that is not `yo up` for a box this device has not
    attached to at `address`: nothing of the box exists here to act on."""
    if recorded_for(address) != address:
        raise YoError(
            "%s is not attached on this device at this address; attach first: "
            "yo -m %s up" % (address.name, spelled(address))
        )


def refuse_taken_name(address: Address, local: driver.BoxAccess) -> None:
    """Refuse a remote box named like a box of this host: its directory is the
    local box's, and a record in it would make the local box a remote one."""
    directory = state.instance_dir_of(local.instances_dir, address.name)
    if os.path.isdir(directory) and not os.path.exists(os.path.join(directory, RECORD)):
        refusal = (
            "this host already has a box named %s (%s), and %s would take that name "
            "from its host name; use an address whose first label differs"
            % (address.name, state.tilde(directory), spelled(address))
        )
        if os.path.exists(os.path.join(named_instance_dir(address.name), RECORD)):
            refusal += ", or delete the directory %s to forget the recorded address" % (
                state.tilde(named_instance_dir(address.name))
            )
        raise YoError(refusal)


# `yo` as the box's host runs it. This device knows neither the host nor the
# box's instance name there, so both stay placeholders.
HOST_YO = "ssh -A HOST yo -m INSTANCE"


def host_remedy(command: str) -> str:
    """What the operator runs to have the box's host do `command` itself: the
    one place that words it."""
    return "run it on the box's host: %s %s" % (HOST_YO, command)


def host_only(command: str) -> YoError:
    """The refusal of a command that acts on the box itself, which only the
    box's host can reach."""
    return YoError(
        "yo %s acts on the box itself, which only its host can reach; %s"
        % (command, host_remedy(command))
    )


def not_answering(facts: SshFacts, said: str) -> YoError:
    """The refusal of an attach to a box that did not answer, `said` being
    what answered instead. Its login may also be refused, as the first
    attach of a device the box does not admit is."""
    return YoError(
        "cannot reach %s (%s): the box may be stopped, may be waiting for its "
        "passphrase, or may not admit this device's login; for the first two, %s"
        % (facts.address.hostport, said, host_remedy("up"))
    )


def not_a_box(facts: SshFacts, said: str) -> YoError:
    """The refusal of an attach to an address whose ssh server carries no mark
    of a yolobox: a typo that names the box's host, or a box not bootstrapped."""
    return YoError(
        "%s answers as an ssh server that is not a yolobox (%s); check the "
        "address" % (facts.address.hostport, said)
    )


class RemoteDriver:
    """A box on another host: only what this device does for it (its ssh facts,
    its master and its registration), with the 1Password socket of the driver
    of this device's own OS. Its hypervisor is on its host."""

    name = "remote"
    instances_dir = config.STATE_INSTANCES_DIR
    hints = driver.DriverHints(
        keepalive_name="ssh master",
        destroy_effect="Only this device's registration of {name} is removed; the "
        "box itself is untouched.",
        register_remedy="{yo} up",
        box_yo=HOST_YO,
    )
    hosts_vm = False

    def __init__(self, address: Address, local: driver.BoxAccess) -> None:
        self.address = address
        self.local = local

    def operator(self) -> str:
        """The operator's account in the box: the address's user, else the
        account that this device's own boxes give the operator."""
        return self.address.user or self.local.operator()

    def require_tool(self) -> None:
        proc.require_tool("ssh", "install OpenSSH")

    def op_sock(self) -> str:
        return self.local.op_sock()

    def forwards_op(self) -> bool:
        return self.local.forwards_op()

    def ssh_facts(self) -> SshFacts:
        return SshFacts(
            self.address.port or DEFAULT_SSH_PORT,
            self.operator(),
            state.operator_pub_path(),
            driver.identity_agent(self),
            self.address.host,
        )

    def keepalive_pid(self) -> Optional[int]:
        return aws.operator_master_pid()

    def exists(self) -> bool:
        return os.path.exists(os.path.join(state.instance_dir(), RECORD))

    def verify_vm_listener(self, port: int) -> None:
        """Nothing on this device listens for a remote box: its first contact
        is trust on first use over its address."""

    def removals(self) -> List[Removal]:
        if os.path.exists(state.instance_dir()):
            return [state.tree_removal(state.instance_dir())]
        return []

    def hypervisor(self) -> driver.Hypervisor:
        raise YoError(
            "yo reached the hypervisor of %s, a box on another host: a command "
            "that acts on the box itself ran for it, though main() refuses them "
            "first" % state.box.name
        )
