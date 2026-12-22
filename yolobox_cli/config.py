"""Constants that more than one module reads, and this yo's version."""

from __future__ import annotations

import re

from .common import FACTS
from .ui import YoError


# Rewritten at build time: nix substituteInPlace, Homebrew inreplace.
YO_VERSION = "dev"
# The commit this yo was built from, rewritten by nix alone: a dirty tree has none,
# and brew builds from a release tarball.
YO_SOURCE_REV = "dev"
# The yo the ssh config's hook runs, rewritten at build time to a path that
# outlives an upgrade: brew's opt link, nix's wrapper.
YO_LAUNCHER = ""

# The only host key types the box serves (services.openssh.hostKeys) and yo pins.
SSH_HOST_KEY_TYPES = FACTS["ssh_host_key_types"]
DEFAULT_INSTANCE = FACTS["default_instance"]
# The words the box's stage-2 sshd and its initrd's sshd append to their SSH
# banners, which tell them, and the seed image's unmarked one, apart without a login.
STAGE2_SSH_BANNER_MARK = FACTS["stage2_ssh_banner_mark"]
INITRD_SSH_BANNER_MARK = FACTS["initrd_ssh_banner_mark"]

# yo's two ssh config files in each instance directory: the one ~/.ssh/config
# includes, with the hook that declares the forwards, and the one every ssh yo
# runs reads (-F). Lima rewrites its own `ssh.config` there, so neither is that.
USER_SSH_CONFIG = "user.ssh.config"
YO_SSH_CONFIG = "yo.ssh.config"
# Under $HOME: the instance directories of libvirt's boxes and of remote ones.
STATE_INSTANCES_DIR = ".local/state/yolobox/instances"
# One line reaches every machine on both hosts. It belongs above the first Host
# or Match block, which an Include would otherwise apply to.
SSH_CONFIG_INCLUDE_LINE = (
    f"Include ~/{STATE_INSTANCES_DIR}/*/{USER_SSH_CONFIG} ~/.lima/*/{USER_SSH_CONFIG}"
)

AGENT_USER = FACTS["agent_user"]
AGENT_HOME = FACTS["agent_home"]
OPERATOR_ACCOUNT_RE = re.compile(FACTS["operator_account_re"])


def operator_account(username: str) -> str:
    """The guest account the box creates for the operator, checked: the name
    reaches sshd config, tmpfiles rules and shell scripts in the box."""
    if not OPERATOR_ACCOUNT_RE.fullmatch(username):
        raise YoError(
            f"the account name {username!r} cannot name the operator's account in the "
            f"box: it must match {OPERATOR_ACCOUNT_RE.pattern}"
        )
    if username in (AGENT_USER, "root"):
        raise YoError(
            "the operator's account is named %r, which is the box's %s account; "
            "the operator needs a different name"
            % (username, "agent" if username == AGENT_USER else "root")
        )
    return username


HELPER = "yolobox-guest"
SSH_UNREACHABLE = 255
# The hidden command the ssh config runs before an ssh to the box.
ENSURE_FORWARDS_COMMAND = "_ensure-forwards"
LUKS_DEVICE = FACTS["luks_device"]
# Title of the Ed25519 "SSH Key" item in 1Password that unlocks the disk.
LUKS_KEY_ITEM = "yolobox-disk"
NO_KEY_NOTICE = "1Password lists no key — unlock 1Password"

LOOPBACK = "127.0.0.1"
MAX_PORT = 65535
KIB = 1024
GIB = KIB**3
# The smallest box `yo up --memory` creates, measured: the first bootstrap's nix
# peaks at 1.78 GB before the box has a swapfile.
MIN_MEMORY_GIB = 4
# Mode of the files yo writes for the owner alone.
FILE_MODE_PRIVATE = 0o600
