"""The ssh config files yo writes per machine and the Include line in the user's own config."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import sys
from dataclasses import dataclass
from typing import List

from . import common, proc, state, ui
from .config import (
    AGENT_USER,
    ENSURE_FORWARDS_COMMAND,
    FILE_MODE_PRIVATE,
    SCRIPT_DIR,
    SSH_CONFIG_INCLUDE_LINE,
    SSH_HOST_KEY_TYPES,
    STATE_INSTANCES_DIR,
    YO_LAUNCHER,
)
from .driver import BrokenInstance, SshAddress, SshFacts
from .ui import YoError


# The ssh options of every probe of the initrd's sshd.
SSH_CONNECT_TIMEOUT_SECONDS = 5
SSH_ALIVE_INTERVAL_SECONDS = 15
STAGE2_CONNECT_TIMEOUT_SECONDS = 30
STAGE2_ALIVE_COUNT_MAX = 8


# A public host key, as the guest's sshd writes it: the key type of one of
# the host keys the box declares (SSH_HOST_KEY_TYPES, read by guest.py from
# exactly those files) and its base64 blob. The fetch runs in the guest's
# shell, so the text is whatever answered. A known_hosts marker
# (@cert-authority, @revoked) or a second host pattern must not land in the
# file yo trusts later, and a line that is not a host key fails the fetch.
HOST_KEY_TYPE_RE = re.compile(
    "ssh-(?:%s)" % "|".join(re.escape(t) for t in SSH_HOST_KEY_TYPES)
)
HOST_KEY_BLOB_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")


# A value ssh's config parser and its token expansion both read as itself.
SSH_PLAIN_RE = re.compile(r"[A-Za-z0-9@+=:,./_-]*")

# A word that every OpenSSH and the shell read in a Match exec as itself.
HOOK_PLAIN_RE = re.compile(r"[A-Za-z0-9@%+=:,./_-]+")


def ssh_opt(key: str, value: str) -> List[str]:
    """`-o key=value` for ssh's command line. ssh reads an -o argument as a
    config line, so a value that is not plain goes through quoted(), as in the
    config files."""
    if not SSH_PLAIN_RE.fullmatch(value):
        value = quoted(value)
    return ["-o", "%s=%s" % (key, value)]


def ssh_expanded(value: str) -> str:
    """`value` as ssh reads it back after expanding its tokens: a `%` spelled
    `%%`. Every value yo hands ssh that ssh expands is a path or a name, and a
    `$HOME` with a `%` would otherwise name another file, or fail as an
    unknown token. ssh also expands `${NAME}` to an environment variable and
    has no escape for it, so a value holding `${` is refused."""
    if "${" in value:
        raise YoError(
            "%r cannot be passed to ssh: ssh reads ${ as the start of an "
            "environment variable" % value
        )
    return value.replace("%", "%%")


def quoted(value: str) -> str:
    """A value as an ssh config line or an -o argument takes it: its tokens
    escaped (ssh_expanded), double-quoted, since a blank would end it, and a
    backslash doubled, since ssh reads `\\\\`, `\\'` and `\\"` inside the
    quotes as escapes. ssh expands tokens in every keyword yo quotes. A double
    quote is refused, so no value needs that last escape, and so is a control
    character, which no line can hold."""
    if '"' in value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise YoError(
            "%r cannot be written into an ssh config: it holds a double quote or a "
            "control character" % value
        )
    return '"%s"' % ssh_expanded(value).replace("\\", "\\\\")


def forward_path(path: str) -> str:
    """A unix socket path as one side of an ssh forward spec: tokens escaped
    (ssh_expanded), and in brackets, since a `:` ends the side. A `]` would
    end the brackets, so it is refused."""
    if "]" in path:
        raise YoError("%r cannot be forwarded by ssh: it holds a ]" % path)
    return "[%s]" % ssh_expanded(path)


def ssh_logged(text: str) -> str:
    """`text` as ssh's -v log shows it under LC_ALL=C, which proc.run sets for
    every tool: a backslash doubled, a byte past ASCII in octal. OpenSSH's log
    runs every line through strnvis (VIS_SAFE | VIS_OCTAL), which would keep a
    UTF-8 character whole in a UTF-8 locale."""

    def shown(byte: int) -> str:
        if byte == ord("\\"):
            return "\\\\"
        if byte < 0x80:
            return chr(byte)
        return "\\%03o" % byte

    return "".join(shown(byte) for byte in text.encode("utf-8", "surrogateescape"))


def host_block(host: str, facts: SshFacts, user: str, control_path: str) -> List[str]:
    """One Host block: every keyword set, so nothing a user's own ~/.ssh/config
    says after the Include line changes how yo's roles connect."""
    return [
        "Host %s" % host,
        "  Hostname %s" % facts.host,
        "  Port %d" % facts.port,
        "  User %s" % user,
        # A user's own Host block for this alias must not reroute the roles.
        "  ProxyJump none",
        "  ProxyCommand none",
        "  IdentityFile %s" % quoted(facts.identity_file),
        "  IdentityAgent %s" % quoted(facts.identity_agent),
        "  IdentitiesOnly yes",
        "  BatchMode yes",
        "  PreferredAuthentications publickey",
        "  PasswordAuthentication no",
        "  KbdInteractiveAuthentication no",
        "  GSSAPIAuthentication no",
        "  AddKeysToAgent no",
        # Only `yo ssh` forwards an agent, by its own command line.
        "  ForwardAgent no",
        "  Compression no",
        "  ControlMaster auto",
        "  ControlPath %s" % quoted(control_path),
        "  ControlPersist yes",
        # The pin: accept-new learns the key on first use when
        # ensure_guest_known_hosts has not stored one yet. It is keyed on the
        # machine's name, never on the port, which can change: a pin ssh
        # cannot find is a key learned anew from whatever answers the new port.
        # Both blocks name the one alias, so one pin serves both.
        "  HostKeyAlias %s" % state.box.vm_host,
        "  UserKnownHostsFile %s" % quoted(state.known_hosts_path()),
        "  StrictHostKeyChecking accept-new",
        "  NoHostAuthenticationForLocalhost no",
        # A guest that stops answering (paused, frozen) ends the connection
        # after interval times count, and a busy guest has that long to answer.
        "  ConnectTimeout %d" % STAGE2_CONNECT_TIMEOUT_SECONDS,
        "  ServerAliveInterval %d" % SSH_ALIVE_INTERVAL_SECONDS,
        "  ServerAliveCountMax %d" % STAGE2_ALIVE_COUNT_MAX,
    ]


