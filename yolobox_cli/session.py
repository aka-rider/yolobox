"""Interactive commands: ssh, enter, code, zed, port, aws-check and project picking."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import urllib.parse
from typing import List, Optional

from . import aws, common, paths, proc, sshconfig, sshx, state, ui
from .config import AGENT_HOME, AGENT_USER, HELPER, LOOPBACK
from .sshx import AGENT, OPERATOR
from .ui import YoError


def pick_project(query: str) -> str:
    proc.require_tool("fzf", "install it with brew or dnf")
    walk = sshx.on_box(AGENT, [HELPER, "projects"], binary=True)
    if walk.returncode != 0:
        if walk.stderr:
            ui.err(ui.quoted_block(walk.stderr))
        ui.err(
            f"yo: the project walk could not read every directory under {AGENT_HOME} "
            f"(find exit {walk.returncode}).\n    The list below is what was "
            "readable; a project under an unreadable directory is missing from it."
        )
    prefix = AGENT_HOME + "/"
    projects = sorted(
        entry[len(prefix) :]
        for entry in walk.stdout.decode("utf-8", "replace").split("\0")
        if entry.startswith(prefix)
    )
    if not projects:
        raise YoError("no projects in the VM")
    # fzf draws these guest-controlled names on the terminal; do not depend on it
    # stripping controls.
    picker = subprocess.run(
        ["fzf", "--read0", "--print0", "--select-1", "--exit-0", "--query=" + query],
        input="\0".join(map(common.sanitize, projects)).encode(),
        stdout=subprocess.PIPE,
    )
    # fzf: 1 is no match, 130 cancelled.
    if picker.returncode == 1:
        ui.err(f"yo: no project matches '{query}'")
    if picker.returncode in (1, 130):
        raise YoError(None, code=picker.returncode)
    if picker.returncode != 0:
        raise YoError(f"fzf failed (exit {picker.returncode})")
    choice = picker.stdout.decode("utf-8", "replace").rstrip("\0")
    return paths.guest_path(AGENT_HOME + "/" + choice)


def target_dir(project: Optional[str]) -> str:
    return paths.dir_for_cwd() if project is None else pick_project(project)


def on_terminal() -> bool:
    """Both ends: ssh -t on redirected output turns every newline into CRLF."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def cmd_ssh(args: argparse.Namespace) -> None:
    options = sshx.forward_agent_opts() + (["-t"] if on_terminal() else [])
    proc.exec_process(sshx.ssh_argv(OPERATOR, options, args.ssh_cmd))


def cmd_enter(args: argparse.Namespace) -> None:
    sshx.require_agent_account()
    if os.environ.get("HERDR_ENV") == "1":
        ui.err(
            "yo: an agent started in this shell is invisible to herdr — "
            "run agents in a workspace on the yolobox herdr machine"
        )
    shell = shlex.join(["cd", target_dir(args.project)]) + ' && exec "$SHELL" -l'
    proc.exec_process(sshx.ssh_argv(AGENT, ["-t"], [shell]))


def open_editor(command: List[str], url: str, project: Optional[str]) -> None:
    """Exec the editor `command` on `url`, filled with the agent, the host and the
    target directory."""
    sshconfig.ensure_ssh_config_include(refuse=True)
    sshx.require_agent_account()
    # A space, "#" or "?" in a project name would end or split the URI.
    path = urllib.parse.quote(target_dir(project), safe="/")
    proc.exec_process([*command, url % (AGENT_USER, state.box.vm_host, path)])


def cmd_code(args: argparse.Namespace) -> None:
    code = shutil.which("code") or (
        "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
    )
    if not os.access(code, os.X_OK):
        raise YoError("VS Code CLI not found")
    url = "vscode-remote://ssh-remote+%s@%s%s"
    open_editor([code, "--folder-uri"], url, args.project)


def cmd_zed(args: argparse.Namespace) -> None:
    if shutil.which("zed") is None:
        raise YoError("zed CLI not found")
    open_editor(["zed"], "ssh://%s@%s%s", args.project)


def cmd_aws_check(args: argparse.Namespace) -> None:
    sshx.require_agent_account()
    sshx.operator_master()
    if not aws.vm_services():
        raise YoError(
            "AWS is disabled on this host (no 'aws' CLI, or no SSO profiles in "
            "~/.aws/config) — nothing to check"
        )
    completed = sshx.on_box(AGENT, [HELPER, "aws-check"], stream=True)
    if completed.returncode != 0:
        raise YoError(None, code=completed.returncode)


def cmd_port(args: argparse.Namespace) -> None:
    ui.out(f"{LOOPBACK}:{state.hypervisor().forward_port(args.guest_port)}")
