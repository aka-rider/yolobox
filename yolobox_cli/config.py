"""Constants shared across modules, and the version and host OS of this run."""

from __future__ import annotations

import re
import sys

from . import common
from .ui import YoError

# Where yo is installed, and the facts shipped beside it (common reads both).
SCRIPT_DIR = common.SCRIPT_DIR
FACTS = common.FACTS


# Rewritten at build time: nix substituteInPlace, Homebrew inreplace.
YO_VERSION = "dev"
# The commit this yo was built from, rewritten by nix alone (flake.nix passes
# self.rev; a dirty tree has none and stays "dev"). Brew builds from a release
# tarball with no git metadata, so a brew yo keeps "dev" here and builds its
# release tag instead (release.own_release_ref).
YO_SOURCE_REV = "dev"
# The yo the ssh config's hook runs, rewritten at build time to a path that
# outlives an upgrade of this one: brew's opt link, nix's wrapper. Empty here,
# so a checkout runs its own launcher (sshconfig.hook_launcher).
YO_LAUNCHER = ""

# The ssh host key types the guest's sshd generates and serves (ssh-keygen -t
# names, whose public-key lines read "ssh-<type>"), and the only ones yo pins:
# the box declares exactly these as services.openssh.hostKeys, so a type that
# a newer OpenSSH adds to its defaults is neither served nor read.
SSH_HOST_KEY_TYPES = FACTS["ssh_host_key_types"]

DEFAULT_INSTANCE = FACTS["default_instance"]
# One DNS label (RFC 1123, lowercase); the flake matches the same pattern against
# YOLOBOX_HOSTNAME. fullmatch only.
HOSTNAME_LABEL_RE = re.compile(FACTS["hostname_label_re"])

# The operator's uid inside the guest on every host: lima-init's cidata account.
OPERATOR_GUEST_UID = FACTS["operator_uid"]
# What the operator's guest home adds to the account name: /home/<name>.guest.
OPERATOR_HOME_SUFFIX = FACTS["operator_home_suffix"]
# The shape of the operator's account name, which reaches sshd config, tmpfiles
# rules and shell scripts in the box; the box asserts the same pattern at eval
# time, and operator_account() refuses the name on the host first.
OPERATOR_ACCOUNT_RE = re.compile(FACTS["operator_account_re"])
# The words the box's stage-2 sshd and its initrd's sshd append to their SSH
# banners, so yo tells them, and the seed image's unmarked sshd, apart without
# logging in, and never offers a stage 2 a user it rejects.
STAGE2_SSH_BANNER_MARK = FACTS["stage2_ssh_banner_mark"]
INITRD_SSH_BANNER_MARK = FACTS["initrd_ssh_banner_mark"]
# yo's two ssh config files in each instance directory, written together
# (sshconfig.write_ssh_config): the one ~/.ssh/config includes, which herdr,
# editors and a bare ssh read and which holds the hook that declares the
# forwards, and the one every ssh yo runs reads (-F), without the hook. Lima
# rewrites its own `ssh.config` there on every start, so neither is that.
USER_SSH_CONFIG = "user.ssh.config"
YO_SSH_CONFIG = "yo.ssh.config"
# The directory, relative to $HOME, of the instance directories that libvirt's
# boxes and every box on another host have, on every host OS. Lima's own are
# in ~/.lima.
STATE_INSTANCES_DIR = ".local/state/yolobox/instances"
# The one ~/.ssh/config line that reaches every machine on both hosts: libvirt's
# instance files and Lima's. An Include applies only to the Host or Match block
# it follows, so it belongs above the first one (ssh_config_reaches_box()).
SSH_CONFIG_INCLUDE_LINE = "Include %s %s" % (
    "~/%s/*/%s" % (STATE_INSTANCES_DIR, USER_SSH_CONFIG),
    "~/.lima/*/" + USER_SSH_CONFIG,
)
AGENT_USER = FACTS["agent_user"]


