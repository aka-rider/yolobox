"""What yo does with a box's libvirt domain, volumes, cidata and seed image on linux,
and the remedies it prints when the domain is not the one yo expects. Each case
enters yo through World.run and reads what it printed, changed and left behind.
"""

import contextlib
import os
import unittest
import urllib.error
import xml.etree.ElementTree as ET

import shell_harness  # noqa: F401 loads the home guard before any test runs
import world as world_module
from test_contract_lifecycle import (
    BOOTSTRAP,
    YoCase,
    events_named,
    stopped_encrypted_box,
)
from world import BOX, DISK_SEED, OPERATOR_SEED, VM_UID, OnePassword, World

GIB = 1 << 30
DISK = "yolobox-%s.qcow2" % BOX
CIDATA = "yolobox-%s-cidata.iso" % BOX


@contextlib.contextmanager
def stopped_world():
    with World("linux") as world:
        stopped_encrypted_box(world)
        yield world


def steps_naming(world, *words):
    return [s for s in world.steps() if all(w in " ".join(s) for w in words)]


class Domain(YoCase):
    def test_the_domain_has_no_device_but_its_disks_and_one_user_nic(self):
        with World("linux") as world:
            self.assertEqual(world.run("up").code, 0)
            root = ET.fromstring(world.state["xml"])
            for tag in ("graphics", "channel", "vsock", "hostdev", "tpm"):
                self.assertIsNone(root.find(".//" + tag), tag)
            nics = root.findall("devices/interface")
            self.assertEqual([nic.get("type") for nic in nics], ["user"])
            labels = {
                label.get("type"): (label.get("model"), label.findtext("label"))
                for label in root.findall("seclabel")
            }
            self.assertEqual(labels["dynamic"], ("selinux", None))
            self.assertEqual(labels["static"], ("dac", "+%d:+%d" % (VM_UID, VM_UID)))

    def test_a_domain_yo_cannot_read_is_an_error_not_an_absent_box(self):
        with stopped_world() as world:
            world.box(xml="<domain><name>")
            result = self.fails(world, ("down",), "unparseable")
            self.assertNotIn("create it with", result.err)
            world.box(xml="<domain/>")
            world.fail("virsh", "dumpxml", 7, "error: internal\n")
            result = self.fails(world, ("down",), "failed (exit 7)")
            self.assertEqual(result.code, 1)
            self.assertEqual(world.events, [])

    def test_no_domain_refuses_naming_the_create_command_and_ssh_still_runs(self):
        with World("linux") as world:
            for command in ("down", "status"):
                with self.subTest(command):
                    self.fails(
                        world, (command,), "does not exist", "create it with yo up"
                    )
            self.assertEqual(world.events, [])
            result = world.run("ssh", "true")
            self.assertIsNotNone(result.execed)
            self.assertIn("create it with yo up", result.err)

    def test_a_guest_port_outside_one_to_65535_is_refused_before_anything_runs(self):
        with World("linux") as world:
            for value in ("0", "65536", "-1", "word", "\uff11\uff12"):
                with self.subTest(value=value):
                    self.assertEqual(world.run("port", value).code, 2)
            self.assertEqual(world.event_log(), [])

    def test_a_domain_in_a_state_yo_cannot_leave_is_never_destroyed(self):
        cases = (
            ("paused", "resume", "full"),
            ("pmsuspended", "dompmwakeup", ""),
            ("crashed", "domstate --reason", ""),
            ("nostate", "domstate --reason", ""),
        )
        for state, remedy, cause in cases:
            with self.subTest(state), stopped_world() as world:
                world.box(power=state, stage="none")
                for argv in (("down",), ("up",), ("status",), BOOTSTRAP):
                    result = self.fails(world, argv)
                    self.assertNotIn("destroy", result.out + result.err)
                    self.assertEqual(world.state["power"], state)
                    if argv == ("down",):
                        self.says(world, result, remedy)
                        if state in ("crashed", "nostate"):
                            self.assertNotIn("yo down", result.out + result.err)
                    elif argv != ("status",):
                        self.says(world, result, cause)

    def test_a_domain_that_never_turns_off_fails_down_at_its_limit_and_is_kept(self):
        with stopped_world() as world:
            world.box(power="running", stage="stage2")
            world.fail("virsh", "shutdown", 0, "")
            self.fails(
                world, ("down",), "did not shut down within 300 s", "run yo down again"
            )
            self.assertGreaterEqual(world.clock.offset, 300)
            self.assertEqual(world.state["power"], "running")
            self.assertEqual(events_named(world, "force_stop"), [])

    def test_a_domain_that_pauses_while_it_shuts_down_fails_at_once(self):
        with stopped_world() as world:
            world.box(power="running", stage="stage2")
            world.after("virsh", "shutdown", power="paused")
            self.fails(world, ("down",), "is paused", "free space on the host")
            self.assertLess(world.clock.offset, 60)
            self.assertEqual(world.state["power"], "paused")

    def test_a_refused_power_off_or_shutdown_is_raised_with_the_hosts_message(self):
        cases = (
            ("destroy", dict(power="running", stage="initrd", ask_pending=True)),
            ("shutdown", dict(power="running", stage="stage2")),
        )
        for tool, fields in cases:
            with self.subTest(tool=tool), stopped_world() as world:
                world.box(**fields)
                world.fail("virsh", tool, 1, "error: host refused %s\n" % tool)
                self.fails(world, ("down",), "host refused %s" % tool)
                self.assertEqual(world.state["power"], "running")

    def test_an_sshd_that_is_no_ssh_names_no_force_and_stops_nothing(self):
        with stopped_world() as world:
            world.box(power="running", stage="stage2", port_banner="text")
            result = self.fails(world, ("down",))
            self.assertNotIn("destroy", result.out + result.err)
            self.assertNotIn("force", result.out + result.err)
            self.assertEqual(world.state["power"], "running")
            self.assertEqual(steps_naming(world, "shutdown"), [])

    def test_an_initrd_that_never_answers_points_at_domstate_and_the_cidata_iso(self):
        with stopped_world() as world:
            world.box(power="running", stage="none")
            self.fails(world, ("up",), "domstate --reason", CIDATA)

    def test_a_box_paused_undefined_or_in_an_unknown_state_while_yo_waits_fails(self):
        cases = (
            (dict(power="paused"), "domstate"),
            (dict(power="nostate"), "domstate --reason"),
            (dict(exists=False, domain=""), "up"),
        )
        for fields, words in cases:
            with self.subTest(fields=fields), stopped_world() as world:
                world.after("virsh", "start", **fields)
                self.fails(world, ("up",), words)
                self.assertEqual(events_named(world, "passphrase"), [])


