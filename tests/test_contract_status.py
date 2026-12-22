"""`yo status`, one changed fact per row (`!` words must be absent); what a session
or the hook says of an unreachable box; the logins and forwards of a running box.
"""

import errno
import os
import unittest

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
from test_contract_lifecycle import (
    YoCase,
    events_named,
    facts_of,
    initrd_box,
    running_box,
    stopped_encrypted_box,
    what_happened,
)
from world import BOX, FACTS, World

SSO_PROFILE = "[profile dev]\nsso_start_url = https://corp.example.test/start\nregion = us-east-1\n"
INCLUDE_LINE = "Include ~/.local/state/yolobox/instances/*/user.ssh.config ~/.lima/*/user.ssh.config"
REFUSED_AGENT = "yolobox-agent@box.example.test: Permission denied (publickey)."


def set_fact(**fields):
    return lambda world: world.box(**fields)


def ssh_fails(match, code, err="", out=""):
    return lambda world: world.fail("ssh", match, code, err, out=out)


def initrd_is_rekeyed(world):
    world.box(power="running", stage="initrd", ask_pending=True)
    world.rekey()


def initrd_probe_fails(world):
    world.box(power="running", stage="initrd")
    world.fail("ssh", "ask.*", 5, "probe broke\n")


NO_KEY = ssh_fails("ssh-add -l", 1, out="The agent has no identities.\n")
ODD_ANSWER = ssh_fails("ssh-add -l", 9, err="agent said odd\n")
HELPER_FAILS = ssh_fails("yolobox-guest status", 1, out="version=v9\n")
REFUSED_KEY = ssh_fails("yolobox-agent-login", 255, err=REFUSED_AGENT + "\n")
SHELL_FAILS = ssh_fails("yolobox-agent-login", 3, err="rc said no\n")
MOTD = ssh_fails("yolobox-agent-login", 0, out="motd says hi\n")
STAMP_FAILS = ssh_fails(FACTS["version_stamp"], 1, "stamp broke\n")
INITRD_WAITS = set_fact(power="running", stage="initrd", ask_pending=True)


def lost(world):
    world.drop_answer("ssh", "yolobox-guest status")


# The fact, what changes it, the words the report must carry, the exit code.
# fmt: off
STATUS_ROWS = (
    ("no 1Password key in the box", NO_KEY, ("unlock 1Password",), 0),
    ("no 1Password key here", set_fact(op_keys=False), (), 1),
    ("forwards down", set_fact(forwards=[]),
     ("1password", "guest forward is down", "yo up"), 1),
    ("odd 1Password answer", ODD_ANSWER, ("does not know: agent said odd", "yo up"), 1),
    ("1Password socket down", set_fact(op_socket="inactive"),
     ("restore it with: yo up",), 1),
    ("broker socket down", set_fact(broker_socket="inactive"), ("aws-broker",), 1),
    ("DNS dead", set_fact(dns="dead"), ("WARNING",), 1),
    ("internet dead", set_fact(internet="dead"), ("WARNING",), 1),
    ("root nearly full", set_fact(guest_extra="rootfs_full=yes\n"),
     ("nearly full", "yo gc --deep --yes"), 1),
    ("root not encrypted", set_fact(encrypted=False),
     ("NOT encrypted", "yo bootstrap", "!crypto_LUKS"), 1),
    ("forged filesystem", set_fact(guest_extra="fstype=ext4\x1b[2J\n"),
     ("'ext4\\x1b[2J', neither", "!\x1b", "!NOT encrypted"), 1),
    ("forged unit state",
     set_fact(guest_extra="yolobox-aws-broker.socket=fail\x1b[31med\n"),
     ("aws-broker.socket: WARNING 'fail\\x1b[31med'", "!\x1b"), 1),
    ("guest helper fails", HELPER_FAILS,
     ("run yo bootstrap", "| version=v9", "!box built by v9"), 1),
    ("no disk usage", set_fact(guest_extra="rootfs=\n"), ("rootfs not reported",), 1),
    ("no flake ref", set_fact(guest_extra="flake_ref=\n"),
     ("from an unreadable ref", "yo bootstrap"), 1),
    ("guest line, no =", set_fact(guest_extra="no equals\n"), ("!no equals",), 0),
    ("stamp probe fails", STAMP_FAILS, ("stamp broke", "!not bootstrapped"), 1),
    ("no version stamp", set_fact(bootstrapped=False),
     ("not bootstrapped yet", "yo bootstrap"), 1),
    ("agent key", REFUSED_KEY,
     ("sshd refuses", "yo bootstrap", "Permission denied"), 1),
    ("agent shell", SHELL_FAILS, ("exited 3", "rc said no", "yo bootstrap"), 1),
    ("agent prints a word", MOTD, ("exited 0", "motd says hi"), 1),
    ("initrd waits", INITRD_WAITS, ("initrd", "waiting for the passphrase: yo up"), 1),
    ("initrd key is new", initrd_is_rekeyed,
     ("waiting for the passphrase", "!IDENTIFICATION"), 1),
    ("initrd probe fails", initrd_probe_fails, ("probe exited 5", "probe broke"), 1),
    ("connect EMFILE", set_fact(connect_errno=errno.EMFILE),
     ("Too many open", "!vm: unreachable"), 1),
    ("connect EPERM", set_fact(connect_errno=errno.EPERM),
     ("not permitted", "!vm: unreachable"), 1),
    ("guest lost", lost,
     ("cannot reach yolobox as operator", "is it up? yo status"), 1),
)
# fmt: on