def operator_account(username: str) -> str:
    """The guest account the box creates for the operator, checked."""
    if not OPERATOR_ACCOUNT_RE.fullmatch(username):
        raise YoError(
            "the account name %r cannot name the operator's account in the "
            "box: it must match %s" % (username, OPERATOR_ACCOUNT_RE.pattern)
        )
    if username == AGENT_USER:
        raise YoError(
            "the operator's account is named %r, which is the box's agent account; "
            "the operator needs a different name" % AGENT_USER
        )
    return username


AGENT_HOME = FACTS["agent_home"]
HELPER = "yolobox-guest"
# What the box's build stamps; a box without it is not bootstrapped yet.
VERSION_STAMP = FACTS["version_stamp"]
# EX_USAGE (sysexits.h): the command cannot do what was asked on this host, and
# what the guest script answers an unknown subcommand with.
USAGE_EXIT = FACTS["usage_exit"]
SSH_UNREACHABLE = 255
# The hidden command the ssh config runs before an ssh to the box.
ENSURE_FORWARDS_COMMAND = "_ensure-forwards"
# The commands that act on the VM itself: for a box on another host, only its
# host can run them.
HOST_ONLY_COMMANDS = ("down", "bootstrap", "disk-grow", "port", "status")

OP_GUEST_SOCK = FACTS["op_guest_sock"]
AWS_BROKER_GUEST_SOCK = FACTS["aws_broker_guest_sock"]
AGENT_AWS_BROKER_SOCK = FACTS["agent_aws_broker_sock"]
# Where lima's hostagent listens on the Mac for the default instance.
SSH_LOCAL_PORT = FACTS["ssh_local_port"]
# The unit that loads the guest's egress table.
EGRESS_UNIT = FACTS["egress_unit"]
# The unit that fails when the DHCP lease brought no nameserver.
NETWORK_READY_UNIT = FACTS["network_ready_unit"]

# The encrypted root: the partition and the name it is opened under. The
# passphrase is derived from a 1Password-held key (luks_passphrase) and never stored.
LUKS_DEVICE = FACTS["luks_device"]
LUKS_MAPPER = FACTS["luks_mapper"]

# Title of the Ed25519 "SSH Key" item in 1Password that unlocks the disk.
LUKS_KEY_ITEM = "yolobox-disk"
# Title of the item whose public key is the operator's login to a box.
OPERATOR_KEY_ITEM = "yolobox-operator"
# What yo tells the operator while 1Password's agent is up and lists no key.
NO_KEY_NOTICE = "1Password lists no key — unlock 1Password"

# The guest's proxies of the forwarded sockets: each a socket unit, started by
# a path unit of the same name once its forward exists.
OP_AGENT_PROXY_UNIT = FACTS["op_agent_proxy_unit"]
AWS_BROKER_PROXY_UNIT = FACTS["aws_broker_proxy_unit"]
PROXY_UNITS = (OP_AGENT_PROXY_UNIT, AWS_BROKER_PROXY_UNIT)


# The host OS as sys.platform spells it: the one place yo asks. main() turns it
# into a driver with driver_for(), and nothing else looks at the host OS.
HOST_PLATFORM = sys.platform

LOOPBACK = "127.0.0.1"

MAX_PORT = 65535

KIB = 1024
MIB = 1024 * KIB
GIB = 1024 * MIB

# The smallest box `yo up --memory/--disk` creates, and why. The reasons are
# printed with a refused flag. The memory floor is measured: the first
# bootstrap's nix peaks at 1.78 GB, before the box has a swapfile.
MIN_MEMORY_GIB = 4
MIN_MEMORY_WHY = (
    "the box builds its own system, and with less the nix evaluator is OOM-killed "
    "during the first bootstrap, before the box has a swapfile"
)
MIN_DISK_GIB = 40
MIN_DISK_WHY = (
    "the box holds a 16 GiB swapfile plus the nix store of its first build, and "
    "a smaller disk fills up"
)

# Modes of the files yo writes: the owner alone, or world-readable (no secrets).
FILE_MODE_PRIVATE = 0o600
FILE_MODE_READABLE = 0o644
