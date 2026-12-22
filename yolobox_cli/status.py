"""yo status: the box's state, the checks of the guest, forwards and broker."""

from __future__ import annotations

import argparse
import contextlib
import shutil
from typing import Dict, Iterator, NamedTuple, Optional, Tuple

from . import aws, config, lifecycle, proc, release, sshx, state, ui
from .common import FACTS
from .config import GIB, HELPER, LUKS_DEVICE
from .lifecycle import DISK_FSTYPE_LUKS, DISK_FSTYPE_PLAIN, State
from .sshx import OPERATOR
from .ui import YoError


class Report:
    """The lines of the report, and whether one of them was a warning."""

    failed = False

    def warn(self, line: str) -> None:
        self.failed = True
        ui.out(line)

    @contextlib.contextmanager
    def reading(self, what: str) -> Iterator[None]:
        """A failing tool costs one line, never the rest of the report."""
        try:
            yield
        except YoError as failure:
            self.warn(f"{what}: WARNING cannot read it: {failure.message}")


class Check(NamedTuple):
    """One word of the guest's report: where it shows, what it should be, and what
    each other word it can be asks of the operator."""

    label: str
    good: str
    bad: Dict[str, str]


def guest_checks() -> Dict[str, Check]:
    """The check of each key of `yolobox-guest status`."""
    unproxied = {"inactive": f"restore it with: {state.yo_cmd('up')}"}
    # The guest's proxies of the forwarded sockets.
    proxies = {
        f"{FACTS[unit]}.socket": Check(
            f"proxy: {FACTS[unit]}.socket", "active", unproxied
        )
        for unit in ("op_agent_proxy_unit", "aws_broker_proxy_unit")
    }
    rebuild = f"NOT encrypted; rebuild and reboot: {state.box_cmd('bootstrap')}"
    vpn = "a VPN on the host likely owns its default route"
    # A full root disk keeps dhcpcd from writing resolv.conf.
    free = f"name resolution can fail; free space with: {state.yo_cmd('gc', '--yes')}"
    reclaim = (
        f"reclaim with: {state.yo_cmd('gc', '--deep', '--yes')}, or raise the ceiling "
        f"with: {state.box_cmd('disk-grow', '<GiB>')}"
    )
    return {
        **proxies,
        "egress": Check(f"egress: {FACTS['egress_unit']}.service", "active", {}),
        "fstype": Check(
            f"disk: {LUKS_DEVICE}", DISK_FSTYPE_LUKS, {DISK_FSTYPE_PLAIN: rebuild}
        ),
        "internet": Check("network: the internet", "ok", {"dead": vpn}),
        "dns": Check(
            "network: DNS", "ok", {"dead": "check the host's VPN or DNS filter"}
        ),
        "rootdisk": Check("network: the guest's root disk", "ok", {"full": free}),
        "rootfs_full": Check("disk: guest / is nearly full", "no", {"yes": reclaim}),
    }


def report_guest(report: Report, fields: Dict[str, str]) -> None:
    for key, check in guest_checks().items():
        word = fields.get(key, "")
        if word == check.good:
            ui.out(f"{check.label}: {word}")
        elif word in check.bad:
            report.warn(f"{check.label}: WARNING {word} — {check.bad[word]}")
        elif word:
            known = " nor ".join([check.good, *check.bad])
            report.warn(f"{check.label}: WARNING '{ui.shown(word)}', neither {known}")
        else:
            report.warn(f"{check.label}: WARNING {key} not reported")
    if fields.get("rootfs"):
        ui.out(f"disk: guest {ui.shown(fields['rootfs'])}")
    else:
        report.warn("disk: WARNING rootfs not reported")


def report_forward(report: Report, name: str, forward: sshx.Forward) -> None:
    """A guest forward's state: up, down with its probe's words, or not checked."""
    try:
        problem = sshx.forward_problem(forward)
    except sshx.Unreachable as lost:
        report.warn(f"{name}: guest forward not checked — {lost.message}")
        return
    if problem is None:
        ui.out(f"{name}: guest forward is up")
    else:
        fix = f"restore it with: {state.yo_cmd('up')}"
        report.warn(f"{name}: guest forward is down ({problem}) — {fix}")


