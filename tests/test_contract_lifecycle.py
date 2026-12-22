"""What yo does to a box's life: create and resize it, unlock it at boot, refuse
what would harm it, stop it, bootstrap it, grow its disk and destroy it.

Each test enters yo through World.run and reads what the box did: its exit
code, its state and its events. Nothing here knows how yo is built.
"""

import os
import re
import unittest
from unittest import mock

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
import world as world_module
from world import FACTS, World, passphrase_for_disk

STOP_ERROR = "may be encrypting"
GIB = 1 << 30
BOOTSTRAP = ("bootstrap", "--version", "v1.2.3")
NOT_B64 = "ssh-ed25519 AAAAB\n"  # ssh's blob check accepts it, base64 does not


def stopped_box(world, encrypted, **fields):
    """A bootstrapped box that is off, as yo leaves one: its facts are set directly,
    so no test pays for a yo run to make it. Creating a box is tested by the create
    tests, which run yo."""
    world.box(exists=True, bootstrapped=True, encrypted=encrypted, **fields)


def stopped_encrypted_box(world, **fields):
    stopped_box(world, encrypted=True, **fields)


def initrd_box(world, ask_pending=True, **fields):
    stopped_encrypted_box(
        world, power="running", stage="initrd", ask_pending=ask_pending, **fields
    )


def running_box(world, **fields):
    stopped_encrypted_box(world, power="running", stage="stage2", **fields)


def what_happened(world, result):
    """The failure message: yo's result, and the raw calls for a reader to look at."""
    return "%r\nargv:\n%s" % (result, world.argv_log())


def events_named(world, name):
    return [entry for entry in world.event_log() if entry["event"] == name]


def disk_gib(state):
    return state["disk"] // GIB


