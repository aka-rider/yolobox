"""The Mac's Lima instance: what yo reads from limactl's listing, which ports and
sizes it refuses, and the way out it prints for each refusal of its own.

Each test enters yo through World.run and reads its exit code, its output and
the world's events. A named machine is `other`, which lima lists with the ssh
port PORT; the remedies name it with `-m other`.
"""

import contextlib
import os
import re
import shlex
import subprocess
import unittest

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
from test_contract_lifecycle import (
    BOOTSTRAP,
    YoCase,
    initrd_box,
    running_box,
    stopped_encrypted_box,
)
from world import LIMA_CONFIG, World

NAMED = "other"
PORT = 60022
RECREATE = "yo -m other destroy --yes && yo -m other bootstrap"
MOUNTED = dict(LIMA_CONFIG, mounts=[{"location": "~"}])
ON = dict(power="running", stage="stage2")


@contextlib.contextmanager
def named_box(**fields):
    """A stopped, bootstrapped instance named other, which lima lists with PORT."""
    with World("darwin") as world:
        os.makedirs(os.path.join(world.home, ".lima", NAMED))
        facts = {"exists": True, "bootstrapped": True, "ssh_port": PORT, "events": []}
        world.box(name=NAMED, **dict(facts, **fields))
        yield world


# Each row: what is wrong, the named box's fields, the call that answers wrong,
# yo's arguments, and the words it must say (`!`: must not). Nothing may change.
# fmt: off
REFUSALS = (
    ("no port: status", dict(ssh_port=None), None, "status", (RECREATE,)),
    ("port 0: down", dict(ssh_port=0), None, "down", (RECREATE,)),
    ("a port that is a string", dict(ssh_port="60022"), None, "status", (RECREATE,)),
    ("a port that is a float", dict(ssh_port=1.5), None, "down", (RECREATE,)),
    ("a port above TCP's", dict(ssh_port=65536), None, "status", (RECREATE, "!edit")),
    ("no port: up", dict(ssh_port=None), None, "up", ()),
    ("port 0: up", dict(ssh_port=0), None, "up", ()),
    ("port 65536: up", dict(ssh_port=65536), None, "up", ()),
    ("the unlock probe", dict(ssh_port=0, power="running", stage="initrd"), None,
     "down", (RECREATE,)),
    ("not listed: status", dict(exists=False), None, "status",
     ("does not exist", "yo -m other up")),
    ("not listed: down", dict(exists=False), None, "down",
     ("does not exist", "yo -m other up")),
    ("the listing fails", {}, ("list --json", 1, "", ""), "status",
     ("failed (exit 1)", "!does not exist")),
    ("a garbled listing: status", {}, ("list --json", 0, "", "not json\n"), "status",
     ("not a JSON object", "!does not exist")),
    ("a garbled listing: up", dict(exists=False),
     ("list --json", 0, "", "not json\n"), "up",
     ("not a JSON object", "!does not exist")),
    ("a listing that is a list", dict(lima_listing=[1]), None, "up", ()),
    ("no config object", dict(lima_omit=("config",)), None, "up", ()),
    ("ssh is not an object", dict(lima_config=dict(LIMA_CONFIG, ssh="yes")), None,
     "up", ()),
    ("no status word", dict(lima_status=None), None, "up", ()),
    ("no memory", dict(lima_omit=["memory"]), None, "up", ("printed memory as",)),
    ("memory 0", dict(memory=0), None, "up", ("printed memory as",)),
    ("no cpus", dict(lima_omit=["cpus"]), None, "up", ("printed cpus as",)),
    ("cpus 0", dict(cpus=0), None, "up", ("printed cpus as",)),
    ("no disk", dict(lima_omit=["disk"]), None, "up", ("printed disk as",)),
    ("disk 0", dict(disk=0), None, "up", ("printed disk as",)),
    ("a disk limactl cannot read", {},
     ("list --json", 1, "limactl: disk unreadable\n", ""), "up --disk 45",
     ("limactl: disk unreadable", "!does the instance exist")),
    ("a disk of part of a GiB", dict(disk=(40 << 30) + 512), None, "up --disk 41",
     ("not a whole number of GiB",)),
    ("mounts", dict(lima_config=MOUNTED), None, "up --memory 8", ("mounts",)),
    ("a mounts value that is a string",
     dict(lima_config=dict(LIMA_CONFIG, mounts="yes")), None, "up", ("mounts",)),
    ("a mounts value that is an object",
     dict(lima_config=dict(LIMA_CONFIG, mounts={"location": "/x"})), None, "up",
     ("mounts",)),
    ("ssh over vsock",
     dict(lima_config=dict(LIMA_CONFIG, ssh=dict(LIMA_CONFIG["ssh"], overVsock=True))),
     None, "up", ("overVsock",)),
    ("broken, a size", dict(power="Broken"), None, "up --memory 4",
     ("nothing starts or stops it", "yo -m other up --memory 4")),
    ("broken: down", dict(power="Broken"), None, "down",
     ("lima reports other as Broken", "limactl list")),
    ("broken: status", dict(power="Broken"), None, "status", ()),
    ("broken, no reason", dict(power="Broken"), None, "up",
     ("prints no reason", "Do not delete")),
    ("broken: up", dict(power="Broken", lima_errors=["disk image is gone"]), None,
     "up", ("disk image is gone", "Do not delete")),
    ("broken: down with a reason",
     dict(power="Broken", lima_errors=["disk image is gone"]), None, "down",
     ("disk image is gone", "Do not delete")),
    ("Installing", dict(lima_status="Installing"), None, "up --memory 8",
     ("yo -m other down && yo -m other up --memory 8",)),
    ("Starting", dict(lima_status="Starting"), None, "up --memory 8",
     ("yo -m other down && yo -m other up --memory 8",)),
    ("Stopping", dict(lima_status="Stopping"), None, "up --memory 8",
     ("yo -m other down && yo -m other up --memory 8",)),
    ("a size on a running bootstrap", dict(ON, bootstrapped=False), None,
     "bootstrap --version v1.2.3 --memory 8",
     ("yo -m other down && yo -m other bootstrap --memory 8",)),
    ("the hint of a named box", dict(power="running", stage="none"), None, "ssh true",
     ("is it up? yo -m other status",)),
)
# fmt: on


