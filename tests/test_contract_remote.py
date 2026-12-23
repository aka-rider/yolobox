"""A box on another host, attached through ssh://: which addresses are a box, what
an attach writes, what a refused attach or command leaves behind, the host's
command each refusal names, and what destroy removes.

The remote box is a host in the fake world (World.remote), with its own banner, host
key and guest. Each test enters yo through World.run. Its directory is named by the
address's slug, the same on a Mac and on Linux.
"""

import os
import unittest

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
from world import DISK_SEED, World, host_key_b64

ADDRESS = "ssh://me@box.example.test"
MOVED = "ssh://me@box.example.test:2222"
IPV6 = "ssh://me@[2001:db8::1]:2222"
INSTANCES = os.path.join(".local", "state", "yolobox", "instances")
# The names those addresses take on this device.
BOX = "ssh_box.example.test"
MOVED_BOX = "ssh_box.example.test_2222"
IPV6_BOX = "ssh_2001-db8--1_2222"
HOST_YO = "ssh -A HOST yo -m INSTANCE"
# The directory a plain box of this host takes.
TAKEN_DIR = {
    "darwin": os.path.join(".lima", "box"),
    "linux": os.path.join(INSTANCES, "box"),
}
# Refused by the address rules before anything is read, each with the fact the
# message gives where it is one rule's own.
BAD_ADDRESSES = [
    ("ssh://me:secret@box.example.test", ""),
    ("ssh://me@box.example.test/path", ""),
    ("ssh://me@box.example.test?x=1", ""),
    ("ssh://me@box.example.test:0", ""),
    ("ssh://me@box example.test", ""),
    ("ssh://me@box.example.test\x07", ""),
    ("ssh://me@box.example.test\n", "printable ASCII"),
    ("ssh://me@box\texample.test", "printable ASCII"),
    ("ssh://me@bøx.example.test", "printable ASCII"),
    ("ssh://me@box..example.test", "DNS name"),
    ("ssh://me@box.-example.test", "DNS name"),
    ("ssh://me@box.%s.test" % ("a" * 64), "DNS name"),
    ("ssh://me@[fe80::1%25eth0]:2222", "DNS name"),
    ("ssh://me@[fe80::1%eth0]", "DNS name"),
    ("ssh://me@[2001:db8::1", ""),
    ("ssh://me@2001:db8::1", ""),
    ("ssh://agent@box.example.test", ""),
    ("https://box.example.test", ""),
    ("ssh://me@%s.example" % ("a" * 60), "unix socket path"),
    ("ssh://me@%s.example" % ("k" * 50), "unix socket path"),
]


def box_file(world, name, box=BOX):
    """The text of a file in the remote box's directory, or None."""
    path = os.path.join(world.home, INSTANCES, box, name)
    if not os.path.exists(path):
        return None
    with open(path) as handle:
        return handle.read()


