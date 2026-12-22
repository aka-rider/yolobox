"""yo cp: scp up, a tar stream down, with the refusals, staging and merge."""

from __future__ import annotations

import argparse
import contextlib
import os
import posixpath
import shutil
import stat
import subprocess
import tarfile
import tempfile
from typing import (
    IO,
    Collection,
    Dict,
    Iterator,
    List,
    NoReturn,
    Optional,
    Sequence,
    Tuple,
)

from . import paths, proc, sshx, state, ui
from .common import FACTS
from .config import AGENT_HOME
from .sshx import AGENT
from .ui import YoError

MAX_DEPTH = 200  # the merge and rmtree recurse
MAX_HEADER = 1 << 20  # tarfile reads a long-name header whole
# The guest's GNU tar sends none of these, and tarfile reads their tables unbounded.
FOREIGN_TYPES = (
    tarfile.GNUTYPE_SPARSE,
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
)
CP_GUEST_ROOTS = (AGENT_HOME, "/tmp")


@contextlib.contextmanager
def naming(doing: str) -> Iterator[None]:
    """A failed file operation as yo's error: what failed, on which file, and why."""
    try:
        yield
    except OSError as failure:
        reason = ui.os_error_reason(failure)
        if failure.filename is not None:
            reason = f"{ui.shown(str(failure.filename))}: {reason}"
        raise YoError(f"{doing}: {reason}")


def operand_is_guest(operand: str) -> bool:
    return operand.startswith(":")


def resolve_guest_operand(operand: str, cwd_mirror: Optional[str]) -> str:
    spelling = operand[1:]
    if spelling == "~" or spelling.startswith("~/"):
        return paths.guest_path(AGENT_HOME + spelling[1:])
    if spelling.startswith("/"):
        return paths.guest_path(spelling, CP_GUEST_ROOTS)
    if cwd_mirror is None:
        raise YoError(
            f'guest path "{operand}" is relative, and the host cwd is outside '
            '$HOME; spell it as ":~/..." instead'
        )
    if spelling == "":
        return paths.guest_path(cwd_mirror)
    return paths.guest_path(cwd_mirror + "/" + spelling)


def refuse_operands(operands: List[str]) -> None:
    """Every operand is there, and the guest is on exactly one side."""
    if len(operands) < 2:
        raise YoError("yo cp needs at least one source and a destination")
    if "" in operands:
        raise YoError("yo cp got an empty operand")
    if not any(map(operand_is_guest, operands)):
        raise YoError(
            'no guest path given (an operand must start with ":"); '
            'use plain "cp" for a local copy'
        )
    sides = set(map(operand_is_guest, operands[:-1]))
    if len(sides) > 1:
        raise YoError(
            "sources are split between the host and the guest; "
            "every source must be on one side"
        )
    if sides == {operand_is_guest(operands[-1])}:
        raise YoError(
            "sources and destination are both in the guest; use "
            f'"{state.yo_cmd("enter")}" and a plain cp there'
        )


def refuse_colliding(sources: Sequence[str]) -> None:
    by_name: Dict[str, str] = {}
    for source in sources:
        # Names that differ only in case are one file on APFS.
        first = by_name.setdefault(posixpath.basename(source).casefold(), source)
        if first != source:
            raise YoError(
                f'sources "{ui.shown(first)}" and "{ui.shown(source)}" would land '
                "under one name; copy them one at a time"
            )


def named_paths(operand: str) -> List[str]:
    """The cwd (or "/"), then each path the operand names below it."""
    path = "/" if os.path.isabs(operand) else os.getcwd()
    found = [path]
    for name in operand.split("/"):
        if name not in ("", "."):
            path = os.path.join(path, name)
            found.append(path)
    return found


def walk_failure(failure: OSError) -> None:
    raise failure


def refuse_symlinks_in(operand: str) -> None:
    # scp -r copies a link's target, so a link the agent pushed into a repo
    # (leak -> ~/.ssh/id_ed25519) would send a file the user never named.
    def refuse(link: str) -> NoReturn:
        raise YoError(
            f'refusing to upload symlink "{ui.shown(link)}": scp would copy its '
            f'target "{ui.shown(os.readlink(link))}", not the link'
        )

    # lstat judges only the last component, so each one is judged.
    named = named_paths(operand)
    with naming("cannot read a source"):
        for path in named[1:]:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                refuse(path)
        if not stat.S_ISDIR(os.lstat(named[-1]).st_mode):
            return
        for directory, subdirs, files in os.walk(named[-1], onerror=walk_failure):
            for name in subdirs + files:
                if os.path.islink(os.path.join(directory, name)):
                    refuse(os.path.join(directory, name))


