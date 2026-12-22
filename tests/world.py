"""A fake world for the contract tests: a scratch home, the host tools as one
script (fake_tool.py), a 1Password agent on a unix socket, and the standard
library patched for time, the ssh banner, the host's facts, and the disk seed.

yo is entered only through yolobox_cli.cli.entry(argv), and nothing inside the
package is patched or read.
"""

import base64
import collections
import contextlib
import errno
import fcntl
import hashlib
import hmac
import importlib
import io
import os
import shutil
import signal
import socket
import stat
import string
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.request
from unittest import mock

import fake_tool
import shell_harness
from fake_tool import VM_UID, VM_USER

REPO = str(shell_harness.REPO)
FACTS = shell_harness.FACTS
TESTS = os.path.dirname(os.path.abspath(__file__))
# Socket paths must stay short, so the scratch dirs go under /tmp, on the Mac and in
# the VM alike. The compiled code of the package and the fake lives in REPO/.pycache,
# which git ignores.
SCRATCH = "/tmp"
PYCACHE = os.path.join(REPO, ".pycache")
if REPO not in sys.path:
    sys.path.insert(0, REPO)

BOX = FACTS["default_instance"]
HOST_ACCOUNT = "op"
HOST_UID = 501
HOST_MEMORY_KIB = 32 * 1024 * 1024
HOST_CPUS = 16
PORT_RANGE = "32768\t60999\n"
MEMINFO = "MemTotal:       %d kB\nMemAvailable:   %d kB\n" % (
    HOST_MEMORY_KIB,
    HOST_MEMORY_KIB,
)
ROUTED_FILES = {
    "/proc/meminfo": MEMINFO,
    "/proc/sys/net/ipv4/ip_local_port_range": PORT_RANGE,
}
SEED_IMAGE_NAME = "nixos-lima-v0.2.2-x86_64.qcow2"
# What the fakes dir keeps across restore(): the stub every tool links to, and its lock.
FAKES_KEPT = ("tool", "state.lock")
# The seed image is a few marker bytes, and hashing exactly these gives the
# pinned digest: the value is SEED_SHA512 of yolobox_cli/libvirt.py, copied here.
SEED_MARKER = b"yolobox test seed image\n"
SEED_SHA512 = (
    "cdf15475c6f799d3a355da50147fa81316e43e159b1b2e76eb21046f9fe8499770840ef876daaf85a2f5eb"
    "3a73445c4fa87d0337533fdf6f116d80c40806fbc9"
)
# The tools yo runs; each name is a link to the one stub.
TOOL_NAMES = list(fake_tool.TOOLS)
RUN_LIMIT_SECONDS = 60
RUN_BACKSTOP_SECONDS = 600
# How long one real wait of a hung call's process lasts before it looks again.
REAL_WAIT_STEP_SECONDS = 0.01
# The real ssh is the oracle for ssh's config, so the fake ssh runs it for -G.
REAL_SSH = shutil.which("ssh")
REAL_FALSE = shutil.which("false")
BANNERS = {
    "initrd": b"SSH-2.0-OpenSSH_9.9 %s\n" % FACTS["initrd_ssh_banner_mark"].encode(),
    "stage2": b"SSH-2.0-OpenSSH_9.9 %s\n" % FACTS["stage2_ssh_banner_mark"].encode(),
    "seed": b"SSH-2.0-OpenSSH_9.9\n",
    "text": b"HTTP/1.1 400 Bad Request\n",
    "silent": b"",
}


def _ignored(proto, **ports):
    """A port forward of lima/yolobox.yaml that keeps the guest's port in the guest."""
    rule = dict(proto=proto, guestIP="0.0.0.0", guestIPMustBeZero=False, ignore=True)
    return dict(rule, **ports)


# What `limactl list --json` reports for an instance made from lima/yolobox.yaml,
# as lima stores it: the same settings the yaml sets, which yo checks for gaps.
LIMA_CONFIG = {
    "vmType": "vz",
    "propagateProxyEnv": False,
    "mounts": [],
    "ssh": {"forwardAgent": False, "overVsock": False, "loadDotSSHPubKeys": False},
    "user": {"uid": FACTS["operator_uid"]},
    "portForwards": [
        _ignored("tcp", guestPortRange=[low, high])
        for low, high in (
            (1455, 1457),
            (8020, 8020),
            (8085, 8085),
            (9005, 9005),
            (18000, 18000),
        )
    ]
    + [
        {"proto": "tcp", "guestPortRange": [1024, 49151]},
        _ignored("udp"),
        _ignored("tcp"),
    ],
}
# The 1Password keys are fixed test seeds; the disk key's passphrase is the
# derivation yo makes of its signature (agent.derive_luks_passphrase).
DISK_SEED = bytes(range(32))
OPERATOR_SEED = bytes(range(32, 64))
FOREIGN_SEED = bytes(range(64, 96))
REKEY_SEED = bytes(range(96, 128))
LUKS_SIGN_DATA = b"yolobox luks v1"
LUKS_KDF_INFO = b"yolobox luks passphrase v1"
SELINUX_LABEL = "system_u:object_r:net_conf_t:s0"
DOMAIN_UUID = "5f0c3a7e-2b1d-4c8e-9a6f-0d3e7b1c2a44"

