"""What the Linux host must hold before a box runs: libvirt's daemon, the passt
directory's ACL, the resolver's SELinux label, the bindable ports and the memory.
Each case enters yo through World.run and reads the exit code, the message and
whether the box changed.
"""

import errno
import unittest
from unittest import mock

import shell_harness  # noqa: F401 loads the home guard before any test runs
import world as world_module
from test_contract_lifecycle import (
    YoCase,
    events_named,
    stopped_encrypted_box,
    what_happened,
)
from world import VM_USER, World

KIB_PER_GIB = 1 << 20  # /proc/meminfo and virsh speak KiB
MEMINFO = "/proc/meminfo"
PORT_RANGE = "/proc/sys/net/ipv4/ip_local_port_range"
RESOLV_CONF = world_module.FACTS["host_resolv_conf"]
HOST_SETUP = world_module.REPO + "/linux/host-setup.sh"
RELABEL = 'restorecon -F "$(readlink -f %s)"' % RESOLV_CONF
VM = "user:%s" % VM_USER


def listing(*entries):
    """What `getfacl` prints for the passt directory, with these entry lines."""
    head = ["# file: run/libvirt/qemu/passt", "user::rwx"]
    return "\n".join([*head, *entries, "group::r-x", "other::r-x", ""])


def meminfo(total_gib, available_gib, less_kib=0):
    return "MemTotal: %d kB\nMemAvailable: %d kB\n" % (
        total_gib * KIB_PER_GIB - less_kib,
        available_gib * KIB_PER_GIB,
    )


def domain_xml(name, start, end):
    return (
        "<domain><name>%s</name><devices><interface type='user'><portForward>"
        "<range start='%d' end='%d'/></portForward></interface></devices></domain>"
        % (name, start, end)
    )


MASK_CUT = listing(VM + ":rwx", "mask::r-x")
READ_ONLY = listing(VM + ":r--", "mask::rwx")
LIES = listing(VM + ":r--\t#effective:rwx", "mask::rwx")
WRITABLE_LIE = listing(VM + ":rwx\t#effective:r--", "mask::rwx")
NO_ENTRY = listing("mask::rwx")
NO_MASK = listing(VM + ":rwx")
# Each row: what is wrong with the host, the world's fields that make it so (`fail`
# and `remove` are one tool's answer and an absent tool), and what yo must say (None:
# the start succeeds).
START_REFUSALS = (
    ("the mask cuts the entry to read-only", dict(acl=MASK_CUT), "setfacl"),
    ("a comment says rwx for a read-only entry", dict(acl=LIES), "setfacl"),
    ("the entry is read-only", dict(acl=READ_ONLY), "setfacl"),
    ("no entry for the vm user", dict(acl=NO_ENTRY), "has no ACL entry"),
    ("the listing has an entry and no mask", dict(acl=NO_MASK), "no mask"),
    ("a comment says read-only for a writable entry", dict(acl=WRITABLE_LIE), None),
    (
        "getfacl cannot read the directory",
        dict(fail=("getfacl", "passt", 1, "getfacl: No such file\n")),
        "cannot read the ACL",
    ),
    ("the host has no getfacl", dict(remove="getfacl"), "getfacl not found"),
    (
        "the resolver's label has no type field",
        dict(resolver_label="system_u:object_r"),
        RELABEL,
    ),
    ("the resolver's label cannot be read", dict(resolver_label=None), "cannot read"),
    (
        "both gaps: the ACL fix is named first",
        dict(acl=READ_ONLY, resolver_label="system_u:object_r"),
        "setfacl",
    ),
)

# Each row: the daemon's fields, and whether `down` on a stopped box is accepted.
VERSIONS = (
    ("daemon 12.2.0 is the minimum", {"daemon_version": "12.2.0"}, True),
    ("daemon 12.10.0 is newer, field by field", {"daemon_version": "12.10.0"}, True),
    ("daemon 13.0.0", {"daemon_version": "13.0.0"}, True),
    ("daemon 12.1.9 is older", {"daemon_version": "12.1.9"}, False),
    ("daemon 11.9.0 is older", {"daemon_version": "11.9.0"}, False),
    (
        "the client library is 13.0.0 but the daemon 12.1.0",
        {"library_version": "13.0.0", "daemon_version": "12.1.0"},
        False,
    ),
)

# Each row: the port range file's text (or the error reading it), and what yo
# says (None: accepted).
PORT_WINDOWS = (
    ("the ephemeral range ends at the top", "32768\t65535\n", "no host port is left"),
    ("a range that ends above the top", "32768 70000\n", "no host port is left"),
    ("one port is left at the top", "32768\t65534\n", None),
    ("a file that is not two numbers", "32768\n", "not two port numbers"),
    (
        "an unreadable file",
        OSError(errno.EACCES, "Permission denied"),
        "cannot read " + PORT_RANGE,
    ),
)