def cmd_cp(args: argparse.Namespace) -> None:
    sshx.require_agent_account()
    cwd_mirror = paths.mirror(paths.logical_cwd())
    refuse_operands(args.paths)
    resolved = {
        operand: resolve_guest_operand(operand, cwd_mirror)
        for operand in filter(operand_is_guest, args.paths)
    }
    sources, dest = args.paths[:-1], args.paths[-1]
    guest_sources = list(dict.fromkeys(map(resolved.get, sources)))
    if dest not in resolved:
        refuse_colliding(guest_sources)
    for operand, guest_path in resolved.items():
        ui.err(f"yo: guest path {operand} -> {guest_path}")
    if dest in resolved:
        upload(sources, dest, resolved[dest])
    else:
        download(guest_sources, dest)


def upload(sources: Sequence[str], dest: str, guest_path: str) -> None:
    for operand in sources:
        refuse_symlinks_in(operand)
    # A destination naming a directory, or any destination of two sources, is a
    # directory, as for cp.
    into = posixpath.basename(dest[1:]) in ("", ".", "..") or len(sources) > 1
    target = guest_path if into else posixpath.dirname(guest_path)
    sshx.on_box(AGENT, ["mkdir", "-p", target], check=True)
    # -s: sftp, which sshd serves without a login shell. Joined to the cwd, not
    # normalised: a lexical ".." would change which file a symlinked path means.
    argv = ["scp", "-r", "-p", "-s", *sshx.ssh_options(AGENT), "--"]
    argv += [os.path.join(os.getcwd(), path) for path in sources]
    proc.show([*argv, f"{state.box.vm_host}:{guest_path}"], check=True)


def refuse_symlinks_to(dest: str) -> None:
    """An absolute destination may pass through links: /tmp is one on a Mac."""
    if os.path.isabs(dest):
        return
    for path in named_paths(dest)[1:]:
        if os.path.islink(path):
            raise YoError(
                f'refusing to write through symlink "{ui.shown(path)}": the copy '
                f'would land in its target "{ui.shown(os.readlink(path))}"'
            )


def plan_merge(staged: str, target: str, moves: List[Tuple[str, str]]) -> None:
    # scp writes through a symlink it finds at the destination, and the agent
    # controls what a pulled repo's links say, so a link is refused.
    try:
        existing = os.lstat(target).st_mode
    except FileNotFoundError:
        moves.append((staged, target))
        return
    if stat.S_ISLNK(existing):
        raise YoError(
            f'refusing to copy over symlink "{ui.shown(target)}": the copy would '
            f'overwrite its target "{ui.shown(os.readlink(target))}", not the link'
        )
    staged_is_dir = stat.S_ISDIR(os.lstat(staged).st_mode)
    if staged_is_dir and stat.S_ISDIR(existing):
        for name in sorted(os.listdir(staged)):
            plan_merge(os.path.join(staged, name), os.path.join(target, name), moves)
    elif staged_is_dir or stat.S_ISDIR(existing):
        raise YoError(
            f'cannot copy over "{ui.shown(target)}": it is a directory on one side '
            "and not on the other"
        )
    else:
        moves.append((staged, target))


# Names that make git, jj, an editor or direnv run what a tree says the next time
# the operator touches it. Matched with casefold(): APFS folds .GIT and .vſcode.
LANDING_CONTROL_NAMES = frozenset(
    {".git", ".hg", ".svn", ".jj", ".husky", ".envrc", ".vscode", ".idea"}
)
# Build output is recreated by the project's tooling and dwarfs the source. A name
# with a manifest counts only beside it: a `target` with no Cargo.toml may be code.
BUILD_OUTPUT = tuple(
    dict.fromkeys(FACTS["gc_build_dirs"] + FACTS["gc_removed_outright"])
)
BUILD_OUTPUT_MANIFESTS: Dict[str, str] = FACTS["build_output_manifests"]
BUILD_OUTPUT_NOTE = (
    "build output is never copied to the host; the project's tooling recreates it"
)
CONTROL_PATH_NOTE = (
    "version-control and editor/direnv control paths are never copied to the "
    "host, because they run code as you"
)