def sizes(state):
    """The box's memory and disk in GiB, and its CPU count."""
    return (state["memory"] // GIB, state["cpus"], disk_gib(state))


def power_and_stage(world):
    state = world.state
    return (state["power"], state["stage"])


def facts_of(state):
    """The box's facts that a repeated sequence must end with, as the clean run did."""
    keys = "exists power stage memory cpus disk encrypted bootstrapped built booted"
    keys += " disk_key_digest ssh_port volumes domain"
    return {key: state.get(key) for key in keys.split()}


def pinned(world):
    path = os.path.join(world.instance_dir(), "known_hosts")
    if not os.path.exists(path):
        return ""
    with open(path) as handle:
        return handle.read()


class YoCase(unittest.TestCase):
    def ok(self, world, *argv):
        result = world.run(*argv)
        self.assertEqual(result.code, 0, what_happened(world, result))
        return result

    def fails(self, world, argv, *words):
        """yo's result for a command that must fail and say each of the words."""
        result = world.run(*argv)
        self.assertNotEqual(result.code, 0, what_happened(world, result))
        self.says(world, result, *words)
        return result

    def says(self, world, result, *words):
        for word in words:
            self.assertIn(word, result.out + result.err, what_happened(world, result))

    def nothing_happened(self, world, *names):
        for name in names:
            self.assertEqual(events_named(world, name), [], world.argv_log())


class LifecycleContract:
    """The contract, run on one host. A subclass sets the attributes below."""

    platform = None
    # The tool and words of a start and a stop on this host: a fault for the other
    # host's tool would never fire, and the test would check nothing.
    start_tool = None
    stop_tool = None
    stop_word = None
    # A new box's memory and disk in GiB, before any flag.
    defaults = None
    # What a refused operator login, and a refused root login, say on this host.
    login_words = root_key_fix = None
    # What tells the operator why a box went off, while it started and right after.
    went_off = None

    def test_up_unlocks_a_stopped_box_through_its_initrd_and_leaks_no_passphrase(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            result = self.ok(world, "up")
            self.assertEqual(power_and_stage(world), ("running", "stage2"))
            self.assertEqual(
                [
                    (e["stage"], e["listener"])
                    for e in events_named(world, "passphrase")
                ],
                [("initrd", "vm")],
            )
            roots = {e["stage"] for e in events_named(world, "root_login")}
            self.assertTrue(roots <= {"initrd"}, roots)
            seen = result.out + result.err + world.argv_log()
            self.assertNotIn(passphrase_for_disk().decode(), seen)

    def test_only_a_proved_initrd_gets_the_passphrase_or_root(self):
        def leaves_after_the_look(world):
            world.after("ssh", "ask-password", stage="stage2", port_banner="")

        def stranger_while_the_prompt_is_open(world):
            world.on_sign.append(lambda: world.box(listener="foreign"))

        running = dict(power="running", ask_pending=True)
        # Each row: the box, what changes under yo, whether the honest initrd may
        # see root first, and the words a refusal must say (None: any outcome).
        cases = (
            (
                "a stranger holds the port",
                dict(running, stage="stage2", listener="foreign"),
                None,
                False,
                ("so yo does not connect",),
            ),
            (
                "the port answers no ssh",
                dict(running, stage="initrd", port_banner="text"),
                None,
                False,
                ("something else holds it",),
            ),
            ("a stage-2 banner", dict(running, stage="stage2"), None, False, None),
            ("an unmarked banner", dict(running, stage="seed"), None, False, None),
            ("left after the look", {}, leaves_after_the_look, True, None),
            ("turns foreign", {}, stranger_while_the_prompt_is_open, True, ()),
        )
        for name, fields, change, root_allowed, words in cases:
            with self.subTest(name), World(self.platform) as world:
                stopped_encrypted_box(world, **fields)
                if change:
                    change(world)
                result = world.run("up")
                self.nothing_happened(world, "passphrase")
                roots = {
                    (e["stage"], e["listener"])
                    for e in events_named(world, "root_login")
                }
                self.assertTrue(
                    roots <= ({("initrd", "vm")} if root_allowed else set()), roots
                )
                if words is not None:
                    self.assertNotEqual(result.code, 0, what_happened(world, result))
                    self.says(world, result, *words)
                    self.assertNotIn("which yo cannot drive", result.err)

    def test_a_plain_box_gets_no_passphrase_no_root_and_one_bootstrap_hint(self):
        with World(self.platform) as world:
            world.box(exists=True)
            result = self.ok(world, "up")
            self.nothing_happened(world, "passphrase", "root_login", "forward")
            named = [line for line in result.err.splitlines() if "yo bootstrap" in line]
            self.assertEqual(len(named), 1, result.err)

    def test_the_encryption_record_waits_for_lsblk_to_name_the_root(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            record = os.path.join(world.instance_dir(), "encrypted")
            os.remove(record)
            world.fail("ssh", "lsblk", 1, "lsblk: unavailable\n")
            self.fails(world, ("up",))
            self.assertFalse(os.path.exists(record))

    def test_a_stranger_that_takes_the_port_midway_gets_no_host_key_pin(self):
        cases = (
            ("after the box answers", False, "true"),
            ("after the unlock", True, "yolobox-unlock"),
        )
        for name, encrypted, call in cases:
            with self.subTest(name), World(self.platform) as world:
                # No login has pinned yet, so the stranger's key would be the first.
                stopped_box(world, encrypted)
                world.after("ssh", call, listener="foreign")
                self.fails(world, ("up",))
                self.assertNotIn(world.state["foreign_host_key"], pinned(world))

    def test_a_host_key_that_is_no_base64_is_never_pinned(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world, host_key_lines=NOT_B64)
            self.fails(world, ("up",), "not valid base64")
            self.assertEqual(pinned(world), "")

    # -- unlock -----------------------------------------------------------

    def test_a_wrong_passphrase_then_the_right_one_on_the_next_up_unlocks_the_box(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            right = world.state["disk_key_digest"]
            world.box(disk_key_digest="0" * 64)
            disk = disk_gib(world.state)
            self.fails(world, ("up",), "not open")
            self.nothing_happened(world, "encrypt")
            self.assertTrue(world.state["encrypted"])
            self.assertEqual(disk_gib(world.state), disk)
            world.box(disk_key_digest=right)
            self.ok(world, "up")
            self.assertEqual(power_and_stage(world), ("running", "stage2"))
            digests = [e["digest"] for e in events_named(world, "passphrase")]
            self.assertEqual(digests, [right, right])

    def test_a_declined_1password_prompt_fails_up_and_the_next_up_asks_again(self):
        with World(self.platform) as world:
            initrd_box(world)
            world.agent_refuses_sign = True
            self.fails(world, ("up",), "declined to sign")
            self.assertEqual(world.state["power"], "running")
            self.assertEqual(world.sign_requests, 1)
            world.agent_refuses_sign = False
            self.ok(world, "up")
            self.assertEqual(world.sign_requests, 2)

    def test_an_agent_that_signs_the_same_data_differently_gets_no_encryption(self):
        with World(self.platform) as world:
            # A plain root waiting in the initrd: its first boot encrypts it.
            stopped_box(world, False, power="running", stage="initrd", ask_pending=True)
            world.agent_signs_differently = True
            self.fails(world, ("up",))
            self.nothing_happened(world, "encrypt", "start", "stop")
            self.assertFalse(world.state["encrypted"])

    def test_the_agent_signs_twice_before_the_first_encryption_and_once_after(self):
        with World(self.platform) as world:
            stopped_box(world, False, power="running", stage="initrd", ask_pending=True)
            self.ok(world, "up")
            self.assertTrue(world.state["encrypted"])
            self.assertEqual(world.sign_requests, 2)
            self.ok(world, "down")
            self.ok(world, "up")
            self.assertEqual(world.sign_requests, 3)

    def test_each_unlock_helper_failure_fails_up_and_names_the_way_out(self):
        # Exit 1 is the wrong key, which yo explains itself. Every other code shows
        # the helper's stderr; 2 is a failed encryption and 6 an unexpected failure.
        cases = (
            (1, "wrong passphrase", ("not open",)),
            (2, "cryptsetup failed", ("cryptsetup failed", "destroy --yes && ")),
            (3, "watch lost", ("watch lost",)),
            (4, "no passphrase", ("no passphrase",)),
            (5, "mount failed", ("mount failed",)),
            (6, "sysroot failed", ("sysroot failed", "journalctl -b")),
            (7, "open failed", ("open failed",)),
        )
        for code, said, words in cases:
            with self.subTest(code=code), World(self.platform) as world:
                stopped_encrypted_box(world)
                world.fail("ssh", "yolobox-unlock", code, said + "\n")
                result = self.fails(world, ("up",), *words)
                self.assertEqual(result.code, 1)
                self.assertNotEqual(world.state["stage"], "stage2")
                self.assertEqual(len(events_named(world, "start")), 1)

    def test_an_unclear_helper_answer_succeeds_only_if_stage2_came_up(self):
        unlocked = FACTS["unlock_unlocked_line"] + "\n"

        def answers(code, err, out=""):
            return lambda w: w.fail("ssh", "yolobox-unlock", code, err, out=out)

        def lost(w):
            w.drop_answer("ssh", "yolobox-unlock")

        def cut_before_sshd(w):
            lost(w)
            w.after("ssh", "yolobox-unlock", stage="none")

        # Each row: the helper's answer, whether up succeeds, what it shows, hides.
        cases = (
            ("exit 0, no last line", answers(0, "noise\n"), False, "noise", None),
            ("session lost", lost, True, None, None),
            ("cut before sshd", cut_before_sshd, False, "did not come up within", None),
            ("cut after it talked", answers(255, "cut\n", "x\n"), True, "cut", None),
            (
                "unlocked with a note",
                answers(0, "a note\n", unlocked),
                None,
                "a note",
                None,
            ),
            (
                "login only refused",
                answers(255, "Connection refused\n"),
                True,
                None,
                "Connection refused",
            ),
        )
        for name, arrange, succeeds, shown, hidden in cases:
            with self.subTest(name), World(self.platform) as world:
                initrd_box(world)
                arrange(world)
                result = world.run("up")
                context = what_happened(world, result)
                if succeeds is not None:
                    self.assertEqual(result.code == 0, succeeds, context)
                if shown:
                    self.assertIn(shown, result.err, context)
                if hidden:
                    self.assertNotIn(hidden, result.err, context)

    # -- down and the states yo will not act on ----------------------------

    def test_down_stops_only_a_box_that_cannot_be_encrypting(self):
        asks = lambda w: initrd_box(w)  # noqa: E731
        silent = lambda w: initrd_box(w, ask_pending=False)  # noqa: E731
        encrypting = lambda w: initrd_box(w, ask_pending=False, encrypting=True)  # noqa: E731

        def probe_fails(w):
            initrd_box(w)
            w.fail("ssh", "ask-password", 255, "Connection reset\n")

        cases = (
            ("past its initrd", running_box, "off", None),
            ("the initrd asks", asks, "off", None),
            ("nothing waits", silent, "running", STOP_ERROR),
            ("encrypting", encrypting, "running", STOP_ERROR),
            ("the probe fails", probe_fails, "running", ""),
        )
        for name, arrange, power, words in cases:
            with self.subTest(name), World(self.platform) as world:
                arrange(world)
                if words is None:
                    self.ok(world, "down")
                else:
                    self.fails(world, ("down",), words)
                self.assertEqual(world.state["power"], power)

    def test_an_initrd_that_refuses_root_is_said_and_left_running(self):
        with World(self.platform) as world:
            initrd_box(world, ask_pending=False)
            for command in ("up", "down", "status"):
                with self.subTest(command):
                    world.fail("ssh", "ask=", 255, "Permission denied (publickey).\n")
                    self.fails(
                        world,
                        (command,),
                        "does not let yo look inside (the probe exited 255",
                        "Permission denied",
                        self.root_key_fix,
                    )
                    self.assertEqual(world.state["power"], "running")
                    self.nothing_happened(world, "stop", "force_stop")

    def test_a_refused_operator_login_names_the_way_out_and_starts_nothing(self):
        cases = (
            ("the stage-2 sshd", "stage2", self.login_words),
            (
                "the seed image's sshd",
                "seed",
                ("key never landed", "destroy --yes && "),
            ),
        )
        for name, stage, words in cases:
            with self.subTest(name), World(self.platform) as world:
                stopped_encrypted_box(
                    world, power="running", stage=stage, operator_refused=True
                )
                self.fails(world, ("up",), *words)
                self.assertEqual(world.event_log(), [])

    def test_words_a_guest_sends_about_a_refused_login_are_shown_escaped(self):
        with World(self.platform) as world:
            running_box(world)
            # A bidi override is no control byte, so only yo keeps it from the terminal.
            world.fail("ssh", "true", 255, "rogue \u202e text\n")
            result = self.fails(world, ("up",), "\\u202e")
            self.assertNotIn("\u202e", result.out + result.err)

    def test_a_box_that_goes_off_while_yo_waits_fails_and_is_not_unlocked(self):
        cases = (
            ("before its initrd", True, self.went_off[0]),
            ("a seed image, which has nothing to unlock", False, self.went_off[1]),
        )
        for name, encrypted, words in cases:
            with self.subTest(name), World(self.platform) as world:
                world.box(exists=True, bootstrapped=encrypted, encrypted=encrypted)
                world.after(self.start_tool, "start", power="off", stage="none")
                result = self.fails(world, ("up",), words)
                self.assertNotIn("did not come up", result.err)
                self.assertNotIn("start it with", result.err)
                self.assertEqual(world.state["power"], "off")
                self.nothing_happened(world, "passphrase")

    # -- create and resize -------------------------------------------------

    def test_create_takes_the_asked_sizes_else_min_four_host_cpus_minus_one(self):
        with World(self.platform) as world:
            self.ok(world, "up", "--memory", "8", "--disk", "50", "--cpus", "2")
            self.assertEqual(sizes(world.state), (8, 2, 50))
        memory, disk = self.defaults
        # A new box asks 1Password for nothing; None: the host cannot hold a box.
        for host_cpus, cpus in ((16, 4), (2, 1), (1, None), (None, None)):
            with (
                self.subTest(host_cpus=host_cpus),
                mock.patch.object(world_module, "HOST_CPUS", host_cpus),
                World(self.platform) as world,
            ):
                if cpus is None:
                    self.fails(world, ("up",), "CPU")
                    self.assertFalse(world.state["exists"])
                    self.assertEqual(world.event_log(), [])
                    continue
                self.ok(world, "up")
                self.assertEqual(sizes(world.state), (memory, cpus, disk))
                self.assertEqual(world.sign_requests, 0)

    def test_a_stopped_box_is_resized_once_and_keeps_its_identity(self):
        def identity(state):
            found = re.search(r"<uuid>([^<]+)</uuid>", state["xml"])
            return (state["ssh_port"], found.group(1) if found else None)

        with World(self.platform) as world:
            stopped_encrypted_box(world)
            before = identity(world.state)
            self.ok(world, "up", "--memory", "8", "--cpus", "2")
            self.assertEqual(sizes(world.state)[:2], (8, 2))
            self.assertEqual(len(events_named(world, "resize")), 1)
            self.assertEqual(identity(world.state), before)

    def test_size_flags_on_a_box_that_is_not_off_are_refused_and_change_nothing(self):
        cases = [
            (("up", "--memory", "8", "--disk", "40"), "running", "yo down"),
            (BOOTSTRAP + ("--memory", "8"), "running", "--memory 8"),
        ]
        if self.platform == "linux":
            cases.append((("up", "--memory", "8"), "paused", ""))
        for argv, power, words in cases:
            with self.subTest(argv=argv, power=power), World(self.platform) as world:
                running_box(world)
                world.box(power=power)
                before = sizes(world.state)
                self.fails(world, argv, words)
                self.assertEqual(sizes(world.state), before)
                self.assertEqual(world.sign_requests, 0)
                self.assertEqual(world.event_log(), [])

    # -- disk-grow and bootstrap -------------------------------------------

    def test_disk_grow_never_shrinks_a_disk(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            grown = disk_gib(world.state) + 20
            self.ok(world, "disk-grow", str(grown))
            self.ok(world, "down")
            events = world.event_log()
            self.fails(world, ("disk-grow", str(grown - 15)))
            self.assertEqual(disk_gib(world.state), grown)
            self.assertEqual(world.state["power"], "off")
            self.assertEqual(world.event_log(), events)

    def test_disk_grow_never_grows_a_running_disk(self):
        with World(self.platform) as world:
            running_box(world)
            self.ok(world, "disk-grow", "120")
            grows = events_named(world, "disk_grow")
            self.assertNotIn("running", [e["power"] for e in grows])
            self.assertEqual(grows[-1]["gib"], 120)
            self.assertEqual(world.state["power"], "running")

    def test_disk_grow_to_the_current_size_only_reruns_the_root_growth(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            current = disk_gib(world.state)
            self.ok(world, "disk-grow", str(current))
            self.assertEqual(disk_gib(world.state), current)
            self.nothing_happened(world, "disk_grow")
            self.assertTrue(events_named(world, "root_grow"))

    def test_a_missing_disk_key_or_plain_root_is_refused_before_any_stop(self):
        def no_disk_key(world):
            running_box(world, built="yolobox", booted="seed")
            world.agent_keys = world.agent_keys[1:]

        def no_keys(world):
            stopped_encrypted_box(world, op_keys=False)

        def plain_box(world):
            world.box(exists=True)

        def unreadable_root(world):
            running_box(world)
            world.fail("ssh", "df -kP", 0, "", out="Filesystem\n")

        cases = (
            (("up",), no_keys, "yolobox-disk"),
            (BOOTSTRAP, no_disk_key, "yolobox-disk"),
            (("disk-grow", "45"), no_disk_key, "yolobox-disk"),
            (("disk-grow", "45"), plain_box, "yo bootstrap"),
            (("disk-grow", "45"), unreadable_root, "cannot read the VM's root usage"),
        )
        for argv, arrange, words in cases:
            with self.subTest(argv=argv, words=words), World(self.platform) as world:
                arrange(world)
                power = world.state["power"]
                self.fails(world, argv, words)
                self.assertEqual(world.state["power"], power)
                self.assertEqual(disk_gib(world.state), 40)
                self.nothing_happened(
                    world, "start", "stop", "force_stop", "disk_grow", "passphrase"
                )

    def test_bootstrap_takes_a_seed_box_to_a_grown_running_encrypted_box(self):
        with World(self.platform) as world:
            world.box(exists=True)
            result = self.ok(world, *BOOTSTRAP, "--disk", "50")
            self.says(world, result, "encrypts", "do not stop the VM")
            self.assertEqual(power_and_stage(world), ("running", "stage2"))
            self.assertEqual(world.state["disk"], 50 * GIB)
            self.assertTrue(world.state["encrypted"])
            digests = [e["digest"] for e in events_named(world, "encrypt")]
            self.assertEqual(digests, [world.state["disk_key_digest"]])
            self.nothing_happened(world, "power_cut_while_encrypting")

    def test_bootstrap_at_the_built_generation_keeps_it_running(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            self.ok(world, *BOOTSTRAP)
            self.assertEqual(power_and_stage(world), ("running", "stage2"))
            self.assertEqual(world.state["booted"], "yolobox")
            self.nothing_happened(world, "stop")

    def test_up_interrupted_at_the_start_runs_again_to_a_running_box(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            world.interrupt(self.start_tool, "start")
            self.assertEqual(world.run("up").code, 130)
            self.ok(world, "up")
            self.assertEqual(power_and_stage(world), ("running", "stage2"))

    def test_bootstrap_refuses_what_it_cannot_finish_safely(self):
        def box(**fields):
            return lambda w: w.box(exists=True, **fields)

        def fault(tool, match, code, err="", out=""):
            def arrange(w):
                w.box(exists=True)
                w.fail(tool, match, code, err, out=out)

            return arrange

        def old_generation(w):
            w.box(exists=True)
            w.after("ssh", "flock", built="seed")

        # Each row: the host, the words, and whether the box was rebuilt by then.
        cases = (
            (box(root_used=38 * GIB), ("90%",), False),
            (box(rebuild_busy=True), ("another nixos-rebuild",), False),
            (fault("ssh", "df -kP", 0, out="Filesystem\n"), ("VM's root",), False),
            (fault("ssh", "df -kP", 255, "ssh: df failed\n"), ("df failed",), False),
            (fault("ssh", "lsblk", 0, out="btrfs\n"), ("btrfs", "yo status"), False),
            (
                fault("ssh", "readlink", 0),
                ("cannot read the VM's generations", "yo status"),
                True,
            ),
            (fault(self.stop_tool, self.stop_word, 1, "cannot stop\n"), (), True),
            (old_generation, (), True),
        )
        for row, (arrange, words, rebuilt) in enumerate(cases):
            with self.subTest(row=row, words=words), World(self.platform) as world:
                arrange(world)
                self.fails(world, BOOTSTRAP, *words)
                self.assertEqual(bool(events_named(world, "rebuild")), rebuilt)
                self.assertNotEqual(world.state["booted"], "yolobox")
                self.nothing_happened(world, "forward")

    # -- the box lock and destroy ------------------------------------------

    def test_down_and_destroy_refuse_while_another_yo_holds_the_lock(self):
        with World(self.platform) as world:
            running_box(world)
            with world.box_locked():
                self.fails(world, ("down",), "another yo")
                self.assertEqual(world.state["power"], "running")
                self.fails(world, ("destroy", "--yes"))
                self.assertTrue(world.state["exists"])

    def test_up_waits_for_another_yo_that_holds_the_box_lock_then_goes_on(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            with world.box_locked(until="waiting for it"):
                result = self.ok(world, "up")
            self.assertIn("waiting for it", result.err)
            self.assertEqual(power_and_stage(world), ("running", "stage2"))

    def test_destroy_lists_its_pieces_then_removes_them_and_can_run_twice(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world, master=True)
            listed = self.ok(world, "destroy")
            self.says(
                world,
                listed,
                "close the agent's ssh master",
                "close the operator's ssh master",
                "destroy --yes",
            )
            self.assertEqual(world.steps(), [])
            self.assertTrue(world.state["exists"])
            for _ in range(2):
                self.ok(world, "destroy", "--yes")
                self.assertFalse(world.state["exists"])

    def test_destroy_deletes_nothing_when_it_cannot_close_what_it_opened(self):
        cases = (
            (dict(master=True, master_stuck=True), "still running"),
            (dict(herdr_machines=[{"target": "yolobox"}]), "herdr machine remove"),
        )
        for fields, words in cases:
            with self.subTest(words), World(self.platform) as world:
                stopped_encrypted_box(world, **fields)
                self.fails(world, ("destroy", "--yes"), words)
                self.assertTrue(world.state["exists"])
                self.nothing_happened(world, "delete")

    def test_a_failed_herdr_machine_removal_is_an_error(self):
        with World(self.platform) as world:
            machine = {"id": "m7", "target": "yolobox"}
            stopped_encrypted_box(world, herdr_machines=[machine])
            world.fail("herdr", "machine remove", 1, "no such machine\n")
            self.fails(world, ("destroy", "--yes"), "no such machine")


class DarwinLifecycle(LifecycleContract, YoCase):
    platform = "darwin"
    start_tool = "limactl"
    stop_tool, stop_word = "limactl", "stop"
    defaults = (4, 40)
    root_key_fix = "lima's key"
    went_off = ("start exited 1", "ha.stderr.log")
    login_words = (
        "did not let the operator in",
        "~/.lima/_config/user",
        "then run yo up",
        "limactl list",
        "ha.stderr.log",
        "serialv.log",
    )

    def test_bootstrap_and_disk_grow_hold_the_box_lock_through_every_step(self):
        cases = (
            (BOOTSTRAP, False, (("limactl", "stop"), ("ssh", "flock"))),
            (BOOTSTRAP, False, (("limactl", "start"),)),
            (("disk-grow", "45"), True, (("limactl", ""), ("ssh", ""))),
        )
        for argv, bootstrapped, probed in cases:
            with self.subTest(argv=argv, probed=probed), World("darwin") as world:
                world.box(
                    exists=True, bootstrapped=bootstrapped, encrypted=bootstrapped
                )
                for tool, match in probed:
                    world.lock_probe(tool, match)
                self.ok(world, *argv)
                frees = {e["free"] for e in events_named(world, "lock_probe")}
                self.assertEqual(frees, {False})

    def test_destroy_quits_each_ssh_master_before_it_deletes_the_box(self):
        with World("darwin") as world:
            stopped_encrypted_box(world, master=True)
            self.ok(world, "destroy", "--yes")
            steps = [" ".join(step) for step in world.steps()]
            quits = [i for i, step in enumerate(steps) if "-O exit" in step]
            deletes = [i for i, step in enumerate(steps) if "delete" in step]
            self.assertTrue(quits and deletes, steps)
            self.assertLess(max(quits), min(deletes), steps)

    def test_bootstrap_refuses_a_bad_argument_and_changes_nothing(self):
        versions = (
            ("latest", "there is no latest ref"),
            ("1.7", "a release is X.Y.Z"),
            ("./x", "--version must be"),
            ("github:a", "--version must be"),
            ("git+https://x.test/y", "--version must be"),
            ("a#b", "--version must be"),
            ("\u0661.2.3", "--version must be"),
        )
        with World("darwin") as world:
            for version, words in versions:
                with self.subTest(version):
                    result = self.fails(
                        world, ("bootstrap", "--version", version), words
                    )
                    self.assertEqual(result.code, 2)
                    self.assertEqual(world.argv_log(), "")
        with World("darwin") as world:
            stopped_encrypted_box(world, disk=50 * GIB)
            for argv, words in (
                (("bootstrap",), "pass --version"),
                (BOOTSTRAP + ("--disk", "10"), "must be at least 40 GiB"),
                (BOOTSTRAP + ("--disk", "45"), "at least 50"),
            ):
                with self.subTest(argv=argv):
                    self.fails(world, argv, words)
                    self.assertEqual(world.steps(), [])


class LinuxLifecycle(LifecycleContract, YoCase):
    platform = "linux"
    start_tool = "virsh"
    stop_tool, stop_word = "virsh", "shutdown"
    defaults = (16, 100)
    root_key_fix = "1Password running and unlocked"
    went_off = ("domstate --reason", "domstate --reason")
    login_words = ("did not let the operator in", "1Password running and unlocked")

    def test_destroy_never_touches_a_domain_yo_did_not_define(self):
        with World("linux") as world:
            stopped_encrypted_box(world)
            world.box(xml="<domain><name>yolobox-yolobox</name></domain>")
            self.fails(world, ("destroy", "--yes"), "yolobox:instance")
            self.assertTrue(world.state["exists"])
            self.nothing_happened(world, "delete")

    def test_a_disk_built_again_after_its_volume_was_deleted_gets_no_encrypted_record(
        self,
    ):
        with World("linux") as world:
            stopped_encrypted_box(world)
            # The domain and the volume went with virsh; the instance directory stayed.
            world.box(domain="", volumes={}, power="off")
            world.fail("virsh", "vol-create-as", 1, "boom\n")
            self.fails(world, ("up",))
            record = os.path.join(world.instance_dir(), "encrypted")
            self.assertFalse(os.path.exists(record))

    def test_destroy_refuses_a_symlinked_instance_dir_before_removing_anything(self):
        with World("linux") as world:
            stopped_encrypted_box(world)
            instance = world.instance_dir()
            os.rename(instance, instance + "-moved")
            os.symlink(instance + "-moved", instance)
            shown = os.path.join("~", os.path.relpath(instance, world.home))
            self.fails(world, ("destroy", "--yes"), "symbolic link", shown)
            self.assertTrue(os.path.islink(instance))
            self.assertTrue(world.state["domain"])
            self.assertTrue(world.state["volumes"])

    def test_a_domain_started_after_the_list_is_powered_off_before_undefine(self):
        with World("linux") as world:
            stopped_encrypted_box(world)
            world.after("virsh", "list", power="running")
            self.ok(world, "destroy", "--yes")
            kinds = world.events
            self.assertLess(kinds.index("force_stop"), kinds.index("delete"), kinds)
            self.assertFalse(world.state["exists"])

    def test_a_refused_undefine_keeps_the_domain_disks_and_directory(self):
        with World("linux") as world:
            stopped_encrypted_box(world)
            volumes = world.state["volumes"]
            world.fail("virsh", "undefine", 1, "error: domain is busy\n")
            self.fails(world, ("destroy", "--yes"), "domain is busy")
            self.assertTrue(world.state["exists"])
            self.assertEqual(world.state["volumes"], volumes)
            self.assertTrue(os.path.isdir(world.instance_dir()))

    def test_destroy_removes_the_box_when_the_agent_is_dead(self):
        with World("linux") as world:
            running_box(world)
            world.agent.stop()
            self.ok(world, "destroy", "--yes")
            self.assertFalse(world.state["exists"])
            self.assertFalse(os.path.exists(world.instance_dir()))


if __name__ == "__main__":
    unittest.main()
