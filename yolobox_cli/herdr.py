"""The herdr machine that reaches the box."""

from __future__ import annotations

import json
import shlex
import shutil
from typing import List, Optional

from . import proc, state, ui
from .driver import Removal
from .ui import YoError


def machine_id(herdr: str) -> Optional[str]:
    """The id of the herdr machine whose target is this box's alias, or None. A
    matching entry without an id is an error: nothing could remove it."""
    listing = proc.run([herdr, "machine", "list", "--json"], check=True)
    try:
        entries = json.loads(listing.stdout)
    except ValueError:
        raise YoError("herdr machine list --json produced unparseable output")
    if not isinstance(entries, list):
        raise YoError("herdr machine list --json did not print a JSON array")
    for entry in entries:
        if isinstance(entry, dict) and entry.get("target") == state.box.name:
            found = entry.get("id")
            if not isinstance(found, str) or not found:
                raise YoError(
                    f"herdr machine list --json: the entry for {state.box.name} has "
                    "no id, so yo cannot tell which machine it is. Inspect it with "
                    "`herdr machine list --json` and delete it by hand with `herdr "
                    "machine remove <id>`"
                )
            return found
    return None


def removals() -> List[Removal]:
    """The box's herdr machine as a step of `yo destroy`; none without herdr or
    such a machine."""
    herdr = shutil.which("herdr")
    found = None if herdr is None else machine_id(herdr)
    if found is None:
        return []

    def remove(held: state.HeldBox) -> None:
        proc.run([herdr, "machine", "remove", found], check=True)

    return [Removal(f"delete the herdr machine {state.box.name}", remove)]


def register(held: state.HeldBox, ssh_config_includes_the_vm: bool) -> None:
    """Under the box lock: two bootstraps must not both add the machine."""
    herdr = shutil.which("herdr")
    if herdr is None:
        ui.err(
            "yo: herdr not found on this host's PATH — skipping herdr machine "
            "registration"
        )
        return
    if machine_id(herdr) is not None:
        return
    alias = state.box.name
    if not ssh_config_includes_the_vm:
        # herdr runs `ssh <alias>`, which resolves only through the Include line.
        ui.err(
            f"yo: not saving the herdr machine {alias}, which needs that line; add it, "
            "then run the same yo command again"
        )
        return
    argv = [herdr, "machine", "add", alias, "--label", alias]
    proc.checked(proc.run(argv), shlex.join(argv))
