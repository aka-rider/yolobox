"""The command line: what yo accepts, what it refuses before it acts, and the
answers that need no box or no tool.

Each test enters yo through World.run and reads its exit code, its output and
the world. A test names the fact the operator needs, not the sentence around it.
"""

import unittest
from unittest import mock

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
import world as worlds
from test_contract_ssh import stopped_box, up_box
from world import TOOL_NAMES, World

# The commit the fake nix resolves every ref to.
RESOLVED_COMMIT = "a" * 40
USAGE = 2
GIB = "must be a whole number of GiB greater than 0"
GROW = "disk-grow size must be a whole number"
PORT = "guest port must be a number from 1 to 65535"
UNKNOWN = "unrecognized arguments"
BAD_NAME = "not a usable machine name"
SOCKET = "socket path must be shorter"


class CliCase(unittest.TestCase):
    def answers(self, result, code, fact):
        self.assertEqual(result.code, code, result)
        self.assertIn(fact, result.err)


class Arguments(CliCase):
    def test_a_bad_command_name_size_port_or_flag_is_refused_before_anything_runs(self):
        with World("darwin") as world:
            for argv, fact in (
                (("bogus",), "invalid choice"),
                (("-m", "bad name", "status"), BAD_NAME),
                (("-m", "lima-x", "status"), BAD_NAME),
                (("-m", "x" * 56, "status"), BAD_NAME),
                (("up", "--memory", "4.5G"), GIB),
                (("up", "--memory", "0"), GIB),
                (("up", "--memory", "+4G"), GIB),
                (("up", "--disk", "0"), GIB),
                (("up", "--disk", "4.5G"), GIB),
                (("bootstrap", "--disk", "1G"), GIB),
                (("disk-grow", "1.5G"), GROW),
                (("disk-grow", "0"), GROW),
                (("disk-grow", "+4G"), GROW),
                (("disk-grow", "\u0663G"), GROW),
                (("disk-grow",), "the following arguments are required: GiB"),
                (("port", "0"), PORT),
                (("port", "70000"), PORT),
                (("up", "--mem", "4G"), UNKNOWN),
                (("down", "--cpus", "2"), UNKNOWN),
                (("down", "--memory", "4G"), UNKNOWN),
                (("up", "--memory", "1"), "must be at least 4 GiB, got 1"),
                (("up", "--disk", "1"), "must be at least 40 GiB, got 1"),
            ):
                with self.subTest(argv=argv):
                    self.answers(world.run(*argv), USAGE, fact)
            self.assertEqual(world.argv_log(), "")

    def test_cpus_outside_the_range_or_the_host_count_are_refused_before_anything(self):
        for cpus, values, fact in (
            (16, ("0", "16", "99", "x", "\u0663", "2.5"), "from 1 to 15"),
            (1, ("1", "2"), "this host has only 1 CPU"),
            (None, ("2",), "cannot read the host's CPU count"),
        ):
            with self.subTest(cpus=cpus), mock.patch.object(worlds, "HOST_CPUS", cpus):
                with World("linux") as world:
                    for value in values:
                        self.answers(world.run("up", "--cpus", value), USAGE, fact)
                    self.assertEqual(world.argv_log(), "")

    def test_a_name_too_long_for_the_ssh_sockets_is_refused_at_parse_time(self):
        with World("darwin") as world:
            world.home = "/" + "h" * 20
            room = 104 - len("%s/.lima//ssh-agent.sock" % world.home) - 18
            fits = world.run("-m", "x" * room, "status")
            self.assertNotIn(SOCKET, fits.err)
            mark = len(world.argv_log())
            self.answers(world.run("-m", "x" * (room + 1), "status"), USAGE, SOCKET)
            world.home = "/" + "d" * 104
            self.answers(world.run("status"), USAGE, SOCKET)
            self.assertEqual(world.argv_log()[mark:], "")