class StatusContract:
    """`yo status` on each state of a box, and that it changes nothing."""

    platform = None
    listener_tool = listener_word = None

    def test_status_of_a_healthy_box_exits_zero_and_changes_nothing(self):
        with World(self.platform) as world:
            stopped_encrypted_box(world)
            self.ok(world, "up")
            world.box(box_version="v0.9.0")
            before = facts_of(world.state)
            result = self.ok(world, "status")
            self.says(world, result, "v0.9.0")
            self.assertNotIn("WARNING", result.out)
            self.assertEqual(world.steps(), [])
            self.assertEqual(facts_of(world.state), before)

    def test_status_of_an_absent_box_creates_nothing_not_even_a_directory(self):
        with World(self.platform) as world:
            self.fails(world, ("status",))
            self.assertFalse(world.state["exists"])
            self.assertEqual(world.event_log(), [])
            state_dir = os.path.join(world.home, ".local", "state", "yolobox")
            self.assertFalse(os.path.exists(state_dir))

    def test_status_of_a_box_that_is_off_or_locked_names_the_way_out_once(self):
        cases = (
            ("stopped", stopped_encrypted_box, "yo up"),
            ("locked", initrd_box, "waiting for the passphrase"),
        )
        for name, arrange, words in cases:
            with self.subTest(name), World(self.platform) as world:
                arrange(world)
                result = self.fails(world, ("status",), words)
                self.assertEqual(result.code, 1)
                self.assertEqual((result.out + result.err).count(words), 1)
                self.assertEqual(world.steps(), [])

    def test_a_failing_host_tool_costs_one_warning_and_the_report_goes_on(self):
        for locked in (False, True):
            with self.subTest(locked=locked), World(self.platform) as world:
                running_box(world)
                world.fail(
                    self.listener_tool, self.listener_word, 2, "boom from the probe\n"
                )
                if locked:
                    with world.box_locked():
                        result = world.run("status")
                else:
                    result = world.run("status")
                self.assertEqual(result.code, 1, what_happened(world, result))
                self.says(world, result, "boom from the probe", "aws:")


class DarwinStatus(StatusContract, YoCase):
    platform = "darwin"
    listener_tool, listener_word = "lsof", "-iTCP"


class LinuxStatus(StatusContract, YoCase):
    platform = "linux"
    listener_tool, listener_word = "ss", "sport"


class WorldCase(YoCase):
    """One Mac world per test, with a box that `up` has brought up."""

    def setUp(self):
        self.world = World("darwin").__enter__()
        self.addCleanup(self.world.__exit__, None, None, None)
        stopped_encrypted_box(self.world)
        self.ok(self.world, "up")

    def yo(self, *argv, code, tty=False):
        result = self.world.run(*argv, tty=tty)
        self.assertEqual(result.code, code, what_happened(self.world, result))
        return result


class RunningBoxStatus(WorldCase):
    def test_each_changed_fact_is_named_with_its_remedy_and_exit_code(self):
        self.world.checkpoint()
        for label, change, wants, code in STATUS_ROWS:
            with self.subTest(label):
                self.world.restore()
                change(self.world)
                result = self.yo("status", code=code)
                text = result.out + result.err
                context = what_happened(self.world, result)
                for want in wants:
                    if want.startswith("!"):
                        self.assertNotIn(want[1:], text, context)
                    else:
                        self.assertIn(want, text, context)

    def test_an_unbootstrapped_box_is_one_line_and_runs_no_guest_check(self):
        self.world.box(bootstrapped=False)
        mark = len(self.world.argv_log())
        result = self.yo("status", code=1)
        lines = [x for x in result.out.splitlines() if "bootstrap" in x]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("yolobox-guest", self.world.argv_log()[mark:])


class Logins(YoCase):
    def test_status_logs_in_as_root_to_an_initrd_box_only_while_holding_the_lock(self):
        with World("darwin") as world:
            initrd_box(world)
            self.fails(world, ("status",))
            logins = len(events_named(world, "root_login"))
            self.assertGreater(logins, 0)
            with world.box_locked():
                self.fails(world, ("status",), "another yo is acting")
            self.assertEqual(len(events_named(world, "root_login")), logins)

    def test_a_stage2_refusing_the_operator_is_never_asked_for_root(self):
        with World("darwin") as world:
            running_box(world, op_keys=False)
            self.fails(world, ("status",), "did not let the operator in")
            self.nothing_happened(world, "root_login")

    def test_no_listener_or_a_silent_sshd_fails_at_once_with_no_login_or_helper(self):
        for port_banner, command in (("", "status"), ("silent", "status"), ("", "up")):
            with (
                self.subTest(port_banner=port_banner, command=command),
                World("darwin") as world,
            ):
                stopped_encrypted_box(
                    world, power="running", stage="none", port_banner=port_banner
                )
                self.fails(world, (command,))
                self.assertLess(world.clock.offset, 60)
                self.assertNotIn("User=", world.argv_log())
                self.assertNotIn("yolobox-unlock", world.argv_log())


