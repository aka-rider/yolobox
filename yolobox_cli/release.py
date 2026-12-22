"""The flake ref a box is built from, and the nix rebuild of it."""

from __future__ import annotations

import argparse
import json
import re
from typing import List, NamedTuple

from . import config, proc, sshx, state
from .common import FACTS
from .ui import YoError


UPSTREAM_FLAKE = "github:aka-rider/yolobox"
# Matched with fullmatch. The ones with \d are re.ASCII: str patterns otherwise
# take any Unicode digit.
RELEASE_VERSION_RE = re.compile(r"v?(\d+\.\d+\.\d+)", re.ASCII)
PARTIAL_VERSION_RE = re.compile(r"v?\d+(\.\d+)?", re.ASCII)
GIT_REF_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
# Exactly owner/repo/ref on github: a path:, file: or git+file: ref, an absolute
# path or a '#' would let the box build from a tree the agent controls, or smuggle
# a second flake attribute into the rebuild.
GITHUB_FLAKE_RE = re.compile(
    f"github:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/{GIT_REF_PATTERN}"
)
# What YO_VERSION and YO_SOURCE_REV hold in a yo no build stamped: a checkout's.
UNRELEASED = "dev"


def flake_ref() -> str:
    """The ref this yo builds by default: the commit nix stamped, else the release
    tag. The commit comes first because a `nix run` yo is built from main while
    its .version names the last release, whose box `yo status` would then call
    skewed for good."""
    if config.YO_SOURCE_REV != UNRELEASED:
        return f"{UPSTREAM_FLAKE}/{config.YO_SOURCE_REV}"
    if config.YO_VERSION != UNRELEASED:
        return f"{UPSTREAM_FLAKE}/v{config.YO_VERSION}"
    raise YoError(
        f"this yo ({config.YO_VERSION}) is an unreleased build with no release it can "
        "build — pass --version with what the VM should build from (e.g. "
        f"{state.box_cmd('bootstrap', '--version', 'my-branch')}, or a flake ref such "
        "as github:you/yolobox/branch)"
    )


def bootstrap_version(value: str) -> str:
    """argparse `type=` of `bootstrap --version`: the flake ref the value names."""
    release = RELEASE_VERSION_RE.fullmatch(value)
    if release:
        return f"{UPSTREAM_FLAKE}/v{release.group(1)}"
    if PARTIAL_VERSION_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"a release is X.Y.Z, got {value!r}")
    if value == "latest":
        raise argparse.ArgumentTypeError(
            "there is no latest ref; omit --version for this yo's own release, "
            "or name a branch"
        )
    if re.fullmatch(GIT_REF_PATTERN, value):
        return f"{UPSTREAM_FLAKE}/{value}"
    if GITHUB_FLAKE_RE.fullmatch(value):
        return value
    raise argparse.ArgumentTypeError(
        "--version must be a release (1.7.2), a branch or tag on aka-rider/yolobox "
        f"(main), or github:OWNER/REPO/REF, got {value!r}"
    )


# The lock the box's nixos-rebuild holds, and flock -n's exit code when another
# holds it; yolobox-guest's `rebuild` takes the same. An interrupted bootstrap
# leaves its nixos-rebuild running, and a second must not start beside it.
REBUILD_LOCK = FACTS["rebuild_lock"]
REBUILD_BUSY_EXIT = FACTS["rebuild_busy_exit"]


def nixos_rebuild_argv(action: str, username: str, pinned: str) -> List[str]:
    """The box's nixos-rebuild of `pinned`, a pinned_ref: the commit itself is
    built, so a branch that moves meanwhile changes nothing, nix refuses a tree
    with another NAR hash, and the box stamps that ref for `yolobox-guest
    rebuild`. That sets the same variables and passes the same flags."""
    # flake.nix throws without the first and third variable (the third is stamped
    # into /etc/yolobox/flake-ref), and without the second renames an -m machine
    # back to "yolobox". --impure lets the flake read them.
    return [
        "sudo",
        f"{FACTS['nix_env_username']}={username}",
        f"{FACTS['nix_env_hostname']}={state.hostname_for(state.box.name)}",
        f"{FACTS['nix_env_flake_ref']}={pinned}",
        "flock",
        "-n",
        "-E",
        str(REBUILD_BUSY_EXIT),
        REBUILD_LOCK,
        "nixos-rebuild",
        action,
        "--impure",
        "--flake",
        f"{pinned}#yolobox",
    ]


class LockedSource(NamedTuple):
    """What a ref resolved to: the commit and the SRI NAR hash of its tree."""

    rev: str
    nar_hash: str


def pinned_ref(ref: str, source: LockedSource) -> str:
    """github:OWNER/REPO/<rev>?narHash=<hash> for `ref` (github:OWNER/REPO/REF)."""
    return f"{ref.rsplit('/', 1)[0]}/{source.rev}?narHash={source.nar_hash}"


def locked_rev(ref: str) -> LockedSource:
    """What `ref` names now, fetched afresh by the box's own nix."""
    completed = sshx.on_box(
        sshx.OPERATOR, ["nix", "flake", "metadata", "--json", "--refresh", ref]
    )
    if completed.returncode != 0:
        raise YoError(
            f"the box could not resolve {ref} (nix flake metadata, exit "
            f"{completed.returncode}){proc.what_it_said(completed)}"
        )
    try:
        locked = json.loads(completed.stdout)["locked"]
        rev, nar_hash = locked["rev"], locked["narHash"]
    except (ValueError, KeyError, TypeError):
        raise YoError(
            "nix flake metadata printed no locked commit and narHash for "
            f"{ref}{proc.what_it_said(completed)}"
        )
    if not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{40}", rev):
        raise YoError(f"nix flake metadata locked {ref} at {rev!r}, not a commit")
    # sha256 in base64: 43 characters and one `=`.
    if not isinstance(nar_hash, str) or not re.fullmatch(
        r"sha256-[A-Za-z0-9+/]{43}=", nar_hash
    ):
        raise YoError(
            f"nix flake metadata locked {ref} with narHash {nar_hash!r}, not an SRI "
            "sha256"
        )
    return LockedSource(rev, nar_hash)