class Commands(CliCase):
    def test_help_version_and_topics_need_no_tool_installed(self):
        with World("darwin") as world:
            for name in TOOL_NAMES:
                world.remove_tool(name)
            for argv, fact in (
                (("--help",), "up"),
                (("help", "up"), "--cpus"),
                (("--version",), "yolobox"),
            ):
                with self.subTest(argv=argv):
                    result = world.run(*argv)
                    self.assertEqual(result.code, 0, result)
                    self.assertIn(fact, result.out)

    def test_an_operator_named_like_a_box_account_is_refused_before_any_change(self):
        for account in ("agent", "root"):
            with (
                self.subTest(account),
                mock.patch.object(worlds, "HOST_ACCOUNT", account),
                World("darwin") as world,
            ):
                result = world.run("up")
                self.assertNotEqual(result.code, 0, result)
                self.assertIn(account, result.err)
                self.assertEqual(world.event_log(), [])

    def test_a_missing_tool_is_named_and_nothing_is_created(self):
        for platform, tool in (
            ("darwin", "limactl"),
            ("darwin", "ssh"),
            ("linux", "virsh"),
            ("linux", "ssh"),
        ):
            with self.subTest(tool), World(platform) as world:
                world.remove_tool(tool)
                self.answers(world.run("up"), 1, f"yo: {tool} not found")
                self.assertEqual(world.event_log(), [])

    def test_gc_runs_both_helpers_and_shows_one_that_fails(self):
        with World("darwin") as world:
            up_box(world)
            for flags in ((), ("--deep",), ("--yes",), ("--deep", "--yes")):
                with self.subTest(flags=flags):
                    result = world.run("gc", *flags)
                    self.assertEqual(result.code, 0, result)
                    self.assertIn("nothing to remove", result.out)
            world.fail("ssh", "gc-user", 1, "gc-user: helper failed\n")
            result = world.run("gc", "--yes")
            self.answers(result, 1, "gc-user: helper failed")
            self.assertIn("nothing to remove", result.out)

    def test_a_box_lost_while_its_disk_is_read_names_status(self):
        with World("darwin") as world:
            stopped_box(world)
            world.drop_answer("ssh", "df -h /")
            self.answers(world.run("disk-grow", "50"), 1, "is it up? yo status")

    def test_bootstrap_builds_the_commit_it_resolved_and_refuses_a_bad_version(self):
        for version in ("v1.2.3", "main", "github:o/r/main"):
            with self.subTest(version=version), World("darwin") as world:
                world.box(exists=True)
                result = world.run("bootstrap", "--version", version)
                self.assertEqual(result.code, 0, result)
                (built,) = [e for e in world.event_log() if e["event"] == "rebuild"]
                self.assertIn(RESOLVED_COMMIT, built["ref"])
                # nix refuses a tree other than the one metadata saw.
                self.assertIn("?narHash=sha256-%s=#" % ("A" * 43), built["ref"])
                self.assertNotIn(version.rsplit("/", 1)[-1], built["ref"])
        with World("darwin") as world:
            world.box(exists=True)
            self.answers(world.run("bootstrap", "--version", "v1.2"), USAGE, "X.Y.Z")
            self.assertNotIn("rebuild", world.events)

    def test_port_forwards_to_loopback_only_and_only_on_linux(self):
        with World("darwin") as world:
            self.answers(world.run("port", "8080"), 64, "Linux")
        with World("linux") as world:
            absent = world.run("port", "8080")
            self.answers(absent, 1, "does not exist: create it with yo up")
            self.assertNotIn("'ssh'", world.argv_log())
            up_box(world)
            result = world.run("port", "8080")
            self.assertEqual(result.code, 0, result)
            (ours,) = [s for s in world.state["forwards"] if "8080" in s]
            self.assertTrue(ours.startswith("127.0.0.1:"), ours)

    def test_a_named_machine_whose_ssh_port_lima_mirrors_is_refused_before_any_change(
        self,
    ):
        # lima/yolobox.yaml mirrors guest TCP ports 1024-49151 onto the host's
        # 127.0.0.1, so a named machine's ssh port must lie above that range.
        with World("darwin") as world:
            for port in (1024, 49151):
                with self.subTest(port=port):
                    world.box(name="other", exists=True, ssh_port=port)
                    result = world.run("-m", "other", "up")
                    self.assertNotEqual(result.code, 0, result)
                    self.assertEqual(world.event_log(), [])


if __name__ == "__main__":
    unittest.main()