def status_guest(report: Report) -> None:
    """The guest's side of the report."""
    op, rebuild = sshx.op_forward(), state.box_cmd("bootstrap")
    if op is None:
        ui.out("1password: not forwarded from this host, which has none")
    else:
        report_forward(report, "1password", op)
    completed = sshx.on_box(OPERATOR, [HELPER, "status"])
    if completed.returncode != 0:
        # A box built by another yo may lack the subcommand.
        report.warn(
            f"yolobox: {HELPER} status exited {completed.returncode} on the box"
            f"{proc.what_it_said(completed)}; run {rebuild}"
        )
        return
    lines = completed.stdout.splitlines()
    fields = dict(line.split("=", 1) for line in lines if "=" in line)
    built_by = ui.shown(fields.get("version", "")) or "nothing readable"
    source = ui.shown(fields.get("flake_ref", "")) or "an unreadable ref"
    line = (
        f"yolobox: host yo {config.YO_VERSION}, box built by {built_by} from {source}"
    )
    if not fields.get("flake_ref"):
        report.warn(f"{line} — run {rebuild}")
    # An unreleased yo has no version to compare.
    elif config.YO_VERSION in (release.UNRELEASED, built_by):
        ui.out(line)
    else:
        report.warn(f"{line} — the versions differ: run {rebuild}")
    report_guest(report, fields)


def report_aws(report: Report, unchecked: Optional[str]) -> None:
    """`unchecked` says why the guest forward is not probed (None: it is)."""
    allowed = None
    if shutil.which("aws") is not None:
        allowed = aws.aws_allowlist()
    if not allowed:
        config_path = state.tilde(aws.aws_config_path())
        ui.out(f"aws: disabled (no 'aws' CLI or no SSO profiles in {config_path})")
        return
    if unchecked is not None:
        ui.out(f"aws: guest forward not checked ({unchecked})")
        return
    report_forward(report, "aws", sshx.aws_broker_forward())
    # The broker must watch the process that keeps the box's forwards up.
    keepalive, pid = state.driver().keepalive_name, state.driver().keepalive_pid()
    broker = aws.observed_broker()
    if broker is None:
        sock = state.in_instance(state.AWS_BROKER_SOCK)
        report.warn(f"aws: no broker listens on this host's {sock}")
    elif broker.watch_pid == pid:
        ui.out(f"aws: broker healthy (watching {keepalive} pid {pid})")
    else:
        report.warn(
            f"aws: broker running but stale (watching pid {broker.watch_pid}, "
            f"{state.box.name}'s {keepalive} now has {f'pid {pid}' if pid else 'none'})"
        )


def observed() -> lifecycle.Seen:
    """The box's state. Only a look inside an initrd needs the lock, which creates
    the box's directories."""
    seen = lifecycle.observe(None)
    if seen.state is State.BUSY:
        with contextlib.suppress(state.BoxBusy), state.box_lock(wait=False) as held:
            return lifecycle.observe(held)
    return seen


def report_box(report: Report) -> Optional[str]:
    """The box and its guest; why no forward of it can be probed, or None."""
    # Every guest probe fails alike on a VM that is down, so say it once.
    seen = observed()
    if seen.state is not State.UP:
        report.warn(f"vm: {seen.message}")
        return "VM unreachable"
    try:
        if not sshx.bootstrapped():
            report.warn(f"yolobox: {sshx.not_bootstrapped_message()}")
            return "not bootstrapped"
        agent_problem = sshx.broken_agent_login()
        if agent_problem is not None:
            report.warn(f"agent: login fails — {agent_problem}")
        status_guest(report)
    except sshx.Unreachable as lost:
        report.warn(f"vm: lost while probing — {lost.message}")
        return "VM unreachable"
    return None


def cmd_status(args: argparse.Namespace) -> None:
    report, box = Report(), state.hypervisor()
    aws_unchecked: Optional[str] = "VM unreachable"
    with report.reading(box.name):
        proc.show(box.status_argv(), check=True)
    with report.reading("vm"):
        aws_unchecked = report_box(report)
    with report.reading("disk"):
        image: Optional[Tuple[str, int]] = box.disk_image()
        if image is not None:
            label, size = image
            ui.out(f"disk: image {label} allocates {size // GIB}GiB on this host")
    with report.reading("aws"):
        report_aws(report, aws_unchecked)
    if report.failed:
        raise YoError(None, code=1)