def hook_launcher() -> str:
    """The yo the hook runs: this very yo, by a path that outlives an upgrade.
    The `yo` on PATH when it is this one (its real path is the launcher's), as
    typed there: brew's and nix's PATH entries are links that follow every
    upgrade. Else the launcher the build names (YO_LAUNCHER), else the one
    beside this package. Never another yo that PATH happens to find first, and
    never a relative one (a relative PATH entry), which ssh's shell would look
    up from wherever the ssh runs."""
    launcher = YO_LAUNCHER or str(SCRIPT_DIR / "yo")
    on_path = shutil.which("yo")
    if (
        on_path is not None
        and os.path.isabs(on_path)
        and os.path.realpath(on_path) == os.path.realpath(launcher)
    ):
        return on_path
    return launcher


def hook_command() -> str:
    """The shell command of the hook, as ssh runs it. Its words are plain and
    never escaped, since OpenSSH reads backslashes in a `Match exec` from 9.9
    on and not before."""
    launcher = hook_launcher()
    for word in (launcher, state.box.name):
        if not HOOK_PLAIN_RE.fullmatch(word):
            raise YoError(
                "%r cannot hook ssh's config: OpenSSH before 9.9 reads no "
                "escapes in Match exec, so yo on such a path cannot run there; "
                "install yo on a path of letters, digits and @%%+=:,./_-" % word
            )
    return "%s %s %s; exit 1" % (launcher, ENSURE_FORWARDS_COMMAND, state.box.name)


