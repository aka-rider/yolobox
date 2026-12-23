"""The ssh config files yo writes per machine and the Include line in the user's own config."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import stat
import sys
from typing import List

from . import common, proc, state, ui
from .common import SCRIPT_DIR
from .config import (
    AGENT_USER,
    ENSURE_FORWARDS_COMMAND,
    FILE_MODE_PRIVATE,
    SSH_CONFIG_INCLUDE_LINE,
    SSH_HOST_KEY_TYPES,
    USER_SSH_CONFIG,
    YO_LAUNCHER,
    YO_SSH_CONFIG,
)
from .driver import BrokenInstance, SshAddress, SshFacts
from .ui import YoError


# The ssh options of every probe of the initrd's sshd.
SSH_CONNECT_TIMEOUT_SECONDS = 5
SSH_ALIVE_INTERVAL_SECONDS = 15
STAGE2_CONNECT_TIMEOUT_SECONDS = 30
STAGE2_ALIVE_COUNT_MAX = 8


# A public host key as the box's sshd writes it: a declared type, its blob, a comment.
HOST_KEY_LINE_RE = re.compile(
    r"\s*(ssh-(?:%s))\s+([A-Za-z0-9+/]+={0,2})(?:\s.*)?"
    % "|".join(map(re.escape, SSH_HOST_KEY_TYPES))
)

# A value ssh's config parser and its token expansion both read as itself.
SSH_PLAIN_RE = re.compile(r"[A-Za-z0-9@+=:,./_-]*")

# A word that every OpenSSH and the shell read in a Match exec as itself.
HOOK_PLAIN_RE = re.compile(r"[A-Za-z0-9@%+=:,./_-]+")


def ssh_opt(key: str, value: str) -> List[str]:
    """`-o key=value`. ssh reads it as a config line, so it is quoted as one."""
    if not SSH_PLAIN_RE.fullmatch(value):
        value = quoted(value)
    return ["-o", f"{key}={value}"]


def ssh_expanded(value: str) -> str:
    """`value` as ssh reads it back after token expansion. `${` has no escape."""
    if "${" in value:
        raise YoError(
            f"{value!r} cannot be passed to ssh: ssh reads ${{ as the start of an "
            "environment variable"
        )
    return value.replace("%", "%%")


def quoted(value: str) -> str:
    """A value as an ssh config line takes it. A double quote and a control
    character cannot be written."""
    if '"' in value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise YoError(
            f"{value!r} cannot be written into an ssh config: it holds a double quote "
            "or a control character"
        )
    return '"%s"' % ssh_expanded(value).replace("\\", "\\\\")


def forward_path(path: str) -> str:
    """A socket path as one side of a forward spec: bracketed, since `:` ends it."""
    if "]" in path:
        raise YoError(f"{path!r} cannot be forwarded by ssh: it holds a ]")
    return f"[{ssh_expanded(path)}]"


def host_block(host: str, facts: SshFacts, user: str, control_path: str) -> List[str]:
    """One Host block, every keyword set, so that nothing after the Include line in
    the user's config changes how yo connects."""
    return [
        f"Host {host}",
        f"  Hostname {facts.address.host}",
        f"  Port {facts.address.port}",
        f"  User {user}",
        "  ProxyJump none",
        "  ProxyCommand none",
        f"  IdentityFile {quoted(facts.identity_file)}",
        f"  IdentityAgent {quoted(facts.identity_agent)}",
        "  IdentitiesOnly yes",
        "  BatchMode yes",
        "  PreferredAuthentications publickey",
        "  PasswordAuthentication no",
        "  KbdInteractiveAuthentication no",
        "  GSSAPIAuthentication no",
        "  AddKeysToAgent no",
        "  ForwardAgent no",
        "  Compression no",
        "  ControlMaster auto",
        f"  ControlPath {quoted(control_path)}",
        "  ControlPersist yes",
        # Keyed on the machine's name, never on the port, which can change:
        # ssh refuses a box whose pin it cannot find.
        f"  HostKeyAlias {state.box.vm_host}",
        f"  UserKnownHostsFile {quoted(state.in_instance(state.KNOWN_HOSTS))}",
        # yo alone pins a key, so that no login does it without showing the fingerprint.
        "  StrictHostKeyChecking yes",
        "  NoHostAuthenticationForLocalhost no",
        f"  ConnectTimeout {STAGE2_CONNECT_TIMEOUT_SECONDS}",
        f"  ServerAliveInterval {SSH_ALIVE_INTERVAL_SECONDS}",
        f"  ServerAliveCountMax {STAGE2_ALIVE_COUNT_MAX}",
    ]