class DarwinLima(YoCase):
    def test_what_yo_cannot_drive_is_refused_and_changes_nothing(self):
        for name, fields, fault, argv, words in REFUSALS:
            with self.subTest(name), named_box(**fields) as world:
                if fault:
                    match, code, err, out = fault
                    world.fail("limactl", match, code, err, out=out)
                wanted = [w for w in words if not w.startswith("!")]
                result = self.fails(world, ["-m", NAMED, *argv.split()], *wanted)
                for word in words:
                    if word.startswith("!"):
                        self.assertNotIn(word[1:], result.err)
                self.assertEqual(world.event_log(), [], world.argv_log())
                if fields.get("ssh_port", PORT) != PORT or "exists" in fields:
                    self.assertNotIn("'ssh'", world.argv_log())

    def test_the_macs_ram_caps_the_memory_of_a_new_or_stopped_box(self):
        with World("darwin") as world:
            self.fails(world, ("up", "--memory", "17"))
            self.assertFalse(world.state["exists"])
            self.assertEqual(world.event_log(), [])
        with named_box() as world:
            argv = ("-m", NAMED, "up", "--memory", "32")
            self.fails(world, argv, "at most --memory 16")
            world.fail("sysctl", "hw.memsize", 0, "", out="lots\n")
            argv = ("-m", NAMED, "up", "--memory", "4")
            self.fails(world, argv, "not a number of bytes")
            self.assertEqual(world.event_log(), [])

    def test_a_new_named_box_gets_a_port_beside_instances_yo_did_not_make(self):
        # Lima lists port 0 for an instance whose port it picks at each start.
        ports = (0, 49152)
        neighbours = [
            {"name": f"lima{port}", "config": {"ssh": {"localPort": port}}}
            for port in ports
        ]
        with World("darwin") as world:
            world.box(name=NAMED, exists=False, lima_neighbours=neighbours)
            self.ok(world, "-m", NAMED, "up")
            self.assertGreater(world.state["ssh_port"], 49152)

    def test_a_setting_that_protects_nothing_is_not_reported(self):
        for fields in ({"propagateProxyEnv": True}, {"vmType": "qemu"}):
            with self.subTest(fields=fields), World("darwin") as world:
                stopped_encrypted_box(world, lima_config=dict(LIMA_CONFIG, **fields))
                result = self.ok(world, "up")
                self.assertNotIn("departs", result.out + result.err)

    def test_a_host_mount_is_undone_by_the_one_limactl_edit_the_refusal_names(self):
        with World("darwin") as world:
            stopped_encrypted_box(world, lima_config=MOUNTED)
            result = self.fails(world, ("up",), "yo down && ", " && yo up")
            self.assertNotIn("destroy --yes", result.err)
            # The chain's first step works on a stopped box and on a running one.
            self.ok(world, "down")
            world.box(power="running", stage="stage2")
            self.ok(world, "down")
            edits = re.findall(r"limactl \S+ edit .*?'[^']*'", result.err)
            self.assertEqual(len(edits), 1, result.err)
            env = dict(os.environ, PATH=world.bin, HOME=world.home)
            done = subprocess.run(shlex.split(edits[0]), env=env, capture_output=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.ok(world, "up")

    def test_a_failing_listing_stops_destroy_and_quotes_limactl(self):
        for argv in (("destroy", "--yes"), ("destroy",)):
            with self.subTest(argv=argv), World("darwin") as world:
                world.box(exists=True)
                world.fail("limactl", "--json", 1, "limactl: boom\n")
                result = self.fails(world, argv, "limactl: boom")
                self.assertNotIn("nothing to destroy", result.out)
                self.nothing_happened(world, "delete")

    def test_a_stop_that_hangs_or_fails_names_the_kill_that_is_safe_there(self):
        # Each row: the box, the stop that goes wrong, the command, words said and
        # not said. `kill -9` of a whole VM is named only past the initrd.
        cases = (
            (
                running_box,
                "stop",
                ("down",),
                (
                    "yo ssh true succeeds",
                    "kill -9",
                    "systemctl reboot",
                    "do not kill the hostagent",
                ),
                (),
            ),
            (
                initrd_box,
                "--force",
                ("down",),
                ("kill -9", "limactl hostagent"),
                ("reboot",),
            ),
            (
                lambda w: w.box(exists=True),
                "stop",
                BOOTSTRAP,
                (
                    "box did not stop",
                    "limactl stop --force yolobox",
                    "re-run yo bootstrap",
                ),
                ("kill -9", "do not kill"),
            ),
        )
        for arrange, stop, argv, words, absent in cases:
            for setup in ("hang", "fail"):
                with (
                    self.subTest(stop=stop, argv=argv, setup=setup),
                    World("darwin") as world,
                ):
                    arrange(world)
                    if setup == "hang":
                        world.hang("limactl", stop)
                    else:
                        world.fail("limactl", stop, 1, "stop failed\n")
                    result = self.fails(world, argv, *words)
                    if stop == "stop":
                        self.assertEqual(world.state["power"], "running")
                    for word in absent:
                        self.assertNotIn(word, result.err)
                    if stop == "stop":
                        self.assertNotIn("'--force'", world.argv_log())

    def test_down_on_an_initrd_it_cannot_judge_names_a_forced_stop_on_a_condition(self):
        unknown = "If you know nothing is encrypting"
        cases = (
            (None, ("limactl stop --force yolobox",)),
            (
                "no route\n",
                (
                    "does not let yo look inside (the probe exited 255",
                    "no route",
                    unknown,
                ),
            ),
            (
                "Permission denied (publickey).\n",
                (
                    "does not let yo look inside",
                    "lima's key",
                    "then run the command again",
                    unknown,
                ),
            ),
        )
        for probe, words in cases:
            with self.subTest(probe=probe), World("darwin") as world:
                initrd_box(world, ask_pending=probe is not None)
                if probe:
                    world.fail("ssh", "ask-password", 255, probe)
                self.fails(world, ("down",), *words)
                self.assertEqual(world.state["power"], "running")
                self.assertNotIn("'--force'", world.argv_log())
                self.nothing_happened(world, "force_stop")

    def test_a_port_that_never_answers_after_start_fails_at_the_deadline(self):
        with World("darwin") as world:
            stopped_encrypted_box(world)
            world.after("limactl", "start", stage="none")
            waited = "did not come up within 600 s on 127.0.0.1:%d"
            self.fails(
                world,
                ("up",),
                waited % world.state["ssh_port"],
                "limactl list",
                "ha.stderr.log",
                "serialv.log",
            )

    def test_a_stranger_listening_beside_the_hostagent_gets_no_root_login(self):
        with World("darwin") as world:
            initrd_box(world, ask_pending=True)
            both = "p%d\np999999\n" % world.state["host_agent_pid"]
            world.fail("lsof", "", 0, "", out=both)
            self.fails(world, ("down",), "so yo does not connect")
            self.nothing_happened(world, "root_login", "stop", "force_stop")
            self.assertEqual(world.state["power"], "running")

    def test_a_listener_that_cannot_be_proven_refuses_up_and_quotes_lsof(self):
        with World("darwin") as world:
            running_box(world)
            world.fail("lsof", "-iTCP", 1, "lsof: no permission\n")
            self.fails(world, ("up",), "cannot prove", "lsof: no permission")
            self.nothing_happened(world, "forward")


if __name__ == "__main__":
    unittest.main()
