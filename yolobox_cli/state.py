"""The machine yo drives, its paths under the user's home, its lock, and the
commands that remedies name."""

from __future__ import annotations

import contextlib
import os
import pwd
import shlex
from dataclasses import dataclass
from typing import Iterator, List, Optional

from . import common, proc, ui
from . import driver as drivers
from .config import DEFAULT_INSTANCE

# sizeof(sockaddr_un.sun_path) per host OS: a path this long cannot be bound.
UNIX_SOCKET_PATH_LIMITS = {"darwin": 104, "linux": 108}
# OpenSSH binds a master's socket at "<ControlPath>.<16 characters>" and renames
# it (mux.c, muxserver_listen), so 17 bytes come on top of the ControlPath.
SSH_MUX_TEMP_SUFFIX_LENGTH = len(".") + 16

# Under a box's instance directory, for in_instance().
OPERATOR_CONTROL_SOCK = "yo-op.sock"  # not ssh.sock: that is Lima's own master
AGENT_CONTROL_SOCK = "agent.sock"
AWS_BROKER_DIR = "aws-broker"  # one broker per box
AWS_BROKER_SOCK = AWS_BROKER_DIR + "/guest.sock"  # forwarded into the guest
AWS_BROKER_LOG = AWS_BROKER_DIR + "/broker.log"  # `.1` holds what it held before
KNOWN_HOSTS = "known_hosts"
OPERATOR_PUB = "operator.pub"  # the key's public half, which ssh offers
ENCRYPTED = "encrypted"  # the record that this box's root is encrypted


def hostname_for(name: str) -> str:
    """The guest hostname of the machine `name`, unchecked."""
    # Lower case, as DNS labels are and a mesh VPN makes them.
    return name if name == DEFAULT_INSTANCE else f"yolobox-{name}".lower()


@dataclass(frozen=True)
class Box:
    """The machine yo drives: a host driver, the machine's name on this device (also
    its herdr alias), and the -m word that selects it."""

    driver: drivers.BoxAccess
    name: str
    machine: str

    @property
    def vm_name(self) -> str:
        """What the driver calls the VM's libvirt domain, disk and cidata volumes."""
        return "yolobox-" + self.name

    @property
    def vm_host(self) -> str:
        # The ssh alias on both hosts: lima's name for its instance, which the
        # seed image also takes as its hostname from the cidata yo writes.
        return "lima-" + self.name

    @property
    def tilde_dir(self) -> str:
        return f"~/{self.driver.instances_dir}/{self.name}"


# Unset until main() chooses: a path that forgets fails instead of guessing.
box: Box


def set_box(driver: drivers.BoxAccess, name: str, machine: str) -> None:
    global box
    box = Box(driver, name, machine)


def driver() -> drivers.BoxAccess:
    """What this device does for the box main() chose: every box has it."""
    return box.driver


def hypervisor() -> drivers.LocalDriver:
    """The hypervisor of the box; an error for a box on another host."""
    return box.driver.hypervisor()


def yo_cmd(*words: str) -> str:
    """A `yo` command line for a printed remedy. It names the machine when that is
    not the default one."""
    machine = (
        () if box.machine == DEFAULT_INSTANCE else ("-m", shlex.quote(box.machine))
    )
    return " ".join(("yo", *machine, *words))


def box_cmd(*words: str) -> str:
    """A command line for a remedy that only the box's host can run."""
    host_yo = driver().box_yo
    return " ".join((host_yo, *words)) if host_yo else yo_cmd(*words)


def recreate_chain() -> str:
    """The remedy for a box that must be made anew, always with its warning."""
    return (
        "recreate the box, which deletes everything on it: "
        f"{box_cmd('destroy', '--yes')} && {box_cmd('bootstrap')}"
    )


def not_up_hint(what: str) -> str:
    """`what` failed, so ask whether the VM is up, and name the command that tells."""
    return f"{what} — is it up? {box_cmd('status')}"


def not_created() -> str:
    return f"{box.name} does not exist: create it with {yo_cmd('up')}"


def home() -> str:
    # Normalised: HOME=/Users/x/ must equal a repo toplevel of /Users/x.
    return os.path.normpath(os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir)


def host_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def tilde(path: str) -> str:
    """The path as an operator would type it: ~/... for one under $HOME."""
    prefix = home() + os.sep
    return "~/" + path[len(prefix) :] if path.startswith(prefix) else path


def state_dir() -> str:
    return os.path.join(home(), ".local/state/yolobox")


def instance_dir_of(instances_dir: str, name: str) -> str:
    """The state directory of the machine `name` under a driver's instances root."""
    return os.path.join(home(), instances_dir, name)


def instance_dir() -> str:
    return instance_dir_of(driver().instances_dir, box.name)


def in_instance(name: str) -> str:
    return os.path.join(instance_dir(), name)


def sockets_refusal(directory: str, platform: str) -> Optional[str]:
    """Why `directory` cannot hold the box's unix sockets, or None. ssh would
    exit 255 on a master's, which reads as a box that cannot be reached."""
    limit = UNIX_SOCKET_PATH_LIMITS[platform]
    longest = os.path.join(directory, AGENT_CONTROL_SOCK)
    length = len(os.fsencode(longest)) + SSH_MUX_TEMP_SUFFIX_LENGTH
    if length < limit:
        return None
    return (
        f"{longest} plus ssh's temporary suffix is {length} bytes, and a unix socket "
        f"path must be shorter than {limit} on this host: $HOME ({home()}) plus the "
        f"machine name '{os.path.basename(directory)}' is too long for yo's sockets; "
        "use a shorter machine or host name"
    )


def instance_dir_removals() -> List[drivers.Removal]:
    path = instance_dir()
    # Refused before any removal of the same destroy starts, so a symlink never
    # leaves a half-destroyed box.
    if os.path.islink(path):
        raise ui.YoError(
            f"{tilde(path)} is a symbolic link, which yo does not remove: remove the "
            "link itself by hand, then run the command again"
        )
    if not os.path.exists(path):
        return []
    what = f"delete directory {tilde(path)}"
    return [drivers.Removal(what, lambda held: proc.delete_tree(path))]


class HeldBox:
    """Proof that this yo holds the box lock. Only box_lock() makes one, and every
    step that must run under the lock takes it as an argument: a step under the
    lock never takes it again, as a second flock of one process waits forever."""


class BoxBusy(ui.YoError):
    """Another yo holds the box lock, and the caller asked not to wait."""


def box_lock_path() -> str:
    return os.path.join(state_dir(), box.name + ".box.lock")


def remove_box_lock(held: HeldBox) -> None:
    """Delete this box's lock file, the last thing `yo destroy` does under the
    lock. A yo that waits on it wakes and locks a fresh one (common.held_flock)."""
    proc.remove_file(box_lock_path())


@contextlib.contextmanager
def box_lock(wait: bool) -> Iterator[HeldBox]:
    """Hold this box's exclusive host-side lock. A command that acts on the box
    takes it before its first read of the box and hands the HeldBox down. With
    `wait` False a held lock raises BoxBusy: `down` and `destroy` refuse, since
    an up in progress may be sending the passphrase that starts the encryption."""
    busy = f"another yo is acting on {box.name}"
    try:
        with common.held_flock(
            box_lock_path(), wait, lambda: ui.err(f"yo: {busy}; waiting for it")
        ):
            yield HeldBox()
    except common.LockBusy:
        raise BoxBusy(f"{busy}: wait for it to finish, then run this again")