def hook_launcher() -> str:
    """This very yo, by a path that outlives an upgrade: the `yo` on PATH when it
    is this one (brew's and nix's links follow upgrades), else the launcher. Never
    a relative one, which ssh would look up from wherever it runs."""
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
    # Plain words, or single-quoted ones: OpenSSH reads backslashes in a Match exec
    # from 9.9 on and not before, and shlex never writes one.
    launcher = hook_launcher()
    if not HOOK_PLAIN_RE.fullmatch(launcher):
        raise YoError(
            f"{launcher!r} cannot hook ssh's config: OpenSSH before 9.9 reads no "
            "escapes in Match exec, so yo on such a path cannot run there; "
            "install yo on a path of letters, digits and @%+=:,./_-"
        )
    machine = shlex.quote(state.box.machine)
    return f"{launcher} {ENSURE_FORWARDS_COMMAND} {machine}; exit 1"


def ensure_forwards_block() -> List[str]:
    """Runs `yo _ensure-forwards` before an ssh to any name of the box."""
    # `exit 1` makes the Match never apply. No `final`: a `Match final` anywhere
    # makes ssh read its config twice for every host, so a user's block for a real
    # hostname would apply to an alias. `originalhost` is the name as typed.
    names = [state.box.vm_host, state.box.name]
    return [f"Match originalhost {','.join(names)} exec {quoted(hook_command())}"]


def ssh_config_blocks(facts: SshFacts) -> List[List[str]]:
    """The blocks of both files: the agent's master, the operator, herdr's alias."""
    # ssh keeps the first value per keyword, so this beats the Host block below.
    agent_block = [
        f"Match originalhost {state.box.vm_host} user {AGENT_USER}",
        f"  ControlPath {quoted(state.in_instance(state.AGENT_CONTROL_SOCK))}",
    ]
    # herdr never shares a master: a mux client does not re-check the login user
    # against the master's, so it would silently ride an operator session.
    herdr_block = host_block(state.box.name, facts, AGENT_USER, "none")
    vm_host, control = state.box.vm_host, state.in_instance(state.OPERATOR_CONTROL_SOCK)
    operator_block = host_block(vm_host, facts, facts.user, control)
    return [agent_block, operator_block, herdr_block]


def config_text(blocks: List[List[str]]) -> str:
    return "\n\n".join("\n".join(block) for block in blocks) + "\n"


def write_ssh_config() -> None:
    """Write both ssh config files when they differ, so that a hook naming a yo an
    upgrade removed is written anew."""
    blocks = ssh_config_blocks(state.driver().ssh_facts())
    for path, text in (
        (state.in_instance(YO_SSH_CONFIG), config_text(blocks)),
        (
            state.in_instance(USER_SSH_CONFIG),
            config_text([ensure_forwards_block()] + blocks),
        ),
    ):
        current = proc.read_text_file(path, errors="surrogateescape")
        if current != text:
            proc.atomic_write(path, text, FILE_MODE_PRIVATE)


def written_endpoint() -> SshAddress:
    """The box's address by ssh's own reading of yo's config, with ssh alone."""
    argv = ["ssh", "-G", "-F", state.in_instance(YO_SSH_CONFIG), state.box.vm_host]
    resolved = proc.checked(proc.run(argv), shlex.join(argv))
    printed = dict(line.partition(" ")[::2] for line in resolved.stdout.splitlines())
    host, port = printed.get("hostname"), printed.get("port", "")
    if not host or not proc.is_ascii_number(port):
        raise YoError(f"{shlex.join(argv)} printed no hostname and port")
    return SshAddress(host, int(port))


def ensure_ssh_config_files() -> None:
    """Write the files a box lacks, so that one an older yo made has them before its
    first ssh. No instance directory, no box, or a broken one: none is written, and
    the command that follows says why."""
    names = (YO_SSH_CONFIG, USER_SSH_CONFIG)
    if all(os.path.exists(state.in_instance(name)) for name in names):
        return
    if not os.path.isdir(state.instance_dir()) or not state.driver().exists():
        return
    with contextlib.suppress(BrokenInstance):
        write_ssh_config()


def known_hosts_lines(pubkeys: str) -> List[str]:
    """The pin's lines for `pubkeys`. A line that is no host key fails the whole
    fetch: a known_hosts marker or a second host pattern must never be pinned."""
    lines = []
    for raw in filter(str.strip, pubkeys.splitlines()):
        found = HOST_KEY_LINE_RE.fullmatch(raw)
        if found is None:
            raise YoError(
                "the guest's host key file has a line that is not a host key, so "
                f"nothing is pinned: {ui.shown(raw)}"
            )
        lines.append(" ".join((state.box.vm_host, *found.groups())))
    return lines