def guest_build_output(sources: Sequence[str]) -> List[str]:
    """The tar member names of the build output under `sources`, found on the box so
    its bytes never cross."""
    tests: List[str] = []
    for name in BUILD_OUTPUT:
        test = ["-name", name]
        if name in BUILD_OUTPUT_MANIFESTS:
            manifest = BUILD_OUTPUT_MANIFESTS[name]
            test += ["-exec", "test", "-f", f"{{}}/../{manifest}", ";"]
        tests += (["-o"] if tests else []) + test
    find = ["find", *sources, "-mindepth", "1", "-type", "d", "(", *tests, ")"]
    listing = sshx.on_box(AGENT, find + ["-prune", "-print0"], binary=True)
    if listing.returncode != 0:
        raise YoError(
            f"cannot read {', '.join(ui.shown(source) for source in sources)} in the "
            f"guest (find exited {listing.returncode}){proc.what_it_said(listing)}"
        )
    found = [os.fsdecode(raw) for raw in listing.stdout.split(b"\0") if raw]
    members = []
    for source in sources:
        below = source.rstrip("/") + "/"
        members += [
            posixpath.join(posixpath.basename(source), path[len(below) :])
            for path in found
            if path.startswith(below)
        ]
    return members


def guest_tar_argv(sources: Sequence[str], excluded: Sequence[str]) -> List[str]:
    # Excluded names match whole, never as patterns. --hard-dereference keeps a
    # hard link out of the stream; only a hostile stream carries a link member.
    argv = ["tar", "--anchored", "--no-wildcards", "--hard-dereference", "--format=gnu"]
    argv += ["--exclude=" + member for member in excluded] + ["-cf", "-"]
    for source in sources:
        parent, name = posixpath.dirname(source), posixpath.basename(source)
        argv += ["-C", parent, "--add-file=" + name]
    return argv


def refuse(name: str, why: str) -> NoReturn:
    raise YoError(f'refusing the download: "{ui.shown(name)}" {why}')


class StrictTarInfo(tarfile.TarInfo):
    """tarfile takes a damaged or cut stream for its end; this one refuses it."""

    def _proc_member(self, tar):
        # Where every Python reads what follows a header. frombuf, the public hook, is
        # one that newer Pythons no longer call.
        if self.type in FOREIGN_TYPES:
            raise tarfile.ReadError("a header the guest's tar does not write")
        if self.type not in tarfile.REGULAR_TYPES and self.size > MAX_HEADER:
            raise tarfile.ReadError("oversized header")
        return super()._proc_member(tar)

    @classmethod
    def fromtarfile(cls, tar):
        try:
            return super().fromtarfile(tar)
        except tarfile.EOFHeaderError:  # the end of the archive, not damage
            raise
        except tarfile.HeaderError as failure:
            raise tarfile.ReadError(f"damaged or cut stream: {failure}")


def control_prefix(parts: List[str]) -> Optional[str]:
    """The path through the first part that is a landing control name, else None."""
    for depth, part in enumerate(parts, 1):
        if part.casefold() in LANDING_CONTROL_NAMES:
            return "/".join(parts[:depth])
    return None


def write_file(path: str, member: tarfile.TarInfo, source: IO[bytes]) -> None:
    # O_EXCL: a second member of one name is refused, never written over.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, member.mode & 0o777)
    except FileExistsError:
        refuse(
            member.name,
            "arrives twice (names that differ only in case are one file on this disk)",
        )
    with os.fdopen(fd, "wb") as handle:
        shutil.copyfileobj(source, handle)
        handle.flush()
        os.utime(handle.fileno(), (member.mtime, member.mtime))


def unpack(stream: IO[bytes], roots: Collection[str], staging: str) -> List[str]:
    """Write the stream's plain files and directories below `staging`, judging each
    member first. Returns the control paths it skipped. No link is created, so no
    path in staging leads outside it."""
    skipped: Dict[str, None] = {}
    with tarfile.open(
        fileobj=stream,
        mode="r|",
        tarinfo=StrictTarInfo,
        encoding="utf-8",
        errors="surrogateescape",
    ) as tar:
        for member in tar:
            # Python 3.9 leaves its last slash on a long directory name.
            parts = member.name.rstrip("/").split("/")
            if {"", ".", ".."} & set(parts) or parts[0] not in roots:
                refuse(member.name, "is not below a source you named")
            if len(parts) > MAX_DEPTH:
                refuse(member.name, "is nested too deep")
            control = control_prefix(parts)
            if control is not None:
                skipped[control] = None
                continue
            path = os.path.join(staging, *parts)
            if member.isdir():
                os.makedirs(os.path.dirname(path), exist_ok=True)
                try:
                    os.mkdir(path, (member.mode & 0o777) | 0o700)
                except FileExistsError:
                    if not stat.S_ISDIR(os.lstat(path).st_mode):
                        refuse(
                            member.name,
                            "clashes with an earlier member of another kind",
                        )
            elif not member.isreg():
                kind = "a symlink" if member.issym() else "a link or special file"
                refuse(
                    member.name,
                    f"is {kind}, and only plain files and directories land on the host",
                )
            else:
                write_file(path, member, tar.extractfile(member))
    # Read to its end, or the guest's tar would fail on a closed pipe. Only padding is
    # left: more is a guest that never stops.
    if len(stream.read(MAX_HEADER)) == MAX_HEADER:
        raise tarfile.ReadError("data after the end of the archive")
    return list(skipped)