def ensure_forwards_block() -> List[str]:
    """Runs `yo _ensure-forwards` before an ssh to any name of the box, so the
    forwards exist whoever connects (a herdr pane, an editor, a bare ssh).

    `Match exec` runs its command for its side effect: the `exit 1` makes the
    Match never apply, so no keyword hangs on it. No `final`: a `Match final`
    anywhere makes ssh read its whole config a second time for every host,
    under the Hostname the first pass set, so a user's block keyed on a real
    hostname would apply to an alias that never named it. Without it, an ssh
    with `CanonicalizeHostname` runs the hook in both its passes, and the
    second finds the master and the forwards in place. `originalhost` is the
    name as typed, which no Hostname line above the Include rewrites. The
    command goes through the shell."""
    names = [state.box.vm_host, state.box.herdr_alias]
    return ["Match originalhost %s exec %s" % (",".join(names), quoted(hook_command()))]


def ssh_config_blocks(facts: SshFacts) -> List[List[str]]:
    """The blocks of both ssh config files: the agent role's own master, the
    operator's block under the ssh alias, and herdr's alias as the agent."""
    agent_block = [
        # ssh keeps the first value it sees per keyword, so this block beats
        # the Host block below it: the agent role has its own master.
        "Match originalhost %s user %s" % (state.box.vm_host, AGENT_USER),
        "  ControlPath %s" % quoted(state.agent_control_path()),
    ]
    # Never share yo's own multiplexed master: OpenSSH's mux client does not
    # re-check a new connection's login user against the master's, so herdr
    # would silently ride an operator session.
    herdr_block = host_block(state.box.herdr_alias, facts, AGENT_USER, "none")
    operator_block = host_block(
        state.box.vm_host,
        facts,
        facts.user,
        state.operator_control_path(),
    )
    return [agent_block, operator_block, herdr_block]


def config_text(blocks: List[List[str]]) -> str:
    return "\n\n".join("\n".join(block) for block in blocks) + "\n"


def write_ssh_config() -> None:
    """Write this machine's two ssh config files from the driver's facts, each
    when it differs: yo's own (state.ssh_cfg), and the one ~/.ssh/config
    includes (state.user_ssh_cfg), the same blocks under the hook. The one
    writer, and every yo command that writes or checks the ssh config comes
    here, so a hook that names a yo an upgrade removed is written anew."""
    blocks = ssh_config_blocks(state.driver().ssh_facts())
    for path, text in (
        (state.ssh_cfg(), config_text(blocks)),
        (state.user_ssh_cfg(), config_text([ensure_forwards_block()] + blocks)),
    ):
        current = proc.read_text_file(path, errors="surrogateescape")
        if current != text:
            proc.atomic_write(path, text, FILE_MODE_PRIVATE)


def written_endpoint() -> SshAddress:
    """The box's host and port as yo's own ssh config names them, by ssh's own
    reading of the file: the address every ssh yo runs dials, known with ssh
    alone, without the driver's tool."""
    argv = ["ssh", "-G", "-F", state.ssh_cfg(), state.box.vm_host]
    resolved = proc.checked(proc.run(argv), shlex.join(argv))
    printed = dict(line.partition(" ")[::2] for line in resolved.stdout.splitlines())
    host, port = printed.get("hostname"), printed.get("port", "")
    if not host or not proc.is_ascii_number(port):
        raise YoError("%s printed no hostname and port" % shlex.join(argv))
    return SshAddress(host, int(port))


def ensure_ssh_config_files() -> None:
    """Both ssh config files, written when either is missing on a box that
    exists, whatever its state: every ssh yo runs reads yo's own (-F), `yo
    destroy` and `yo status` included, so a box that a yo from before them made
    has them before any command's first ssh. Nothing is spawned while both
    exist, or while the machine has no instance directory (never made here:
    `yo up` creates it and writes them). A box the host has no record of, or a
    broken instance, whose facts cannot be read, gets none: the command that
    follows says why."""
    if os.path.exists(state.ssh_cfg()) and os.path.exists(state.user_ssh_cfg()):
        return
    if not os.path.isdir(state.instance_dir()):
        return
    if not state.driver().exists():
        return
    try:
        write_ssh_config()
    except BrokenInstance:
        return