SSH_AGENT_FAILURE = 5
SSH_AGENTC_REQUEST_IDENTITIES = 11
SSH_AGENT_IDENTITIES_ANSWER = 12
SSH_AGENTC_SIGN_REQUEST = 13
SSH_AGENT_SIGN_RESPONSE = 14


# ------------------------------------------------------------ keys

# yo never verifies a signature, so a key and its signatures are stand-ins made by
# hashing the seed: the right sizes, and deterministic as Ed25519 is.
_REAL_SHA512 = hashlib.sha512


def ssh_string(data):
    return struct.pack(">I", len(data)) + data


def ed25519_blob(seed):
    public = hashlib.sha256(seed).digest()
    return ssh_string(b"ssh-ed25519") + ssh_string(public)


def ed25519_sign(seed, message):
    return _REAL_SHA512(seed + message).digest()


def passphrase_for_disk():
    signature = ed25519_sign(DISK_SEED, LUKS_SIGN_DATA)
    return hmac.new(signature, LUKS_KDF_INFO, hashlib.sha256).hexdigest().encode()


def host_key_b64(seed):
    """The base64 of a host key's public blob, as known_hosts keeps it."""
    return base64.b64encode(ed25519_blob(seed)).decode()


def host_key_lines():
    """The host keys a box's sshd presents."""
    return (
        "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC0test\n"
        "ssh-ed25519 %s host\n" % host_key_b64(DISK_SEED)
    )


# ------------------------------------------------------------ the seed digest


class _Sha512:
    """hashlib.sha512, except that the digest of exactly SEED_MARKER is SEED_SHA512."""

    def __init__(self, data=b""):
        self._hash = _REAL_SHA512(data)

    def update(self, data):
        self._hash.update(data)

    def digest(self):
        return self._hash.digest()

    def hexdigest(self):
        if self.digest() == _REAL_SHA512(SEED_MARKER).digest():
            return SEED_SHA512
        return self._hash.hexdigest()


def _no_network(url, *args, **kwargs):
    raise AssertionError("yo reached for the network: %s" % (url,))


# ------------------------------------------------------------ 1Password


def recv_exact(conn, size):
    """size bytes from conn, or None when the peer closed first."""
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


class OnePassword(threading.Thread):
    """An ssh agent that holds the two keys and serves them on a unix socket. Each
    sign request is counted (World.sign_requests), runs World.on_sign's hooks, and
    then is answered; with World.agent_signs_differently, the same data signs to
    a different signature each time."""

    def __init__(self, path, world):
        super().__init__(daemon=True)
        self.path = path
        self.world = world
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(path)
        self.listener.listen()
        self.listener.settimeout(0.05)
        self.stopping = threading.Event()

    def run(self):
        while not self.stopping.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    self.answer(conn)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client went away mid-answer: the fake agent's peer is gone

    def stop(self):
        self.stopping.set()
        self.join()
        self.listener.close()

    def answer(self, conn):
        head = recv_exact(conn, 4)
        if head is None:
            return  # the client closed before its request: yo was cut off
        request = recv_exact(conn, struct.unpack(">I", head)[0])
        if request is None:
            return
        answer = self.world.agent_answers.get(request[0])
        if answer == "reset":
            linger = struct.pack("ii", 1, 0)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        elif answer is not None:
            conn.sendall(answer)
        else:
            conn.sendall(ssh_string(self.reply(request)))

    def reply(self, request):
        unlocked = self.world.state["op_keys"]
        if not unlocked or request[0] == SSH_AGENTC_REQUEST_IDENTITIES:
            keys = self.world.agent_keys if unlocked else []
            body = bytes([SSH_AGENT_IDENTITIES_ANSWER]) + struct.pack(">I", len(keys))
            for blob, comment in keys:
                body += ssh_string(blob) + ssh_string(comment.encode())
            return body
        failure = bytes([SSH_AGENT_FAILURE])
        if request[0] != SSH_AGENTC_SIGN_REQUEST:
            return failure
        blob = self.field(request, 1)
        if blob != ed25519_blob(DISK_SEED):
            return failure
        data = self.field(request, 5 + len(blob))
        self.world.sign_requests += 1
        if self.world.agent_refuses_sign:
            return failure
        for hook in self.world.on_sign:
            hook()
        if self.world.agent_signs_differently:
            data += b"%d" % self.world.sign_requests
        signature = ssh_string(b"ssh-ed25519") + ssh_string(
            ed25519_sign(DISK_SEED, data)
        )
        return bytes([SSH_AGENT_SIGN_RESPONSE]) + ssh_string(signature)

    @staticmethod
    def field(buf, offset):
        (size,) = struct.unpack(">I", buf[offset : offset + 4])
        return buf[offset + 4 : offset + 4 + size]