def receive(sources: Sequence[str], staging: str) -> None:
    """Unpack the guest's tar of `sources` into `staging`, then report the skips."""
    excluded = guest_build_output(sources)
    roots = [posixpath.basename(source) for source in sources]
    command = sshx.c_command(guest_tar_argv(sources, excluded))
    argv = sshx.ssh_argv(AGENT, ["-n"], [command])
    with tempfile.TemporaryFile() as guest_said:
        ssh = proc.spawn(argv, stdout=subprocess.PIPE, stderr=guest_said)
        failure = ""
        try:
            skipped = unpack(ssh.stdout, roots, staging)
        except (tarfile.TarError, ValueError, OverflowError, RecursionError) as error:
            failure = f"cannot unpack the download: {ui.shown(str(error))}"
        except BaseException:
            ssh.kill()
            raise
        finally:
            ssh.stdout.close()
            ssh.wait()
        guest_said.seek(0)
        said = guest_said.read().decode("utf-8", "replace")
    # Either can be the other's cause, so both are said.
    if ssh.returncode != 0:
        raise YoError(
            "%scannot read %s in the guest (tar exited %d)%s"
            % (
                failure and failure + "\n",
                ", ".join(ui.shown(source) for source in sources),
                ssh.returncode,
                proc.said_suffix(ui.quoted_block(said)),
            )
        )
    if failure:
        raise YoError(failure)
    for path in skipped:
        ui.err(f'yo: skipped "{ui.shown(path)}": {CONTROL_PATH_NOTE}')
    for member in excluded:
        ui.err(f'yo: skipped "{ui.shown(member)}": {BUILD_OUTPUT_NOTE}')


def download(sources: Sequence[str], dest: str) -> None:
    refuse_symlinks_to(dest)
    dest = os.path.join(os.getcwd(), dest)
    # Staged beside the destination, so each entry lands by a rename after
    # plan_merge has judged it.
    dest_is_dir = os.path.isdir(dest)
    if dest.endswith("/") and not dest_is_dir:
        raise YoError(f'destination "{ui.shown(dest)}" is not a directory')
    if not dest_is_dir and len(sources) > 1:
        raise YoError(
            f'"{ui.shown(dest)}" is not an existing directory, which {len(sources)} '
            "sources need"
        )
    new_name = dest.rstrip("/") or "/"
    parent = dest if dest_is_dir else os.path.dirname(new_name)
    with naming(f"cannot stage a copy in {ui.shown(parent)}"):
        staging = tempfile.mkdtemp(prefix=".yo-cp-", dir=parent)
    try:
        with naming("the copy failed"):
            receive(sources, staging)
            moves: List[Tuple[str, str]] = []
            for name in sorted(os.listdir(staging)):
                target = os.path.join(dest, name) if dest_is_dir else new_name
                plan_merge(os.path.join(staging, name), target, moves)
        for landed, (staged, target) in enumerate(moves):
            counted = f"{landed} of {len(moves)} entries already landed"
            with naming(f"cannot place {ui.shown(target)} ({counted})"):
                os.replace(staged, target)
    except BaseException:
        # The copy's own failure is shown; a cleanup failure joins it on stderr.
        try:
            remove_staging(staging)
        except YoError as cleanup:
            ui.err(f"yo: {cleanup.message}")
        raise
    remove_staging(staging)


def remove_staging(path: str) -> None:
    # Every staged directory is u+rwx (unpack's mkdir), so rmtree can empty it.
    with naming(
        f'cannot remove the staging directory "{ui.shown(path)}"; delete it by hand'
    ):
        shutil.rmtree(path)