def known_hosts_lines(pubkeys: str) -> List[str]:
    """The pin file's lines for the keys `pubkeys` holds, under the HostKeyAlias.

    A blank line is skipped. Any other line must be a host key (its type, its
    blob, and an optional comment), or the whole fetch is an error that shows
    the line as it came: skipping it would pin the rest and hide that the
    fetch did not return only keys.
    """
    lines = []
    for raw in pubkeys.splitlines():
        parts = raw.split(None, 2)
        if not parts:
            continue
        if (
            len(parts) < 2
            or HOST_KEY_TYPE_RE.fullmatch(parts[0]) is None
            or HOST_KEY_BLOB_RE.fullmatch(parts[1]) is None
        ):
            raise YoError(
                "the guest's host key file has a line that is not a host key, so "
                "nothing is pinned: %s" % ui.shown(raw)
            )
        lines.append("%s %s %s" % (state.box.vm_host, parts[0], parts[1]))
    return lines


# The one opt-out from the pin written into the ssh config. A command-line -o
# outranks the file, so these beat the pin's three keywords.
FIRST_CONTACT_OPTS = [
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "NoHostAuthenticationForLocalhost=yes",
]


# The Include line an older yo asked for. It reaches the instance's
# `ssh.config`: Lima's own on a Mac, whose block then follows yo's, and on Linux
# a file no yo writes any more, which has no hook.
LEGACY_INCLUDE_LINE = (
    "Include ~/%s/*/ssh.config ~/.lima/*/ssh.config" % STATE_INSTANCES_DIR
)


def legacy_ssh_cfg() -> str:
    return os.path.join(state.instance_dir(), "ssh.config")


@dataclass(frozen=True)
class Reach:
    """What a bare `ssh <vm_host>` reads: `hooked`, the hook of the file
    ~/.ssh/config should include (user.ssh.config) and yo's pin after it, and
    `legacy`, the instance's ssh.config, which the older Include line reaches."""

    hooked: bool
    legacy: bool


def ssh_config_reach() -> Reach:
    """What a bare `ssh <vm_host>` reads, by ssh's own account: `ssh -v -G`
    reads ~/.ssh/config, names each file it reads and each Match exec command
    it would run, and says which known_hosts and which name in it it would pin
    against. It runs no hook: the exec runs in $SHELL, here `false`, which
    runs nothing and fails the Match as the hook's `exit 1` does.

    Asking ssh, not grepping, gets right what a grep cannot: a commented line,
    a glob, several paths on one Include, and an Include after a Host or Match
    line, which applies only to that block. Neither when the file is missing;
    an ssh that refuses the file (a bad keyword, loose permissions) is an
    error."""
    config_path = os.path.join(state.home(), ".ssh", "config")
    try:
        info = os.stat(config_path)
    except FileNotFoundError:
        return Reach(hooked=False, legacy=False)
    # A bare ssh refuses a ~/.ssh/config that is group- or world-writable or
    # owned by another account, but `ssh -F` checks no permissions, so the
    # rule is ssh's own (secure_permissions in OpenSSH's misc.c), applied here.
    if info.st_uid not in (0, os.getuid()):
        raise YoError(
            "ssh cannot read %s: bad owner (uid %d, not yours) — a bare ssh refuses "
            "it; fix it with: sudo chown %d %s"
            % (config_path, info.st_uid, os.getuid(), config_path)
        )
    if info.st_mode & 0o022:
        raise YoError(
            "ssh cannot read %s: bad permissions (mode %04o, writable by others) — "
            "a bare ssh refuses it; fix it with: chmod go-w %s"
            % (config_path, stat.S_IMODE(info.st_mode), config_path)
        )
    shell = proc.require_tool("false", "it is part of coreutils")
    completed = proc.run(
        ["ssh", "-v", "-F", config_path, "-G", state.box.vm_host],
        env=dict(os.environ, SHELL=shell),
    )
    logged = completed.stderr.splitlines()
    if completed.returncode != 0:
        said = "\n".join(line for line in logged if not line.startswith("debug"))
        raise YoError(
            "ssh cannot read %s: %s"
            % (config_path, said.strip() or "exit %d" % completed.returncode)
        )
    effective = completed.stdout.splitlines()
    return Reach(
        hooked=(
            "debug1: Executing command: '%s'" % hook_command() in logged
            and "userknownhostsfile %s" % state.known_hosts_path() in effective
            and "hostkeyalias %s" % state.box.vm_host in effective
        ),
        legacy=(
            "debug1: Reading configuration data %s" % ssh_logged(legacy_ssh_cfg())
            in logged
        ),
    )