def ssh_config_hooked() -> bool:
    """Whether a bare `ssh <vm_host>` runs the hook and pins yo's key, by ssh's
    own account of ~/.ssh/config: a grep would misread comments, globs and an
    Include under a Host line. An ssh that refuses the file is an error."""
    config_path = os.path.join(state.home(), ".ssh", "config")
    try:
        info = os.stat(config_path)
    except FileNotFoundError:
        return False
    # `ssh -F` skips the owner and mode check a bare ssh makes (OpenSSH's
    # secure_permissions), so it is made here.
    fixes = []
    if info.st_uid not in (0, os.getuid()):
        fixes.append(f"sudo chown {os.getuid()} {config_path}")
    if info.st_mode & 0o022:
        fixes.append(f"chmod go-w {config_path}")
    if fixes:
        raise YoError(
            f"ssh cannot read {config_path}: a bare ssh refuses a file that another "
            f"user owns or can write; fix it with: {' && '.join(fixes)}"
        )
    # -v names each Match exec; with SHELL=false ssh runs none of them.
    shell = proc.require_tool("false", "it is part of coreutils")
    completed = proc.run(
        ["ssh", "-v", "-F", config_path, "-G", state.box.vm_host],
        env=dict(os.environ, SHELL=shell),
    )
    logged = completed.stderr.splitlines()
    completed.stderr = "\n".join(line for line in logged if line[:5] != "debug")
    proc.checked(completed, f"ssh cannot read {config_path}: ssh -G")
    effective = completed.stdout.splitlines()
    return (
        f"debug1: Executing command: '{hook_command()}'" in logged
        and f"userknownhostsfile {state.in_instance(state.KNOWN_HOSTS)}" in effective
        and f"hostkeyalias {state.box.vm_host}" in effective
    )


def add_ssh_config_include() -> None:
    """Put the Include line on top of ~/.ssh/config, once."""
    # Every box of this host shares the file: read, check and prepend in one hold.
    with common.held_flock(os.path.join(state.state_dir(), "ssh-config.lock"), True):
        if ssh_config_hooked():
            return
        ssh_dir = os.path.join(state.home(), ".ssh")
        if not os.path.isdir(ssh_dir):
            proc.private_dir(ssh_dir)
        # The file may be a symlink into a version-controlled directory: write
        # through it, keep its mode, and never rewrite undecodable bytes.
        config_path = os.path.realpath(os.path.join(ssh_dir, "config"))
        try:
            with open(config_path, "r", errors="surrogateescape") as handle:
                current = handle.read()
            mode = stat.S_IMODE(os.stat(config_path).st_mode)
        except FileNotFoundError:
            if not os.path.isdir(os.path.dirname(config_path)):
                raise YoError(
                    f'~/.ssh/config is a symlink to "{config_path}", whose '
                    "directory does not exist; fix or remove the link, then run this "
                    "again"
                )
            current, mode = "", FILE_MODE_PRIVATE
        except OSError as failure:
            reason = ui.os_error_reason(failure)
            raise YoError(f"cannot read {config_path}: {reason}")
        proc.atomic_write(config_path, SSH_CONFIG_INCLUDE_LINE + "\n" + current, mode)
    ui.out(f"yo: added '{SSH_CONFIG_INCLUDE_LINE}' to ~/.ssh/config")


def ensure_ssh_config_include(refuse: bool) -> bool:
    """Whether ~/.ssh/config reaches the box's ssh config, after offering to add
    the line; when it does not, exit 1 if `refuse`."""
    write_ssh_config()
    if ssh_config_hooked():
        return True
    ui.err(
        "yo: ~/.ssh/config does not reach the box's ssh config, which Zed, VS Code, "
        f"herdr and\n    a bare `ssh {state.box.vm_host}` need: the line below is "
        "missing, or a line above it wins.\n    Put it at the very top, above every "
        "other Include, Host and Match line. It serves every\n    machine on this "
        f"host:\n        {SSH_CONFIG_INCLUDE_LINE}"
    )
    if sys.stdin.isatty():
        try:
            answer = input("    Add it to ~/.ssh/config now? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() in ("y", "yes"):
            add_ssh_config_include()
            return True
    if refuse:
        raise YoError(None, code=1)
    return False