class UnreachableBox(WorldCase):
    def test_sessions_hook_and_listing_point_at_yo_status_and_forward_nothing(self):
        self.world.box(power="running", stage="none")
        mark = len(self.world.event_log())
        session = self.world.run("ssh")
        self.assertIsNotNone(session.execed, what_happened(self.world, session))
        self.says(
            self.world,
            session,
            "does not take the operator's login",
            "exited 255",
            "is it up? yo status",
            "Connection refused",
        )
        self.assertNotIn("bootstrap", session.out + session.err)
        hook = self.yo("_ensure-forwards", BOX, code=1)
        self.says(self.world, hook, "is it up? yo status")
        listing = self.yo("enter", "proj", code=1, tty=True)
        self.says(self.world, listing, "cannot reach yolobox as agent", "yo status")
        self.assertEqual(
            [e for e in self.world.event_log()[mark:] if e["event"] == "forward"], []
        )


class Forwards(WorldCase):
    def test_without_the_ssh_include_herdr_is_skipped_with_a_note_naming_it(self):
        self.world.box(power="off", herdr_machines=[])
        result = self.yo("bootstrap", "--version", "v1.2.3", code=0)
        self.assertEqual(self.world.state["herdr_machines"], [])
        self.says(self.world, result, INCLUDE_LINE)

    def test_both_forwards_down_are_one_error_naming_each_and_the_restore(self):
        os.makedirs(os.path.join(self.world.home, ".aws"))
        with open(os.path.join(self.world.home, ".aws", "config"), "w") as handle:
            handle.write(SSO_PROFILE)
        self.world.box(forwards=[])
        self.world.fail("ssh", "-O forward", 0, "")
        self.world.fail("ssh", "-O forward", 0, "")
        result = self.world.run("ssh")
        self.assertIsNotNone(result.execed, what_happened(self.world, result))
        self.says(
            self.world,
            result,
            "the 1Password forward is down",
            "the AWS broker forward is down",
            "— restore with: yo up\n",
        )

    def test_a_cancel_yo_cannot_settle_refuses_both_forwards_by_name(self):
        for code, err, why in (
            (0, "odd answer\n", "gave an answer yo cannot read: odd answer"),
            (3, "cancel broke\n", "failed (exit 3): cancel broke"),
        ):
            with self.subTest(code=code):
                for _ in range(2):
                    self.world.fail("ssh", "-O cancel", code, err)
                self.fails(
                    self.world,
                    ("up",),
                    "1Password forward",
                    "AWS broker forward",
                    why,
                )


class HelpHostAndSession(YoCase):
    def test_help_for_code_and_zed_names_the_one_include_line(self):
        with World("darwin") as world:
            for editor in ("code", "zed"):
                self.says(world, self.ok(world, "help", editor), INCLUDE_LINE)

    def test_a_host_account_the_box_cannot_name_is_refused_before_any_tool(self):
        names = ("", "Alice", "a b", "1abc", "-abc", "a;b", "a\nb")
        for platform in ("darwin", "linux"):
            with World(platform) as world:
                for name in names:
                    with self.subTest(platform=platform, name=name):
                        world.host_account = name
                        for command in ("status", "up"):
                            result = self.fails(
                                world, (command,), "cannot name the operator"
                            )
                            self.assertEqual(result.code, 1)
                        self.assertEqual(world.argv_log(), "")

    def test_a_cwd_that_leaves_the_guest_home_or_holds_a_newline_is_refused(self):
        with World("darwin") as world:
            running_box(world)
            self.ok(world, "up")
            home = os.path.realpath(world.home)
            for name in ("proj", "two\nlines"):
                os.makedirs(os.path.join(home, name))
            os.makedirs(os.path.join(world.state["guest_home"], "proj", ".git"))
            self.addCleanup(os.chdir, os.getcwd())
            world.fail("ssh", "landing-dir", 0, "", out="/etc\n")
            os.chdir(os.path.join(home, "proj"))
            result = world.run("enter", tty=True)
            self.assertEqual((result.code, result.out), (1, ""))
            self.says(world, result, "no yo command may leave the guest home")
            os.chdir(os.path.join(home, "two\nlines"))
            mark = len(world.argv_log())
            result = world.run("enter", tty=True)
            self.assertEqual(result.code, 1)
            self.says(world, result, "a guest path with a newline or NUL byte")
            self.assertNotIn("yolobox-guest", world.argv_log()[mark:])
            self.assertNotIn("landing-dir", world.argv_log()[mark:])


if __name__ == "__main__":
    unittest.main()