def add_ssh_config_include() -> None:
    """Put the include line on top of ~/.ssh/config, which every box on this
    host shares: under the host's lock on that file, read again after taking
    it, so two yo commands neither add it twice nor drop an edit."""
    with common.held_flock(os.path.join(state.state_dir(), "ssh-config.lock"), True):
        if not ssh_config_reach().hooked:
            prepend_ssh_config_include()


def prepend_ssh_config_include() -> None:
    ssh_dir = os.path.join(state.home(), ".ssh")
    if not os.path.isdir(ssh_dir):
        proc.private_dir(ssh_dir)
    # ~/.ssh/config may be a symlink into a version-controlled directory: write through
    # it, keep the mode the user chose, and never rewrite undecodable bytes.
    config_path = os.path.realpath(os.path.join(ssh_dir, "config"))
    try:
        with open(config_path, "r", errors="surrogateescape") as handle:
            current = handle.read()
        mode = stat.S_IMODE(os.stat(config_path).st_mode)
    except FileNotFoundError:
        if not os.path.isdir(os.path.dirname(config_path)):
            raise YoError(
                '~/.ssh/config is a symlink to "%s", whose directory does not exist; '
                "fix or remove the link, then run this again" % config_path
            )
        current = ""
        mode = FILE_MODE_PRIVATE
    except OSError as failure:
        raise YoError("cannot read %s: %s" % (config_path, ui.os_error_reason(failure)))
    proc.atomic_write(config_path, SSH_CONFIG_INCLUDE_LINE + "\n" + current, mode)


def ensure_ssh_config_include(refuse: bool) -> bool:
    """True when ~/.ssh/config reaches the box's ssh config on this host, and
    the older Include line no longer does; False when not and not refusing.
    The files are written first (when they differ), so what ssh reads names
    this yo. The older line is the operator's to replace: yo names it and the
    line that takes its place, and edits nothing."""
    write_ssh_config()
    reach = ssh_config_reach()
    if reach.legacy:
        say_replace_legacy_include()
    elif reach.hooked:
        return True
    elif sys.stdin.isatty() and offer_ssh_config_include():
        return True
    else:
        ui.err(
            "yo: add this line to the top of ~/.ssh/config, above any Host or Match"
            " line, so ssh %s, Zed, VS Code and herdr can find the VM:"
            % state.box.vm_host
        )
        ui.err("    %s" % SSH_CONFIG_INCLUDE_LINE)
    if refuse:
        raise YoError(None, code=1)
    return False


def say_replace_legacy_include() -> None:
    ui.err(
        "yo: ~/.ssh/config still includes %s through an older yo's line, so ssh %s,"
        % (legacy_ssh_cfg(), state.box.vm_host)
    )
    ui.err("    Zed, VS Code and herdr read that file too. Delete this line:")
    ui.err("        %s" % LEGACY_INCLUDE_LINE)
    ui.err("    and put this one at the top, above any Host or Match line:")
    ui.err("        %s" % SSH_CONFIG_INCLUDE_LINE)


def offer_ssh_config_include() -> bool:
    """Whether the operator, asked, had yo add the Include line."""
    ui.err(
        "yo: ~/.ssh/config does not reach the box's ssh config, so Zed, VS Code, herdr"
    )
    ui.err(
        "    and a bare `ssh %s` cannot resolve the host. yo can add one line, at the"
        % state.box.vm_host
    )
    ui.err(
        "    top, that serves every machine on this host (an Include below a Host or"
    )
    ui.err("    Match line applies only to that block):")
    ui.err("        %s" % SSH_CONFIG_INCLUDE_LINE)
    try:
        answer = input("    Add it to ~/.ssh/config now? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    if answer not in ("y", "yes"):
        return False
    add_ssh_config_include()
    ui.out("yo: added '%s' to ~/.ssh/config" % SSH_CONFIG_INCLUDE_LINE)
    return True
