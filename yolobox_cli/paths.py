"""Mirroring the host's working directory onto the guest's home."""

from __future__ import annotations

import os
from typing import Optional, Sequence

from . import proc, sshx, state, ui
from .config import AGENT_HOME, HELPER
from .ui import YoError


def under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def guest_path(path: str, roots: Sequence[str] = (AGENT_HOME,)) -> str:
    if "\0" in path or "\n" in path:
        raise YoError("refusing a guest path with a newline or NUL byte")
    normalised = os.path.normpath(path)
    if any(under(normalised, root) for root in roots):
        return normalised
    if tuple(roots) == (AGENT_HOME,):
        why = f'no yo command may leave the guest home "{AGENT_HOME}"'
    else:
        named = " and ".join(f'"{root}"' for root in roots)
        why = f"outside the guest paths this command may use ({named})"
    raise YoError(f'refusing to target "{ui.shown(path)}": {why}')


def logical_cwd() -> str:
    """$PWD when it names the working directory, else what the OS says."""
    pwd_env = os.environ.get("PWD", "")
    try:
        if os.path.isabs(pwd_env) and os.path.samefile(pwd_env, os.getcwd()):
            return pwd_env
    except OSError:
        pass
    return os.getcwd()


def mirror(mac_path: str) -> Optional[str]:
    # Both spellings of $HOME: with no usable $PWD, a cwd under a symlinked $HOME
    # comes back resolved. $PWD may hold `..`, so the mirror is normalised
    # lexically (never through symlinks) and must stay under the guest home.
    home = state.home()
    for host in (home.rstrip("/"), os.path.realpath(home).rstrip("/")):
        if under(mac_path, host):
            mirrored = os.path.normpath(AGENT_HOME + mac_path[len(host) :])
            return mirrored if under(mirrored, AGENT_HOME) else None
    return None


MISSING_PATH_NOTE = 'path "%s" does not exist in the yolobox you are in "%s"'


def dir_for_cwd() -> str:
    desired = mirror(logical_cwd())
    if desired is None:
        ui.err(MISSING_PATH_NOTE % (ui.shown(logical_cwd()), AGENT_HOME))
        return AGENT_HOME
    # Checked before it is sent: the helper is asked only for a path under the
    # guest home, with no newline a forged answer could hide behind.
    desired = guest_path(desired)
    answer = sshx.on_box(sshx.AGENT, [HELPER, "landing-dir", desired])
    reported = proc.checked(answer, "landing-dir", "on the box").stdout.strip("\n")
    landing = guest_path(reported)
    if landing != desired:
        ui.err(MISSING_PATH_NOTE % (ui.shown(desired), ui.shown(landing)))
    return landing