class Volumes(YoCase):
    def test_a_disk_volume_yo_cannot_reuse_is_refused_and_kept(self):
        # Kept 40 GiB and asked 60: disk-grow is the way. Kept 60 and asked 40, the
        # least --disk yo takes: deleting the volume is the only way named.
        cases = (
            (40 * GIB, False, "60", "disk-grow"),
            (60 * GIB, False, "40", "vol-delete"),
            (40 * GIB + 1, True, "41", "not a whole number of GiB"),
        )
        for capacity, defined, asked, words in cases:
            with self.subTest(capacity=capacity), World("linux") as world:
                world.box(
                    exists=True,
                    volumes={DISK: {"capacity": capacity, "allocation": 0}},
                )
                if not defined:
                    world.box(exists=False, domain="")
                self.fails(world, ("up", "--disk", asked), words)
                self.assertEqual(world.state["volumes"][DISK]["capacity"], capacity)
                self.assertEqual(world.events, [])

    def test_an_upload_that_fails_or_is_interrupted_leaves_no_volume(self):
        with World("linux") as world:
            world.fail("virsh", "vol-upload", 1, "error: upload refused\n")
            self.fails(world, ("up",), "upload refused")
            self.assertNotIn(DISK, world.state["volumes"])
            self.assertEqual(world.events, [])
            world.fail("virsh", "vol-upload", 1, "error: upload refused\n")
            world.fail("virsh", "vol-delete", 1, "error: volume busy\n")
            self.fails(
                world, ("up",), "upload refused", "removing the partial volume failed"
            )

    def test_a_failed_resize_or_an_interrupted_upload_is_rebuilt_by_the_next_run(self):
        up = ("up", "--disk", "50")
        with World("linux") as world:
            world.fail("virsh", "vol-resize", 1, "error: resize failed\n")
            self.fails(world, up)
            self.ok(world, *up)
            self.assertEqual(world.state["volumes"][DISK]["capacity"], 50 * GIB)
        with World("linux") as world:
            world.interrupt("virsh", "vol-upload")
            self.assertEqual(world.run(*up).code, 130)
            self.assertNotIn(DISK, world.state["volumes"])
            self.ok(world, *up)
            self.assertEqual(world.state["volumes"][DISK]["capacity"], 50 * GIB)

    def test_a_built_disk_is_adopted_and_one_with_no_record_is_never_deleted(self):
        with self.subTest("built"), World("linux") as world:
            world.box(exists=True)
            self.assertEqual(world.run("up").code, 0)
            self.assertEqual(steps_naming(world, DISK, "vol-delete"), [])
            self.assertEqual(steps_naming(world, DISK, "vol-upload"), [])
        with self.subTest("no record"), World("linux") as world:
            world.box(exists=True)
            os.remove(os.path.join(world.instance_dir(), "disk-volume"))
            world.box(exists=False, domain="")
            self.fails(world, ("up",), "no record", "destroy", "bootstrap")
            self.assertIn(DISK, world.state["volumes"])
            self.assertEqual(steps_naming(world, DISK, "vol-delete"), [])

    def test_a_start_that_cannot_measure_the_disk_errors_and_does_not_start(self):
        with stopped_world() as world:
            world.fail("virsh", "vol-info", 1, "error: no such volume\n")
            self.fails(world, ("up",))
            self.assertEqual(world.state["power"], "off")
            self.assertEqual(events_named(world, "start"), [])

    def test_a_failed_root_growth_prints_the_command_that_finishes_it(self):
        with stopped_world() as world:
            world.fail("ssh", "resize2fs", 1, "resize2fs: no space\n")
            self.fails(world, ("disk-grow", "60"), "disk-grow 60")
            self.ok(world, "disk-grow", "60")
            self.assertTrue(events_named(world, "root_grow"))

    def test_a_failed_cidata_rebuild_keeps_the_old_key_and_leaves_no_scratch(self):
        with stopped_world() as world:
            self.ok(world, "up")
            self.ok(world, "down")
            staged = os.path.join(world.instance_dir(), "cidata", "user-data")
            with open(staged, "w") as handle:
                handle.write("old key\n")
            world.fail("xorriso", "mkisofs", 1, "xorriso: failed\n")
            self.fails(world, ("up",))
            with open(staged) as handle:
                self.assertEqual(handle.read(), "old key\n")
            scratch = os.path.join(world.instance_dir(), "cidata.new")
            self.assertFalse(os.path.exists(scratch))
            self.ok(world, "up")
            with open(staged) as handle:
                self.assertNotEqual(handle.read(), "old key\n")

    def test_only_the_public_key_is_written_and_no_seed_reaches_the_disk(self):
        with stopped_world() as world:
            self.ok(world, "up")
            pub = os.path.join(world.instance_dir(), "operator.pub")
            with open(pub) as handle:
                self.assertIn("ssh-ed25519", handle.read())
            for directory, _, names in os.walk(world.home):
                for name in names:
                    path = os.path.join(directory, name)
                    if not os.path.isfile(path):
                        continue  # the agent's unix socket
                    with open(path, "rb") as handle:
                        content = handle.read()
                    for seed in (OPERATOR_SEED, DISK_SEED):
                        self.assertNotIn(bytes(seed), content, name)