# One run each. `meminfo` is the host's MemTotal and MemAvailable; `others` maps a
# domain that is active to (state, KiB of max memory, or its dominfo text); `fail`
# is one virsh call that answers with an error; `expect` None means accepted.
MEMORY_CASES = (
    dict(
        label="one KiB over the fit: 28 GiB is refused and 27 is named",
        argv=("up", "--memory", "28"),
        meminfo=meminfo(32, 32, less_kib=1),
        expect=["--memory 28 does not fit", "ask for at most --memory 27"],
    ),
    dict(
        label="exactly the fit is accepted",
        argv=("up", "--memory", "28"),
        meminfo=meminfo(32, 32),
        expect=None,
    ),
    dict(
        label="another domain holds 10 GiB, so 20 GiB does not fit",
        argv=("up", "--memory", "20"),
        meminfo=meminfo(32, 32),
        others={"other": ("running", 10 * KIB_PER_GIB)},
        expect=["--memory 20 does not fit", "other", "stop another domain"],
    ),
    dict(
        label="a live domain's dominfo fails: no memory is guessed",
        argv=("up", "--memory", "4"),
        meminfo=meminfo(32, 32),
        others={"other": ("running", 10 * KIB_PER_GIB)},
        fail=("virsh", "dominfo other"),
        expect=["virsh dominfo other failed"],
    ),
    dict(
        label="a live domain's dominfo has no max memory line",
        argv=("up", "--memory", "4"),
        meminfo=meminfo(32, 32),
        others={"other": ("running", "Name: other\n")},
        expect=["printed no Max memory in KiB"],
    ),
    dict(
        label="a host too small for the smallest box, another domain up",
        argv=("up", "--memory", "4"),
        meminfo=meminfo(8, 8),
        others={"other": ("running", 6 * KIB_PER_GIB)},
        expect=["stop another domain"],
    ),
    dict(
        label="host memory cannot be read",
        argv=("up", "--memory", "4"),
        meminfo=OSError(errno.EACCES, "Permission denied"),
        expect=["cannot read /proc/meminfo"],
    ),
    dict(
        label="a stopped box's start leaves no smaller size: free memory is named",
        argv=("up",),
        stopped=True,
        meminfo=meminfo(32, 6),
        expect=["free host memory"],
        absent=["ask for at most"],
    ),
    dict(
        label="no MemAvailable line: nothing is created",
        argv=("up", "--memory", "4"),
        meminfo="MemTotal: 33554432 kB\n",
        expect=["MemAvailable"],
    ),
    dict(
        label="the size asked is judged, not the 16 GiB the box is defined with",
        argv=("up", "--memory", "4"),
        stopped=True,
        defined=16 << 30,
        meminfo=meminfo(32, 10),
        expect=None,
    ),
    dict(
        label="a new 16 GiB box does not fit beside the free memory",
        argv=("up",),
        meminfo=meminfo(32, 18),
        expect=["16 GiB of memory does not fit", "ask for at most --memory 14"],
    ),
    dict(
        label="a 12 GiB host has room for 8 GiB only",
        argv=("up",),
        meminfo=meminfo(12, 12),
        expect=["ask for at most --memory 8"],
    ),
    dict(
        label="a box larger than MemTotal is refused on the total",
        argv=("up", "--memory", "40"),
        meminfo=meminfo(32, 2),
        expect=["--memory 40 does not fit", "reads MemTotal"],
        absent=["reads MemAvailable"],
    ),
    dict(
        label="disk-grow judges the 4 GiB the stopped box starts with, not 16",
        argv=("disk-grow", "50"),
        stopped=True,
        meminfo=meminfo(32, 10),
        expect=None,
    ),
)


def active_domain(name, record):
    """A state["others"] record: its state, and max memory in KiB or the dominfo text."""
    state, size = record
    if isinstance(size, str):
        return {"state": state, "info": size}
    return {"state": state, "kib": size, "xml": domain_xml(name, 1, 2)}