# ------------------------------------------------------------ the world


Result = collections.namedtuple("Result", "code out err execed")


class _Exec(BaseException):
    """os.execvpe was reached: yo handed the terminal to a process."""

    def __init__(self, argv):
        super().__init__(argv)
        self.argv = argv


class _Stream(io.StringIO):
    """A run's stdin, stdout or stderr. `tty` answers isatty(), as yo's interactive
    commands ask. When a write completes a text in `watch`, a list of (text,
    callback) pairs that the World owns, its callback runs, once."""

    def __init__(self, tty, initial="", watch=()):
        super().__init__(initial)
        self.tty = tty
        self.watch = watch

    def isatty(self):
        return self.tty

    def write(self, text):
        written = super().write(text)
        said = self.getvalue()
        for entry in [entry for entry in self.watch if entry[0] in said]:
            self.watch.remove(entry)
            entry[1]()
        return written


class _Expired(BaseException):
    """The real-time limit of World.run ran out while yo was still working."""


class VirtualClock:
    """For yo's own waits: time.sleep advances an offset and returns at once,
    and monotonic reads the real clock plus that offset, so deadlines pass
    without waiting. A sleep counts for at least 20 seconds, so a deadline of
    600 seconds passes in about 30 rounds. Every other caller (subprocess's own
    timeout polling among them) sleeps for real."""

    MAX_SLEEPS = 5000
    MIN_SLEEP_SECONDS = 20

    def __init__(self):
        self.offset = 0.0
        self.sleeps = 0
        self.real = time.monotonic
        self.real_sleep = time.sleep

    def sleep(self, seconds):
        if not sys._getframe(1).f_globals.get("__name__", "").startswith("yolobox_cli"):
            return self.real_sleep(seconds)
        self.sleeps += 1
        if self.sleeps > self.MAX_SLEEPS:
            raise AssertionError("yo is polling forever")
        self.offset += max(seconds, self.MIN_SLEEP_SECONDS)

    def monotonic(self):
        return self.real() + self.offset


def default_domain(state):
    """The domain yo would have defined: libvirt/domain.xml filled as yo fills it,
    with memory in KiB, as libvirt keeps it."""
    with open(os.path.join(REPO, "libvirt", "domain.xml")) as handle:
        template = string.Template(handle.read())
    gib = state["memory"] >> 30
    text = template.substitute(
        name=BOX,
        uuid=DOMAIN_UUID,
        ssh_port=state["ssh_port"],
        guest_ssh_port=22,
        uid=FACTS["operator_uid"],
        gid=FACTS["operator_uid"],
        memory_gib=gib,
        cpus=state["cpus"],
    ).replace(
        "<memory unit='GiB'>%d</memory>" % gib,
        "<memory unit='KiB'>%d</memory>" % (state["memory"] // 1024),
    )
    return {"domain": "yolobox-" + BOX, "xml": text}


def claim_root():
    """A new, empty scratch dir named w0, w1, ... under SCRATCH."""
    number = 0
    while True:
        path = os.path.join(SCRATCH, "w%d" % number)
        try:
            os.mkdir(path)
            return path
        except FileExistsError:
            number += 1


def called_from_yo():
    """Whether a call comes from yo's code, directly or through the standard library."""
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_globals.get("__name__", "").startswith("yolobox_cli"):
            return True
        frame = frame.f_back
    return False


def fake_pw(name, uid, home):
    return types.SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=uid, pw_dir=home)