class Agents(YoCase):
    def test_only_an_ssh_sessions_forwarded_agent_stands_in_for_1password(self):
        # A desktop's own agent holds other keys and is never asked.
        for session in (True, False):
            with (
                self.subTest(ssh_session=session),
                World("linux", forwarded_agent=True) as world,
            ):
                stopped_encrypted_box(world)
                if not session:
                    world.env["SSH_CONNECTION"] = ""
                path = os.path.join(world.home, ".ssh", "agent.sock")
                agent = OnePassword(path, world)
                agent.start()
                self.addCleanup(agent.stop)
                if session:
                    self.ok(world, "up")
                    self.assertGreater(world.sign_requests, 0)
                else:
                    self.fails(world, ("up",), "not running")
                    self.assertEqual(world.sign_requests, 0)

    def test_the_agent_is_chosen_once_though_1password_starts_meanwhile(self):
        with World("linux", forwarded_agent=True) as world:
            stopped_encrypted_box(world)
            agent = OnePassword(os.path.join(world.home, ".ssh", "agent.sock"), world)
            agent.start()
            self.addCleanup(agent.stop)
            sleep = world.clock.sleep

            def and_1password_starts(seconds):
                path = world.agent_socket_path()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
                sleep(seconds)

            world.clock.sleep = and_1password_starts
            result = self.ok(world, "up")
            self.assertTrue(os.path.exists(world.agent_socket_path()))
            self.says(world, result, "this host has no 1Password")


class SeedImage(YoCase):
    """The seed image is downloaded when the cache has no good copy, and a box is made
    only from a whole copy whose digest is the pinned one."""

    URL = (
        "https://github.com/nixos-lima/nixos-lima/releases/download/v0.2.2/"
        + world_module.SEED_IMAGE_NAME
    )

    def test_a_cached_seed_that_fails_its_hash_is_replaced_by_a_verified_download(self):
        with World("linux") as world:
            path = os.path.join(
                world.home, ".cache", "yolobox", world_module.SEED_IMAGE_NAME
            )
            with open(path, "wb") as handle:
                handle.write(b"tampered")
            world.download = world_module.SEED_MARKER
            self.ok(world, "up")
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), world_module.SEED_MARKER)

    def test_a_download_that_fails_or_has_the_wrong_digest_is_never_used_or_kept(self):
        cases = (
            (b"tampered", ("not the pinned",)),
            (urllib.error.URLError("no route to host"), (self.URL, "no route to host")),
        )
        for download, words in cases:
            with self.subTest(words[-1]), World("linux") as world:
                cache = os.path.join(world.home, ".cache", "yolobox")
                os.remove(os.path.join(cache, world_module.SEED_IMAGE_NAME))
                world.download = download
                self.fails(world, ("up",), *words)
                self.assertEqual(os.listdir(cache), [])
                self.assertEqual(world.state["volumes"], {})
                self.assertEqual(world.events, [])


if __name__ == "__main__":
    unittest.main()
