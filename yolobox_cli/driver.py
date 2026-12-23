"""The types a box is made of, and what the host drivers (Lima, libvirt) share."""

from __future__ import annotations

import abc
import contextlib
import enum
import errno
import os
import socket
import subprocess
from typing import (
    TYPE_CHECKING,
    Callable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from . import common, proc, state, ui
from .config import GIB, LOOPBACK
from .ui import YoError

if TYPE_CHECKING:
    from .state import HeldBox

# The most CPUs a new box gets when --cpus does not say; fewer on a small host.
DEFAULT_CPUS_CAP = 4


def spare_cpus() -> int:
    """The CPUs a box may take: the host keeps one."""
    host = os.cpu_count()
    if host is None:
        raise YoError("cannot read the host's CPU count (os.cpu_count() returned None)")
    if host < 2:
        raise YoError("this host has only 1 CPU, and must keep it: no box fits here")
    return host - 1


class Size(NamedTuple):
    """--memory, --disk and --cpus as asked, in GiB and CPUs; None: not asked."""

    memory_gib: Optional[int] = None
    disk_gib: Optional[int] = None
    cpus: Optional[int] = None

    @property
    def asked(self) -> bool:
        return any(value is not None for value in self)

    def for_creation(self) -> Size:
        return self._replace(cpus=self.cpus or min(DEFAULT_CPUS_CAP, spare_cpus()))

    def flags(self) -> List[str]:
        asked = zip(("--memory", "--disk", "--cpus"), self)
        return [
            word
            for flag, value in asked
            if value is not None
            for word in (flag, str(value))
        ]


NO_SIZE = Size()


def gib_tenths(size: int) -> str:
    """GiB in tenths, rounded down, so a shortfall never reads as the asked size."""
    return "%d.%d" % divmod(size * 10 // GIB, 10)


class Removal(NamedTuple):
    """One piece of a machine `yo destroy` removes."""

    what: str
    remove: Callable[[HeldBox], None]


class BrokenInstance(YoError):
    """The host tool cannot load the instance. The message says what to do."""


class StopFailed(YoError):
    """The host did not stop the box. `reason` says why, without the way out."""

    def __init__(self, reason: str, recovery: str) -> None:
        super().__init__(f"{reason}. {recovery}")
        self.reason = reason


class VmState(enum.Enum):
    """Whether the VM holds its memory. OTHER: only the tool's word says."""

    RUNNING = "running"
    OFF = "off"
    OTHER = "other"


class VmStatus(NamedTuple):
    state: VmState
    word: str  # the host tool's own word, for messages ("Broken", "paused")
    reason: str = ""  # OTHER: why yo cannot drive the box, and the way out


def bracketed(host: str) -> str:
    """A host as it takes a port after it: an IPv6 address in brackets."""
    return f"[{host}]" if ":" in host else host


class SshAddress(NamedTuple):
    host: str
    port: int

    def __str__(self) -> str:
        return f"{bracketed(self.host)}:{self.port}"


class SshFacts(NamedTuple):
    """How ssh reaches the box's sshd as the operator."""

    address: SshAddress
    user: str
    identity_file: str
    identity_agent: str  # "none" when the identity is a plain key file


class Listeners(NamedTuple):
    """Who listens on the box's port, as the host's tool names an owner ("pid 7")."""

    owners: List[str]
    vm: str  # the owner that is the VM's own
    command: str  # what shows the owners, to paste


class BoxAccess(abc.ABC):
    """What this device does for a box, wherever its hypervisor runs."""

    name: str  # what messages call the driver ("lima: ...")
    instances_dir: str  # instance directories, relative to $HOME
    op_path: str  # the socket of 1Password's ssh agent, relative to $HOME
    keepalive_name = "ssh master"  # what messages call keepalive_pid()'s process
    destroy_effect = "Everything on the box is lost."
    box_yo: Optional[str] = None  # starts a command line on the box's host

    def require_tool(self) -> None:
        proc.require_tool("ssh", "install OpenSSH")

    @abc.abstractmethod
    def ssh_address(self) -> SshAddress: ...
    @abc.abstractmethod
    def exists(self) -> bool: ...
    @abc.abstractmethod
    def removals(self) -> List[Removal]: ...
    @abc.abstractmethod
    def hypervisor(self) -> LocalDriver: ...

    # The process that keeps the forwards to the box up; None: none runs.
    @abc.abstractmethod
    def keepalive_pid(self) -> Optional[int]: ...

    # None: nothing on this device can prove the listener.
    @abc.abstractmethod
    def listeners(self, port: int) -> Optional[Listeners]: ...

    def operator(self) -> str:
        return state.host_user()

    def forwarded_agent(self) -> Optional[str]:
        """The agent of this ssh session, when it stands in for 1Password."""
        return None

    def op_sock(self) -> str:
        """The agent this device's yo asks for keys."""
        return self.forwarded_agent() or os.path.join(state.home(), self.op_path)

    def forwards_op(self) -> bool:
        """A forwarded agent is never handed on to a box."""
        return self.forwarded_agent() is None

    def identity_agent(self) -> str:
        """What ssh's `IdentityAgent` names: a forwarded agent by ssh's word for it."""
        return self.op_sock() if self.forwards_op() else "SSH_AUTH_SOCK"

    def ssh_facts(self) -> SshFacts:
        return SshFacts(
            self.ssh_address(),
            self.operator(),
            state.in_instance(state.OPERATOR_PUB),
            self.identity_agent(),
        )


class LocalDriver(BoxAccess):
    """A hypervisor on this host, with the box as its VM."""

    login_fix: str  # what the operator fixes when the box refuses yo's login
    force_stop_command: str  # a hard power-off, to paste
    where_to_look: str  # what the host can show of a boot that went wrong

    # None: no box.
    @abc.abstractmethod
    def vm_status(self) -> Optional[VmStatus]: ...

    # Refuses, before any change, a creation or a start the host cannot serve.
    @abc.abstractmethod
    def check_start(self, size: Size, exists: bool) -> None: ...
    @abc.abstractmethod
    def create(self, held: HeldBox, size: Size) -> None: ...

    # The process to reap once the box is up, if the start is one.
    @abc.abstractmethod
    def start(self, held: HeldBox, size: Size) -> Optional[subprocess.Popen]: ...
    @abc.abstractmethod
    def stop(self, held: HeldBox) -> None: ...
    @abc.abstractmethod
    def force_stop(self, held: HeldBox) -> None: ...
    @abc.abstractmethod
    def disk_bytes(self) -> int: ...
    @abc.abstractmethod
    def resize_disk(self, gib: int) -> None: ...
    @abc.abstractmethod
    def forward_port(self, guest_port: int) -> int: ...

    # The host tool's own report of the box.
    @abc.abstractmethod
    def status_argv(self) -> List[str]: ...

    # The image's name and the bytes it takes on this host; None: none yet.
    @abc.abstractmethod
    def disk_image(self) -> Optional[Tuple[str, int]]: ...

    def hypervisor(self) -> LocalDriver:
        return self

    def exists(self) -> bool:
        return self.vm_status() is not None

    def undrivable(self, word: str) -> VmStatus:
        reason = (
            f"{state.box.name} is {word}, which yo cannot drive: {self.where_to_look}"
        )
        return VmStatus(VmState.OTHER, word, reason)

    def disk_gib(self) -> int:
        gib, rest = divmod(self.disk_bytes(), GIB)
        if rest:
            raise YoError(
                f"the box's disk is {gib * GIB + rest} bytes, which is not a whole "
                "number of GiB; yo sizes a box in whole GiB, so set it to one first"
            )
        return gib

    def grow_disk(self, held: HeldBox, gib: int) -> None:
        ui.out(f"{self.name}: raising {state.box.name}'s disk to {gib}GiB")
        self.resize_disk(gib)

    @contextlib.contextmanager
    def port_lock(self) -> Iterator[None]:
        """Host-wide: picking a host port and taking it is one step, or two yo
        processes would pick the same one."""
        path = os.path.join(state.home(), self.instances_dir, ".port.lock")
        with common.held_flock(path, wait=True):
            yield

    def say_start(self, memory: int, cpus: int, used: int, disk: int) -> None:
        """The one line every start prints. Sizes are in bytes."""
        ui.out(
            f"{self.name}: starting {state.box.name}: RAM {gib_tenths(memory)} GiB, "
            f"CPUs {cpus}, disk {gib_tenths(used)}/{gib_tenths(disk)} GiB"
        )


def loopback_port_bound(port: int) -> bool:
    """Whether something already holds 127.0.0.1:port (a bind probe)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((LOOPBACK, port))
        except OSError as failure:
            if failure.errno == errno.EADDRINUSE:
                return True
            reason = ui.os_error_reason(failure)
            raise YoError(f"cannot probe {LOOPBACK}:{port}: {reason}")
    return False


def lowest_free_port(window: range, taken: Sequence[int]) -> int:
    for port in window:
        if port not in taken and not loopback_port_bound(port):
            return port
    raise YoError(
        f"no free host port in {window.start}-{window[-1]}: every one is bound or "
        "belongs to a box; stop a box or end a forward"
    )