class HostPreconditions(YoCase):
    def test_a_start_the_host_cannot_serve_is_refused_and_changes_nothing(self):
        for label, fields, expect in START_REFUSALS:
            with self.subTest(label), World("linux") as world:
                stopped_encrypted_box(world)
                fields = dict(fields)
                if "remove" in fields:
                    world.remove_tool(fields.pop("remove"))
                if "fail" in fields:
                    world.fail(*fields.pop("fail"))
                world.box(**fields)
                result = world.run("up")
                if expect is None:
                    self.assertEqual(result.code, 0, what_happened(world, result))
                    continue
                self.assertNotEqual(result.code, 0, what_happened(world, result))
                self.assertIn(expect, result.err, what_happened(world, result))
                self.assertEqual(world.state["power"], "off")
                self.assertEqual(events_named(world, "start"), [])

    def test_a_resolver_relabelled_during_a_bootstrap_stops_its_restart(self):
        with World("linux") as world:
            relabelled = "system_u:object_r:user_tmp_t:s0"
            world.after("virsh", "shutdown", resolver_label=relabelled)
            result = world.run("bootstrap", "--version", "v1.2.3")
            self.assertNotEqual(result.code, 0, what_happened(world, result))
            self.assertIn("sudo restorecon", result.err)
            self.assertEqual(world.state["power"], "off")

    def test_the_daemon_version_decides_and_a_bad_one_is_an_error(self):
        for label, fields, accepted in VERSIONS:
            with self.subTest(label), World("linux") as world:
                stopped_encrypted_box(world)
                world.box(**fields)
                result = world.run("down")
                if accepted:
                    self.assertEqual(result.code, 0, what_happened(world, result))
                    continue
                self.assertNotEqual(result.code, 0, what_happened(world, result))
                self.assertIn("older than 12.2.0", result.err)
                self.assertIn(HOST_SETUP, result.err)
        for daemon in ("garbage", "12.x"):
            with self.subTest(daemon=daemon), World("linux") as world:
                stopped_encrypted_box(world)
                world.box(daemon_version=daemon)
                result = world.run("down")
                self.assertNotEqual(result.code, 0, what_happened(world, result))
                self.assertIn("cannot find the daemon's version", result.err)
                self.assertIn("virsh version --daemon", result.err)

    def test_the_port_window_is_read_on_every_command(self):
        for label, text, expect in PORT_WINDOWS:
            with self.subTest(label), World("linux") as world:
                stopped_encrypted_box(world)
                routed = {PORT_RANGE: text}
                with mock.patch.dict(world_module.ROUTED_FILES, routed):
                    result = world.run("down")
                if expect is None:
                    self.assertEqual(result.code, 0, what_happened(world, result))
                    continue
                self.assertNotEqual(result.code, 0, what_happened(world, result))
                self.assertIn(expect, result.err, what_happened(world, result))

    def test_a_port_window_with_every_port_taken_refuses_a_forward(self):
        # The window starts at 49152 whatever the ephemeral range.
        with World("linux") as world:
            stopped_encrypted_box(world)
            self.assertEqual(world.run("up").code, 0)
            forwards = world.state["forwards"]
            full = domain_xml("full", 49152, 65535)
            world.box(others={"full": {"state": "shut off", "xml": full}})
            routed = {PORT_RANGE: "32768\t40000\n"}
            with mock.patch.dict(world_module.ROUTED_FILES, routed):
                result = world.run("port", "8080")
            self.assertNotEqual(result.code, 0, what_happened(world, result))
            self.assertIn("no free host port in 49152-65535", result.err)
            self.assertEqual(world.state["forwards"], forwards)

    def test_memory_is_judged_by_the_table(self):
        for case in MEMORY_CASES:
            with self.subTest(case["label"]), World("linux") as world:
                if "defined" in case:
                    world.box(memory=case["defined"])
                if case.get("stopped"):
                    stopped_encrypted_box(world)
                others = {
                    name: active_domain(name, record)
                    for name, record in case.get("others", {}).items()
                }
                world.box(others=others)
                if "fail" in case:
                    world.fail(case["fail"][0], case["fail"][1], 1, "error: boom\n")
                routed = {MEMINFO: case["meminfo"]}
                with mock.patch.dict(world_module.ROUTED_FILES, routed):
                    result = world.run(*case["argv"])
                if case["expect"] is None:
                    self.assertEqual(result.code, 0, what_happened(world, result))
                    continue
                self.assertNotEqual(result.code, 0, what_happened(world, result))
                for text in case["expect"]:
                    self.assertIn(text, result.err, what_happened(world, result))
                for text in case.get("absent", []):
                    self.assertNotIn(text, result.err, what_happened(world, result))
                self.assertEqual(world.events, [], what_happened(world, result))

    def test_a_passt_bind_failure_with_the_acl_still_short_names_the_fix(self):
        with World("linux") as world:
            stopped_encrypted_box(world)
            # Good when yo checks the ACL before the start, short after the bind
            # fails: another passt domain's start narrowed the mask.
            world.after("getfacl", "passt", acl=READ_ONLY)
            world.fail(
                "virsh", "start", 1, "error: Failed to bind UNIX domain socket\n"
            )
            self.fails(world, ("up",), "setfacl")
            self.assertEqual(world.state["power"], "off")


if __name__ == "__main__":
    unittest.main()