class RemoteContract:
    """The contract, run on one host. Subclasses set `platform`."""

    platform = None

    def attach(self, world, address=ADDRESS):
        result = world.run("-m", address, "up")
        self.assertEqual(result.code, 0, result)
        return result

    def refused(self, result, *facts, code=1):
        self.assertEqual(result.code, code, result)
        for fact in facts:
            self.assertIn(fact, result.err, result)

    def assert_nothing_written(self, world):
        """No box state. The lock file a refused command takes is not one."""
        self.assertEqual(world.event_log(), [])
        self.assertFalse(os.path.exists(os.path.join(world.home, INSTANCES)))

    def test_an_address_that_cannot_be_a_box_is_a_usage_error_and_writes_nothing(self):
        with World(self.platform) as world:
            world.remote()
            for address, fact in BAD_ADDRESSES:
                with self.subTest(address=address):
                    self.refused(world.run("-m", address, "up"), fact, code=2)
            sized = world.run("-m", ADDRESS, "up", "--memory", "4")
            self.refused(sized, code=2)
            self.assert_nothing_written(world)

    def test_an_attach_pins_the_key_and_shows_its_fingerprint_once(self):
        with World(self.platform) as world:
            world.remote(host="yolobox-box.example.test")
            address = "ssh://me@yolobox-box.example.test"
            first = self.attach(world, address)
            self.assertIn("SHA256:", first.out + first.err)
            pinned = box_file(world, "known_hosts", "ssh_yolobox-box.example.test")
            self.assertIn(host_key_b64(DISK_SEED), pinned)
            again = self.attach(world, address)
            self.assertNotIn("SHA256:", again.out + again.err)

    def test_port_22_and_an_upper_case_host_are_the_same_box(self):
        with World(self.platform) as world:
            world.remote()
            first = self.attach(world)
            self.assertIn("SHA256:", first.out + first.err)
            for spelling in (
                "ssh://me@box.example.test:22",
                "ssh://me@BOX.example.test",
            ):
                with self.subTest(spelling=spelling):
                    again = self.attach(world, spelling)
                    self.assertNotIn("SHA256:", again.out + again.err)
            self.assertEqual(os.listdir(os.path.join(world.home, INSTANCES)), [BOX])

    def test_an_ipv6_box_attaches_and_its_hook_quotes_the_address(self):
        with World(self.platform) as world:
            world.remote(host="2001:db8::1", port=2222)
            unattached = world.run("-m", IPV6, "ssh", "true")
            self.refused(unattached, "attach first", "-m '%s' up" % IPV6)
            self.attach(world, IPV6)
            hook = box_file(world, "user.ssh.config", IPV6_BOX)
            self.assertIn("'%s'" % IPV6, hook)
            world.remote(host="2001:db8::1", port=2222, reachable=False)
            result = world.run("_ensure-forwards", IPV6)
            self.refused(result, "2001:db8::1", "%s status" % HOST_YO)
            self.assertEqual(len(result.err.strip().splitlines()), 1, result.err)

    def test_a_host_of_a_tailnet_name_length_fits_the_socket_paths(self):
        host = "yolobox-ops.tail.example.site"
        with World(self.platform) as world:
            world.remote(host=host)
            self.attach(world, "ssh://me@" + host)

    def test_a_local_box_and_a_remote_box_with_the_same_first_label_coexist(self):
        with World(self.platform) as world:
            world.remote()
            local = os.path.join(world.home, TAKEN_DIR[self.platform])
            os.makedirs(local)
            self.attach(world)
            self.assertEqual(os.listdir(local), [])
            self.assertIsNotNone(box_file(world, "user.ssh.config"))

    def test_what_is_no_bootstrapped_box_is_refused_with_nothing_written(self):
        with World(self.platform) as world:
            for fields, fact in (
                ({"banner": "initrd"}, ""),
                ({"banner": "seed"}, ""),
                ({"banner": "text"}, "cannot reach"),
                ({"reachable": False}, "%s up" % HOST_YO),
            ):
                with self.subTest(fields=fields):
                    world.remote(**fields)
                    self.refused(world.run("-m", ADDRESS, "up"), fact)
                    self.assert_nothing_written(world)

    def test_another_command_before_an_attach_names_the_attach(self):
        with World(self.platform) as world:
            world.remote()
            result = world.run("-m", ADDRESS, "ssh", "true")
            self.refused(result, "attach first", "-m %s up" % ADDRESS)
            self.assertEqual(world.steps(), [])

    def test_a_failed_first_attach_keeps_the_box_attached_and_the_same_up_finishes_it(
        self,
    ):
        junk = {"tool": "ssh", "match": "cat /etc/ssh/ssh_host_", "code": 0}
        for fields, fault, fact in (
            ({"agent_login": False}, None, ""),
            ({"host_key_lines": "ssh-rsa BAD not-base64!\n"}, None, "not valid base64"),
            ({}, dict(junk, err="", out="junk\n"), ""),
        ):
            with (
                self.subTest(fields=fields, fault=fault),
                World(self.platform) as world,
            ):
                world.remote(**fields)
                if fault:
                    world.fail(**fault)
                failed = world.run("-m", ADDRESS, "up")
                self.refused(failed, fact)
                self.assertIsNotNone(box_file(world, "user.ssh.config"))
                if "host_key_lines" in fields:
                    self.assertIsNone(box_file(world, "known_hosts"))
                before = len(world.event_log())
                for command in ("down", "status"):
                    result = world.run("-m", ADDRESS, command)
                    self.assertNotEqual(result.code, 0, result)
                self.assertEqual(len(world.event_log()), before)
                world.remote()
                # No other login pins a key, or the next `up` would show no fingerprint.
                pin = box_file(world, "known_hosts")
                login = world.run("-m", ADDRESS, "ssh", "true")
                self.assertEqual(box_file(world, "known_hosts"), pin)
                if pin is None:
                    self.assertIn(
                        "not pinned yet: run yo -m %s up" % ADDRESS, login.err
                    )
                finished = self.attach(world)
                said = failed.out + failed.err + finished.out + finished.err
                self.assertIn("SHA256:", said)

    def test_a_failed_re_attach_keeps_the_box_attached_and_up_works_again(self):
        with World(self.platform) as world:
            world.remote()
            self.attach(world)
            for fields in ({"agent_login": False}, {"reachable": False}):
                with self.subTest(fields=fields):
                    world.remote(**fields)
                    self.refused(world.run("-m", ADDRESS, "up"))
                    result = world.run("-m", ADDRESS, "ssh", "true")
                    self.assertNotIn("attach first", result.err)
            world.remote()
            self.attach(world)

    def test_an_address_with_another_port_is_another_box(self):
        with World(self.platform) as world:
            world.remote()
            self.attach(world)
            moved = world.run("-m", MOVED, "ssh", "true")
            self.refused(moved, "attach first", "-m %s up" % MOVED)
            self.assertEqual(world.steps(), [])
            self.attach(world, MOVED)
            self.assertIsNotNone(box_file(world, "user.ssh.config", MOVED_BOX))
            self.assertIsNotNone(box_file(world, "user.ssh.config", BOX))

    def test_a_host_only_command_names_the_host_remedy_and_changes_nothing(self):
        with World(self.platform) as world:
            world.remote()
            self.attach(world)
            before = len(world.event_log())
            for fields, command, remedy in (
                ({"reachable": False}, ("status",), "%s status" % HOST_YO),
                ({"banner": "initrd"}, ("up",), "%s up" % HOST_YO),
                ({}, ("down",), "%s down" % HOST_YO),
                ({}, ("bootstrap",), "%s bootstrap" % HOST_YO),
                ({}, ("disk-grow", "45"), "%s disk-grow" % HOST_YO),
                ({}, ("port", "8080"), ""),
                ({}, ("up", "--memory", "4"), ""),
            ):
                with self.subTest(command=command, fields=fields):
                    world.remote(**fields)
                    result = world.run("-m", ADDRESS, *command)
                    self.assertNotEqual(result.code, 0, result)
                    self.assertIn(remedy, result.err, result)
                    self.assertEqual(world.steps(), [])
            self.assertEqual(len(world.event_log()), before)

    def test_the_hook_fails_in_one_line_naming_the_boxs_address_and_host_status(self):
        with World(self.platform) as world:
            world.remote()
            self.attach(world)
            world.remote(reachable=False)
            result = world.run("_ensure-forwards", ADDRESS)
            self.refused(result, "box.example.test", "%s status" % HOST_YO)
            self.assertEqual(len(result.err.strip().splitlines()), 1, result.err)

    def test_destroy_removes_only_this_devices_registration(self):
        with World(self.platform) as world:
            world.remote()
            self.attach(world)
            result = world.run("-m", ADDRESS, "destroy", "--yes")
            self.assertEqual(result.code, 0, result)
            self.assertFalse(os.path.exists(os.path.join(world.home, INSTANCES, BOX)))
            for event in ("delete", "stop", "force_stop"):
                self.assertNotIn(event, world.events)
            self.assertTrue(world.state["remote"]["reachable"])


class DarwinRemote(RemoteContract, unittest.TestCase):
    platform = "darwin"


class LinuxRemote(RemoteContract, unittest.TestCase):
    platform = "linux"


if __name__ == "__main__":
    unittest.main()
