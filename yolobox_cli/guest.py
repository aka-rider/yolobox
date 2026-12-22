"""The guest's host keys and root usage."""

from __future__ import annotations

import base64
import binascii
import hashlib
from typing import List, NamedTuple, Sequence

from . import lifecycle, proc, sshconfig, sshx, state, ui
from .config import FILE_MODE_PRIVATE, SSH_HOST_KEY_TYPES
from .sshx import OPERATOR
from .ui import YoError


# The keys the box declares, by name: a glob would also read a key a newer sshd
# generates on its own, whose line yo would refuse.
HOST_KEY_PATHS = " ".join(
    f"/etc/ssh/ssh_host_{key_type}_key.pub" for key_type in SSH_HOST_KEY_TYPES
)
# For a login with nothing pinned. A command-line -o outranks the ssh config.
FIRST_CONTACT_OPTS = [
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "NoHostAuthenticationForLocalhost=yes",
]


def ensure_guest_known_hosts() -> None:
    """Pin the guest's host keys. The first pin prints each key's fingerprint, the
    one thing the operator compares."""
    # Pinned before herdr connects: it passes StrictHostKeyChecking=yes.
    # First contact checks no host key and offers the operator's key to whoever
    # answers, so the fetch goes only to a stage-2 sshd whose listener is proved
    # the VM's, on the port proved.
    at = lifecycle.approach()
    if at.sshd is not lifecycle.Sshd.BOX:
        raise YoError(
            f"yo fetches no host key from the port of {state.box.name}, which is not "
            f"the box's sshd now: {ui.shown(at.said)}"
        )
    # With a pin the fetch is pinned too, so a changed key is ssh's refusal, never
    # learned anew and then trusted with the agent forward.
    pin = proc.read_text_file(
        state.in_instance(state.KNOWN_HOSTS), errors="surrogateescape"
    )
    first_contact = pin is None or not pin.strip()
    options = FIRST_CONTACT_OPTS if first_contact else []
    failed = (
        f"could not fetch the guest's ssh host keys ({HOST_KEY_PATHS}) to pin them "
        f"for the {state.box.name!r} ssh alias"
    )
    try:
        completed = sshx.on_box(
            OPERATOR,
            ["sh", "-c", f"cat {HOST_KEY_PATHS}"],
            options=options + sshconfig.ssh_opt("Port", str(at.facts.address.port)),
        )
    except sshx.Unreachable as lost:
        # Not Unreachable onward: an attach would drop ssh's verdict on the key.
        raise YoError(f"{failed}: {lost.message}")
    if completed.returncode != 0:
        raise YoError(failed + proc.what_it_said(completed))

    lines = sshconfig.known_hosts_lines(completed.stdout)
    if not lines:
        raise YoError(
            f"the guest reported no parseable ssh host keys at {HOST_KEY_PATHS}"
        )
    # Before the pin is written: a key that is no base64 must not be pinned.
    notices = fingerprint_notices(lines)
    proc.atomic_write(
        state.in_instance(state.KNOWN_HOSTS), "\n".join(lines) + "\n", FILE_MODE_PRIVATE
    )
    if first_contact:
        for notice in notices:
            ui.err(notice)


def fingerprint_notices(pin_lines: Sequence[str]) -> List[str]:
    """One line per pinned host key naming its SHA256 fingerprint as ssh prints
    it, and the command that prints the same on the box."""
    notices = []
    for line in pin_lines:
        _, key_type, blob = line.split()
        try:
            digest = hashlib.sha256(base64.b64decode(blob, validate=True)).digest()
        except binascii.Error as malformed:
            raise YoError(
                f"the guest's {key_type} host key is not valid base64 ({malformed})"
            )
        fingerprint = base64.b64encode(digest).decode("ascii").rstrip("=")
        notices.append(
            f"yo: pinned {state.box.name}'s host key SHA256:{fingerprint} "
            f"({key_type}); compare it with `ssh-keygen -lf "
            f"/etc/ssh/ssh_host_{key_type.removeprefix('ssh-')}_key.pub` on the box"
        )
    return notices


class RootUsage(NamedTuple):
    """The guest's / as df reports it."""

    human_line: str  # `df -h /`'s data line, for the operator
    total_kib: int
    used_kib: int


def guest_root_usage() -> RootUsage:
    """How full the box's / is, or a YoError quoting what df said."""
    # One round trip for both views: a header and a data line, twice.
    completed = sshx.on_box(OPERATOR, ["sh", "-c", "df -h / && df -kP /"])
    lines = completed.stdout.splitlines()
    sizes = lines[3].split()[1:3] if len(lines) == 4 else []
    if (
        completed.returncode == 0
        and len(sizes) == 2
        and all(map(proc.is_ascii_number, sizes))
        and int(sizes[0]) > 0
    ):
        return RootUsage(lines[1], int(sizes[0]), int(sizes[1]))
    said = ui.quoted_block(completed.stderr + completed.stdout)
    raise YoError(
        "cannot read the VM's root usage from df (exit "
        f"{completed.returncode}){proc.said_suffix(said)}"
    )