class World:
    """One host with one box: `with World("darwin") as w:` then `w.run(...)`."""

    def __init__(self, platform, forwarded_agent=False):
        if platform not in ("darwin", "linux"):
            raise ValueError("platform must be darwin or linux: %r" % platform)
        self.platform = platform
        self.forwarded_agent = forwarded_agent
        self.host_account = HOST_ACCOUNT
        # The processes yo starts: one still running is killed at exit.
        self.children = []
        self.saved = None
        self.sign_requests = 0
        self.agent_signs_differently = False
        self.on_sign = []
        self.watch = []
        # The fake agent's keys, its answers by request type (bytes, or "reset" to
        # drop the connection with a reset; the normal answer when absent) and
        # whether it refuses to sign. Also the environment yo gets.
        self.agent_keys = [
            (ed25519_blob(DISK_SEED), "yolobox-disk"),
            (ed25519_blob(OPERATOR_SEED), "yolobox-operator"),
        ]
        self.agent_answers = {}
        self.agent_refuses_sign = False
        self.env = {}
        # What urlopen answers: the body bytes, or an exception to raise. None refuses the network.
        self.download = None

    def __enter__(self):
        # The home is the scratch root itself, and the root is named w<N>, which
        # keeps HOME short enough for the unix socket paths yo and its 1Password
        # agent bind under it.
        self.start_dir = os.getcwd()
        self.root = claim_root()
        self.home = self.root
        self.bin = os.path.join(self.root, "b")
        self.fakes = os.path.join(self.root, "f")
        for path in (self.bin, self.fakes, os.path.join(self.root, "g")):
            os.makedirs(path)
        self._write_stub()
        self._init_state()
        self._seed_cache()
        self.clock = VirtualClock()
        self.agent = None
        if not self.forwarded_agent:
            self.agent = OnePassword(self.agent_socket_path(), self)
            self.agent.start()
        self._saved_modules = {
            name: module
            for name, module in sys.modules.items()
            if name == "yolobox_cli" or name.startswith("yolobox_cli.")
        }
        for name in self._saved_modules:
            del sys.modules[name]
        with self._compiled_cache(), mock.patch.object(sys, "platform", self.platform):
            self.cli = importlib.import_module("yolobox_cli.cli")
        return self

    def broker_pids(self):
        """{pid: broker dir} of this world's brokers. A broker forks away from the
        process yo started, so only its command line finds it."""
        listing = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True
        ).stdout
        found = {}
        for line in listing.splitlines():
            pid, _, command = line.strip().partition(" ")
            _, mark, rest = command.partition("aws-broker --dir " + self.root + "/")
            if mark:
                found[int(pid)] = os.path.join(self.root, rest.split(" --")[0])
        return found

    def _kill_brokers(self):
        for pid, directory in self.broker_pids().items():
            os.kill(pid, signal.SIGKILL)
            # Freed once it is gone; restore() may have taken the file away.
            with contextlib.suppress(FileNotFoundError):
                with open(os.path.join(directory, "broker.lock"), "rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait()
        if any(str(child.args[0]).endswith("aws-broker") for child in self.children):
            self._kill_brokers()
        if self.agent is not None:
            self.agent.stop()
        for name in [n for n in sys.modules if n.startswith("yolobox_cli")]:
            del sys.modules[name]
        sys.modules.update(self._saved_modules)
        if self.saved is not None:
            shutil.rmtree(os.path.dirname(self.saved))
        # A test may have moved into the scratch dir, which then cannot be removed whole.
        os.chdir(self.start_dir)
        shutil.rmtree(self.root)
        return False

    @staticmethod
    @contextlib.contextmanager
    def _compiled_cache():
        """The package is compiled once into REPO/.pycache, not on every test."""
        saved = sys.pycache_prefix, sys.dont_write_bytecode
        sys.pycache_prefix, sys.dont_write_bytecode = PYCACHE, False
        try:
            yield
        finally:
            sys.pycache_prefix, sys.dont_write_bytecode = saved

    # -- setup ------------------------------------------------------

    def _write_stub(self):
        """The tools are one stub that imports fake_tool from a cached .pyc, so a
        call costs an interpreter start and no compile."""
        stub = os.path.join(self.fakes, "tool")
        with open(stub, "w") as handle:
            handle.write(
                "#!%s -IS\n"
                "import sys\n"
                "sys.path.insert(0, %r)\n"
                "sys.pycache_prefix = %r\n"
                "import fake_tool\n"
                "fake_tool.main()\n" % (sys.executable, TESTS, PYCACHE)
            )
        os.chmod(stub, 0o755)
        for name in TOOL_NAMES:
            os.symlink(stub, os.path.join(self.bin, name))
        for name in ("sh", "env", "tar", "false"):
            os.symlink(shutil.which(name), os.path.join(self.bin, name))
        # The broker is a script that starts with `env python3`.
        os.symlink(sys.executable, os.path.join(self.bin, "python3"))

    def checkpoint(self):
        """Keep the scratch home as it is now, for restore() to put back. The bin
        dir and the agent's socket (whose directory is kept) are not copied."""
        self.saved = os.path.join(claim_root(), "saved")
        shutil.copytree(self.root, self.saved, ignore=self._not_copied)

    def restore(self):
        """Put the scratch home back as checkpoint() saw it, so that one world can
        run many cases from the same box. The bin dir, the agent's socket and the
        fakes' stub and lock stay where they are; the clock starts again."""
        socket_top = os.path.relpath(self.agent_socket_path(), self.root)
        keep = {"b", socket_top.split(os.sep)[0], "f"}
        self._match(self.root, self.saved, keep)
        self._match(self.fakes, os.path.join(self.saved, "f"), set(FAKES_KEPT))
        self.clock = VirtualClock()

    def _not_copied(self, directory, names):
        out = []
        for name in names:
            path = os.path.join(directory, name)
            if (directory == self.root and name == "b") or stat.S_ISSOCK(
                os.lstat(path).st_mode
            ):
                out.append(name)
        return out

    @staticmethod
    def _match(target, source, keep):
        """Make target's entries match source's, except the names in keep."""
        for name in os.listdir(target):
            path = os.path.join(target, name)
            if name in keep:
                continue
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
        for name in os.listdir(source):
            origin, path = os.path.join(source, name), os.path.join(target, name)
            if name in keep:
                continue
            if os.path.isdir(origin) and not os.path.islink(origin):
                shutil.copytree(origin, path, symlinks=True)
            else:
                shutil.copy2(origin, path, follow_symlinks=False)

    def remove_tool(self, name):
        """Take a tool off PATH, so that shutil.which finds none."""
        os.remove(os.path.join(self.bin, name))

    def _seed_cache(self):
        """A linux box is created from the seed image, which yo checks by digest:
        here a few marker bytes that the patched sha512 pins."""
        cache = os.path.join(self.home, ".cache", "yolobox")
        os.makedirs(cache)
        with open(os.path.join(cache, SEED_IMAGE_NAME), "wb") as handle:
            handle.write(SEED_MARKER)

    def agent_socket_path(self):
        if self.platform == "darwin":
            return os.path.join(
                self.home,
                "Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock",
            )
        return os.path.join(self.home, ".1password/agent.sock")

    def _init_state(self):
        state = {
            "name": BOX,
            "domain": "",
            "facts": FACTS,
            "exists": False,
            "power": "off",
            "stage": "none",
            "encrypted": False,
            "encrypting": False,
            "ask_pending": False,
            "memory": 4 << 30,
            "cpus": 4,
            "disk": 40 << 30,
            "bootstrapped": False,
            "built": "seed",
            "booted": "seed",
            "xml": "",
            "volumes": {},
            "ssh_port": FACTS["ssh_local_port"],
            "lima_config": LIMA_CONFIG,
            # The pid of the host agent a broker watches: this process, alive for a test.
            "host_agent_pid": os.getpid(),
            "listener": "vm",
            "op_keys": True,
            "agent_login": True,
            "master": False,
            "forwards": [],
            "guest_removed": [],
            "events": [],
            "faults": [],
            "interrupts": [],
            "hangs": [],
            "unit_failed": False,
            "afters": [],
            "drops": [],
            "port_banner": "",
            "herdr_machines": [],
            "guest_home": os.path.join(self.root, "g"),
            "guest_files": {},
            "guest_tar": None,
            "root_fs": 40 << 30,
            "root_used": 2 << 30,
            "rebuild_busy": False,
            "resolver_label": SELINUX_LABEL,
            "disk_key_digest": hashlib.sha256(passphrase_for_disk()).hexdigest(),
            "host_key_lines": host_key_lines(),
            "foreign_host_key": host_key_b64(FOREIGN_SEED),
            "op_key_line": "256 SHA256:fake ssh-ed25519 %s yolobox-operator (ED25519)"
            % host_key_b64(OPERATOR_SEED),
        }
        self._with_state(lambda current: current.update(state))

    def _with_state(self, change):
        return fake_tool.with_state(self.fakes, change)

    @property
    def state(self):
        return self._with_state(lambda state: state)

    @property
    def events(self):
        return [entry["event"] for entry in self.state["events"]]

    def event_log(self):
        return self.state["events"]

    def box(self, **fields):
        """Set the box's facts. A stopped box has no stage. Setting `bootstrapped`
        sets the generation it boots: the bootstrapped one, or the seed's."""

        def change(state):
            if "bootstrapped" in fields:
                state["built"] = state["booted"] = (
                    "yolobox" if fields["bootstrapped"] else "seed"
                )
            if (
                fields.get("exists")
                and self.platform == "linux"
                and not state["domain"]
            ):
                state.update(default_domain(state))
                state["volumes"]["yolobox-%s.qcow2" % BOX] = {
                    "capacity": state["disk"],
                    "allocation": 0,
                }
            state.update(fields)
            if state["power"] == "off":
                state["stage"] = "none"
                state["ask_pending"] = False

        self._with_state(change)
        if "encrypted" in fields:
            record = os.path.join(self.instance_dir(), "encrypted")
            if fields["encrypted"]:
                os.makedirs(self.instance_dir(), exist_ok=True)
                open(record, "w").close()
            elif os.path.exists(record):
                os.remove(record)
        if fields.get("exists"):
            os.makedirs(self.instance_dir(), exist_ok=True)
            if self.platform == "linux":
                volume = os.path.join(self.instance_dir(), "disk-volume")
                with open(volume, "w") as handle:
                    handle.write("built\n")

    def instance_dir(self):
        """The box's instance directory, where yo keeps its pin and its files."""
        if self.platform == "darwin":
            return os.path.join(self.home, ".lima", BOX)
        return os.path.join(self.home, ".local", "state", "yolobox", "instances", BOX)

    def rekey(self):
        """The box's sshd gets a new host key, as after a reinstall."""
        self.box(host_key_lines="ssh-ed25519 %s\n" % host_key_b64(REKEY_SEED))

    def remote(self, **fields):
        """The remote box of ssh://user@host:port: its own banner, key, bootstrapped
        flag and reachability. The defaults are a bootstrapped, reachable box."""
        record = {
            "host": "box.example.test",
            "port": 22,
            "banner": "stage2",
            "host_key_lines": host_key_lines(),
            "bootstrapped": True,
            "agent_login": True,
            "reachable": True,
        }
        record.update(fields)
        self._with_state(lambda state: state.update(remote=record))

    def _arm(self, key, tool, match, **more):
        entry = dict(more, tool=tool, match=match)
        self._with_state(lambda state: state.setdefault(key, []).append(entry))

    def fail(self, tool, match, code, err, out=""):
        """The next call of `tool` whose words contain `match` answers once with
        this exit code, stdout and stderr, and changes nothing else."""
        self._arm("faults", tool, match, code=code, out=out, err=err)

    def interrupt(self, tool, match):
        """After the next call of `tool` whose words contain `match` has done its
        work, the process running yo gets KeyboardInterrupt."""
        self._arm("interrupts", tool, match)

    def after(self, tool, match, **fields):
        """After the next call of `tool` whose words contain `match` has done its
        work, the box's facts become `fields`; the call's answer is kept."""
        self._arm("afters", tool, match, fields=fields)

    def hang(self, tool, match):
        """The next call of `tool` whose words contain `match` never ends."""
        self._arm("hangs", tool, match)

    def drop_answer(self, tool, match):
        """The next call of `tool` whose words contain `match` does its work, but
        its answer is lost: ssh exits 255 and prints a closed connection."""
        self._arm("drops", tool, match)

    def lock_probe(self, tool, match):
        """Each call of `tool` whose words contain `match` records an event saying
        whether the box lock was free while that call ran."""
        self._arm("lock_probes", tool, match)

    def guest_stream(self, tar_bytes):
        """The next `tar` of the guest answers with these bytes, not the guest home."""
        path = os.path.join(self.fakes, "guest.tar")
        with open(path, "wb") as handle:
            handle.write(tar_bytes)
        self._with_state(lambda s: s.update(guest_tar=path))

    def fzf(self, answer):
        """What the fake fzf answers: "cancel" (exit 130), a word that the first
        matching line is picked by, or None for no match (exit 1)."""
        self._with_state(lambda s: s.update(fzf=answer))

    @contextlib.contextmanager
    def box_locked(self, until=None):
        """Hold the box's lock from another process, as a second yo would, until
        the block ends, or until a run of yo writes `until` to its stderr: then the
        holder lets go at once, in that write, and yo's wait for the lock goes on."""
        path = os.path.join(self.home, ".local", "state", "yolobox", BOX + ".box.lock")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        holder = subprocess.Popen(
            [sys.executable, "-IS", "-c", LOCK_HOLDER, path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        released = []

        def release():
            if not released:
                released.append(True)
                holder.stdin.close()
                holder.wait()

        watch = (until, release)
        try:
            if holder.stdout.readline() != b"locked\n":
                raise AssertionError("the lock holder did not take %s" % path)
            if until is not None:
                self.watch.append(watch)
            yield
        finally:
            if watch in self.watch:
                self.watch.remove(watch)
            release()
            holder.stdout.close()

    def _log(self, name):
        path = os.path.join(self.fakes, name)
        if not os.path.exists(path):
            return ""
        with open(path) as handle:
            return handle.read()

    def steps(self):
        """The state-changing calls of the last run, as [tool, *argv] lists."""
        lines = self._log("steps.log").splitlines()
        return [eval(line, {"__builtins__": {}}, {}) for line in lines]

    def argv_log(self):
        return self._log("argv.log")

    # -- running yo -------------------------------------------------

    def banner(self, host=None):
        """The ssh banner the port sends now, or None for a refused connection."""
        state = self.state
        remote = state.get("remote")
        if remote and host == remote["host"]:
            if not remote["reachable"]:
                return None
            return BANNERS.get(remote["banner"])
        if state["port_banner"]:
            return BANNERS[state["port_banner"]]
        if state["listener"] == "foreign":
            return BANNERS["initrd"]
        if state["power"] != "running":
            return None
        return BANNERS.get(state["stage"])

    def _fake_create_connection(self, address, timeout=None, *args, **kwargs):
        local_error = self.state.get("connect_errno")
        if local_error:
            raise OSError(local_error, os.strerror(local_error))
        banner = self.banner(address[0])
        if banner is None:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        ours, theirs = socket.socketpair()
        theirs.sendall(banner)
        theirs.close()
        return ours

    def _fake_open(self, file, *args, **kwargs):
        if isinstance(file, str) and file in ROUTED_FILES:
            routed = ROUTED_FILES[file]
            if isinstance(routed, OSError):
                raise routed
            return io.StringIO(routed)
        return self._real_open(file, *args, **kwargs)

    def _fake_urlopen(self, url, *args, **kwargs):
        if self.download is None:
            return _no_network(url)
        if isinstance(self.download, BaseException):
            raise self.download
        return io.BytesIO(self.download)

    def _fake_execvpe(self, file, argv, env):
        raise _Exec(list(argv))

    def _fake_getpwuid(self, uid):
        return fake_pw(self.host_account, HOST_UID, self.home)

    def _fake_getpwnam(self, name):
        if name != VM_USER:
            raise KeyError(name)
        return fake_pw(VM_USER, VM_UID, self.home)

    def _fake_getxattr(self, path, attribute, *args, **kwargs):
        if attribute != "security.selinux":
            raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))
        if self.state["resolver_label"] is None:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return (self.state["resolver_label"] + "\0").encode()

    @contextlib.contextmanager
    def _patched(self):
        self._real_open = open
        environ = {
            "PATH": self.bin,
            "HOME": self.home,
            "USER": HOST_ACCOUNT,
            # The real ssh and false, which the fake ssh runs for -G.
            "YOLOBOX_TEST_SSH": REAL_SSH,
            "YOLOBOX_TEST_FALSE": REAL_FALSE,
        }
        if self.forwarded_agent:
            environ["SSH_AUTH_SOCK"] = os.path.join(self.home, ".ssh", "agent.sock")
            environ["SSH_CONNECTION"] = "192.0.2.10 50022 192.0.2.20 22"
        environ.update(self.env)
        patches = [
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(sys, "platform", self.platform),
            mock.patch.object(time, "sleep", self.clock.sleep),
            mock.patch.object(time, "monotonic", self.clock.monotonic),
            mock.patch.object(
                socket, "create_connection", self._fake_create_connection
            ),
            mock.patch("pwd.getpwuid", self._fake_getpwuid),
            mock.patch("pwd.getpwnam", self._fake_getpwnam),
            mock.patch.object(os, "cpu_count", return_value=HOST_CPUS),
            mock.patch.object(os, "getxattr", self._fake_getxattr, create=True),
            mock.patch.object(hashlib, "sha512", _Sha512),
            mock.patch.object(urllib.request, "urlopen", self._fake_urlopen),
            mock.patch("builtins.open", self._fake_open),
            mock.patch.object(os, "execvpe", self._fake_execvpe),
            mock.patch.object(subprocess, "Popen", self._tracked_popen()),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def _tracked_popen(self):
        world, children = self, self.children

        class Tracked(subprocess.Popen):
            def __init__(self, args, *rest, **kwargs):
                # Counted before the start: the command may take its hang at once.
                self.armed_hangs = world.hangs_matching(args)
                super().__init__(args, *rest, **kwargs)
                children.append(self)

            def wait(self, timeout=None):
                self.expire_a_hang(timeout)
                return super().wait(timeout)

            def communicate(self, input=None, timeout=None):
                self.expire_a_hang(timeout)
                return super().communicate(input, timeout)

            def expire_a_hang(self, timeout):
                """When yo's call with `timeout` waits on a hung command, the world's
                clock takes the timeout, and nothing is killed here. Until the fake
                takes the hang the command runs for real, so this polls the process
                in short real steps."""
                if timeout is None or not self.armed_hangs or not called_from_yo():
                    return
                while self.poll() is None:
                    if world.hangs_matching(self.args) < self.armed_hangs:
                        world.clock.offset += timeout
                        raise subprocess.TimeoutExpired(self.args, timeout)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        super().wait(REAL_WAIT_STEP_SECONDS)

        return Tracked

    def hangs_matching(self, argv):
        """How many armed hangs the call argv takes: fake_tool matches the tool's
        name and a substring of the words that follow it."""
        if not isinstance(argv, (list, tuple)):
            return 0
        tool, words = os.path.basename(argv[0]), " ".join(argv[1:])
        return len(
            [
                entry
                for entry in self.state["hangs"]
                if entry["tool"] == tool and entry["match"] in words
            ]
        )

    @contextlib.contextmanager
    def _captured_fds(self, sinks):
        """Descriptors 1 and 2 to files, so what a child process writes (a tool's
        own stderr, which yo lets through) lands in the result too."""
        sys.stdout.flush()
        sys.stderr.flush()
        saved = [os.dup(1), os.dup(2)]
        try:
            for fd, sink in zip((1, 2), sinks):
                os.dup2(sink.fileno(), fd)
            yield
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])

    def run(self, *argv, stdin=None, tty=False):
        """yo with argv, as the shell would run it: the exit code, what it wrote
        to stdout and stderr (Python's and its children's), and the argv it
        would exec, if it execed one. yo gets RUN_LIMIT_SECONDS of its own CPU time,
        which machine load does not change; past that, or past the wall-clock
        backstop, the test fails with the calls yo made."""
        out, err = _Stream(tty), _Stream(tty, watch=self.watch)
        code = execed = None
        armed = bool(self.state["interrupts"])
        steps_path = os.path.join(self.fakes, "steps.log")
        if os.path.exists(steps_path):
            os.remove(steps_path)
        with tempfile.TemporaryFile() as fd_out, tempfile.TemporaryFile() as fd_err:
            with self._patched(), self._captured_fds((fd_out, fd_err)):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    saved_stdin, sys.stdin = sys.stdin, _Stream(tty, stdin or "")
                    try:
                        code = self._entry_within(list(argv))
                    except _Exec as stop:
                        execed = stop.argv
                    except SystemExit as stop:
                        code = stop.code
                    except KeyboardInterrupt:
                        if not armed:
                            raise
                        code = 130
                    finally:
                        sys.stdin = saved_stdin
            fd_out.seek(0)
            fd_err.seek(0)
            said_out = out.getvalue() + fd_out.read().decode("utf-8", "replace")
            said_err = err.getvalue() + fd_err.read().decode("utf-8", "replace")
        unmet = self.unmet()
        if unmet:
            raise AssertionError(
                "these armed calls never came, so the test checked nothing: %s\n"
                "argv:\n%s" % (", ".join(unmet), self.argv_log())
            )
        return Result(code, said_out, said_err, execed)

    def unmet(self):
        """The one-shot entries (faults, drops, interrupts, afters) that no call of
        the last run matched. A fault that never fires leaves a test passing on
        nothing, so run() refuses to return with any."""
        state = self.state
        found = []
        for key in ("faults", "drops", "interrupts", "afters", "hangs"):
            for entry in state[key]:
                found.append("%s %s %r" % (key[:-1], entry["tool"], entry["match"]))
        return found

    def _entry_within(self, argv):
        def expired(signum, frame):
            raise _Expired()

        previous = {
            signum: signal.signal(signum, expired)
            for signum in (signal.SIGVTALRM, signal.SIGALRM)
        }
        # Another test module may have replaced SIGINT's handler; an interrupt
        # of yo must raise KeyboardInterrupt, as it does for a terminal.
        previous_int = signal.signal(signal.SIGINT, signal.default_int_handler)
        # yo's exec sets SIGPIPE to its default; the run must not leave it so.
        previous_pipe = signal.getsignal(signal.SIGPIPE)
        signal.setitimer(signal.ITIMER_VIRTUAL, RUN_LIMIT_SECONDS)
        signal.setitimer(signal.ITIMER_REAL, RUN_BACKSTOP_SECONDS)
        try:
            return self.cli.entry(argv)
        except _Expired:
            raise AssertionError(
                "yo ran past %d s of its own CPU time or %d s of real time: it waited "
                "for something it should not have.\nargv:\n%s"
                % (RUN_LIMIT_SECONDS, RUN_BACKSTOP_SECONDS, self.argv_log())
            ) from None
        finally:
            signal.setitimer(signal.ITIMER_VIRTUAL, 0)
            signal.setitimer(signal.ITIMER_REAL, 0)
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGPIPE, previous_pipe)


LOCK_HOLDER = """
import fcntl, sys
with open(sys.argv[1], "a+") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    sys.stdout.write("locked\\n")
    sys.stdout.flush()
    sys.stdin.read()
"""
