"""What yo does to the ssh side of a box: the two ssh config files, the host key
pin, the forwards, the hook that a bare ssh runs, the Include line in the user's
own config, and the herdr machine.

The real ssh reads the config files (`ssh -G -F`), and the fake ssh runs the real
ssh for -G, so what ssh would do is what these tests check. Each test enters yo
through World.run and reads the exit code, the output and the world.
"""

import os
import subprocess
import unittest

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
from world import (
    BOX,
    DISK_SEED,
    FOREIGN_SEED,
    REAL_FALSE,
    REAL_SSH,
    World,
    host_key_b64,
)

INCLUDE_LINE = "Include ~/.local/state/yolobox/instances/*/user.ssh.config ~/.lima/*/user.ssh.config"
SSO_DEV = (
    "[profile dev]\n"
    "sso_start_url = https://corp.example.test/start\n"
    "region = us-east-1\n"
)
BOOTSTRAP = ("bootstrap", "--version", "v1.2.3")


def write_file(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") if isinstance(data, str) else open(path, "wb") as handle:
        handle.write(data)
    return path


def read_text(path):
    with open(path) as handle:
        return handle.read()


def stopped_box(world):
    """A bootstrapped, encrypted box that is off, as `up` leaves a box made by yo."""
    if world.platform == "linux":
        for argv in (("up",), ("down",)):
            result = world.run(*argv)
            assert result.code == 0, result
    world.box(exists=True, bootstrapped=True, encrypted=True)


def up_box(world):
    stopped_box(world)
    result = world.run("up")
    assert result.code == 0, (result, world.argv_log())


def config_path(world, name):
    return os.path.join(world.instance_dir(), name)


def user_ssh_config(world):
    return os.path.join(world.home, ".ssh", "config")


def reach_box(world):
    """The user's ~/.ssh/config includes the box's config, as the operator sets it up:
    herdr machines are saved only when it does."""
    write_file(user_ssh_config(world), INCLUDE_LINE + "\n")


def real_ssh(options, alias):
    """The real ssh's view of `alias` under `options`, with its shell set to false,
    so no Match exec runs anything."""
    return subprocess.run(
        [REAL_SSH, *options, "-G", alias],
        capture_output=True,
        text=True,
        env=dict(os.environ, SHELL=REAL_FALSE),
    )


def effective(options, alias):
    """ssh -G's keywords, first value wins, as ssh keeps them. `options` is a config
    file's path or a list of ssh options."""
    if isinstance(options, str):
        options = ["-F", options]
    run = real_ssh(options, alias)
    assert run.returncode == 0, "ssh -G rejected %s: %s" % (options, run.stderr)
    values = {}
    for line in run.stdout.splitlines():
        key, _, value = line.partition(" ")
        values.setdefault(key, value)
    return values


def effective_of_command(execed):
    """The keywords the real ssh gives the ssh command yo would exec."""
    options, index = [], 1
    while execed[index].startswith("-"):
        width = 2 if execed[index] in ("-F", "-o") else 1
        if width == 2:
            options += execed[index : index + 2]
        index += width
    return effective(options, execed[index])


def events_named(world, name):
    return [e for e in world.event_log() if e["event"] == name]


def forward_names(world, since=0):
    """The host ends of the forwards yo declared since event `since`."""
    return [e["name"] for e in world.event_log()[since:] if e["event"] == "forward"]


def known_hosts(world):
    path = config_path(world, "known_hosts")
    return read_text(path) if os.path.exists(path) else ""


class SshCase(unittest.TestCase):
    def assert_session(self, result):
        self.assertIsNotNone(result.execed, result)

    def assert_refused(self, result, *facts):
        self.assertNotEqual(result.code, 0, result)
        for fact in facts:
            self.assertIn(fact, result.out + result.err, result)


class DarwinSsh(SshCase):
    def test_the_files_yo_writes_are_private_and_pin_the_box_against_the_users_config(
        self,
    ):
        with World("darwin") as world:
            up_box(world)
            shared = config_path(world, "yo.ssh.config")
            own = config_path(world, "user.ssh.config")
            known = config_path(world, "known_hosts")
            for path in (shared, own, known):
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)
            alias = "lima-" + BOX
            self.assertIn(
                "%s ssh-ed25519 %s" % (alias, host_key_b64(DISK_SEED)),
                known_hosts(world).splitlines(),
            )
            hostile = write_file(
                user_ssh_config(world),
                "Include %s\nHost %s\n  ForwardAgent yes\n"
                "Host *\n  NoHostAuthenticationForLocalhost yes\n" % (own, alias),
            )
            for path in (shared, own, hostile):
                values = effective(path, alias)
                self.assertEqual(values["forwardagent"], "no", path)
                self.assertEqual(values["identitiesonly"], "yes", path)
                self.assertEqual(values["hostkeyalias"], alias, path)
                self.assertEqual(values["userknownhostsfile"], known, path)
            # The plain name herdr uses checks the key and never shares a master.
            herdr = effective(hostile, BOX)
            self.assertEqual(herdr["nohostauthenticationforlocalhost"], "no")
            self.assertEqual(herdr["controlmaster"], "auto")
            self.assertEqual(herdr.get("controlpath", "none"), "none")
            # Only the user's file has the hook, and it changes no keyword.
            hooked = real_ssh(["-v", "-F", own], alias)
            plain = real_ssh(["-v", "-F", shared], alias)
            self.assertIn("_ensure-forwards %s" % BOX, hooked.stderr)
            self.assertNotIn("Executing command", plain.stderr)
            self.assertEqual(hooked.stdout, plain.stdout)

    def test_the_include_line_is_written_only_after_a_yes_on_a_terminal(self):
        with World("darwin") as world:
            up_box(world)
            for stdin, tty in (("n\n", True), ("y\n", False)):
                with self.subTest(stdin=stdin, tty=tty):
                    self.assert_refused(world.run("zed", stdin=stdin, tty=tty))
                    self.assertFalse(os.path.exists(user_ssh_config(world)))
            said = world.run("zed", stdin="y\n")
            self.assertIn(INCLUDE_LINE, said.out + said.err)
            self.assert_session(world.run("zed", stdin="y\n", tty=True))
            self.assertEqual(
                read_text(user_ssh_config(world)).splitlines()[0], INCLUDE_LINE
            )

    def test_the_include_line_goes_on_top_once_and_keeps_the_rest_the_mode_and_a_link(
        self,
    ):
        rest = "Host other\n  HostName other.example.test\n"
        with World("darwin") as world:
            up_box(world)
            target = write_file(os.path.join(world.home, "dotfiles", "config"), rest)
            os.chmod(target, 0o640)
            os.makedirs(os.path.dirname(user_ssh_config(world)))
            os.symlink(target, user_ssh_config(world))
            for _ in range(2):
                self.assert_session(world.run("zed", stdin="y\n", tty=True))
            text = read_text(target)
            self.assertEqual(text.count(INCLUDE_LINE), 1)
            self.assertTrue(text.startswith(INCLUDE_LINE + "\n"), text)
            self.assertIn(rest, text)
            self.assertTrue(os.path.islink(user_ssh_config(world)))
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o640)

    def test_a_line_that_an_earlier_include_overrides_must_go_above_it(self):
        with World("darwin") as world:
            up_box(world)
            other = write_file(
                os.path.join(world.home, "older.config"),
                f"Host lima-{BOX}\n  UserKnownHostsFile /dev/null\n",
            )
            config = f"Include {other}\n{INCLUDE_LINE}\n"
            write_file(user_ssh_config(world), config)
            said = world.run("zed")
            self.assert_refused(said)
            self.assertIn("a line above it wins", said.err)
            self.assertEqual(read_text(user_ssh_config(world)), config)
            self.assert_session(world.run("zed", stdin="y\n", tty=True))
            self.assertEqual(
                read_text(user_ssh_config(world)), INCLUDE_LINE + "\n" + config
            )

    def test_a_line_added_while_yo_asks_is_not_added_again(self):
        with World("darwin") as world:
            up_box(world)
            world.watch.append(("does not reach", lambda: reach_box(world)))
            self.assert_session(world.run("zed", stdin="y\n", tty=True))
            self.assertEqual(world.watch, [], "yo never asked")
            self.assertEqual(read_text(user_ssh_config(world)).count(INCLUDE_LINE), 1)

    def test_every_command_that_needs_the_box_declares_both_forwards(self):
        with World("darwin") as world:
            stopped_box(world)
            write_file(os.path.join(world.home, ".aws", "config"), SSO_DEV)
            for command in (("up",), BOOTSTRAP, ("ssh", "true"), None):
                command = command or ("_ensure-forwards", BOX)
                with self.subTest(command=command):
                    # A dead master is opened again.
                    world.box(forwards=[], master=False)
                    since = len(world.event_log())
                    world.run(*command)
                    names = " ".join(forward_names(world, since))
                    self.assertIn("agent.sock", names)
                    self.assertIn("aws-broker", names)
            self.assertTrue(world.state["master"])

    def test_up_and_bootstrap_take_a_forward_over_while_ssh_and_the_hook_do_not(self):
        with World("darwin") as world:
            up_box(world)
            for command, takes_over in (
                (("_ensure-forwards", BOX), False),
                (("ssh", "true"), False),
                (("up",), True),
                (BOOTSTRAP, True),
            ):
                with self.subTest(command=command):
                    world.box(master=True)
                    since = len(world.event_log())
                    result = world.run(*command)
                    self.assertTrue(result.execed or result.code == 0, result)
                    self.assertEqual(
                        bool(forward_names(world, since)), takes_over, result
                    )

    def test_a_forward_that_cannot_be_declared_is_said_and_stops_no_session(self):
        with World("darwin") as world:
            up_box(world)
            for command in (("ssh", "true"), ("enter",)):
                with self.subTest(command=command):
                    world.fail("ssh", "-O forward", 255, "refused by the test\n")
                    result = world.run(*command, tty=True)
                    self.assert_session(result)
                    self.assertIn("1Password forward", result.err)
            write_file(os.path.join(world.home, ".aws", "config"), SSO_DEV)
            world.box(forwards=[], master=False)
            since = len(world.event_log())
            world.fail("ssh", "aws-broker.sock", 255, "refused by the test\n")
            result = world.run("_ensure-forwards", BOX)
            self.assert_refused(result, "AWS broker forward")
            self.assertIn("agent.sock", " ".join(forward_names(world, since)))
            world.fail("ssh", ".aws-config", 255, "connection lost by the test\n")
            lost = world.run("ssh", "true")
            self.assert_session(lost)
            self.assertIn("cannot reach yolobox as agent", lost.err)
            self.assertNotIn("the operator's login", lost.err)

    def test_a_box_that_is_not_bootstrapped_gets_no_forwards(self):
        with World("darwin") as world:
            world.box(exists=True)
            self.assertEqual(world.run("up").code, 0)
            since = len(world.event_log())
            result = world.run("_ensure-forwards", BOX)
            self.assertEqual(result.code, 0, result)
            self.assertEqual(forward_names(world, since), [])

    def test_the_hook_is_silent_while_another_yo_holds_the_box(self):
        with World("darwin") as world:
            up_box(world)
            # A hook that waits is let in, and then says so instead of hanging.
            with world.box_locked(until="waiting for it"):
                result = world.run("_ensure-forwards", BOX)
            self.assertEqual((result.code, result.out, result.err), (0, "", ""))

    def test_the_hook_gives_up_in_one_line_within_its_30_seconds(self):
        for stage, fact in (
            ("initrd", "is in its initrd: finish its boot with: "),
            ("none", ""),
        ):
            with self.subTest(stage=stage), World("darwin") as world:
                stopped_box(world)
                world.box(power="running", stage=stage, ask_pending=False)
                result = world.run("_ensure-forwards", BOX)
                self.assertEqual(result.code, 1, result)
                self.assertEqual(len(result.err.strip().splitlines()), 1, result.err)
                self.assertIn(fact, result.err)
                self.assertNotIn("waiting for the passphrase", result.err)
                self.assertLessEqual(world.clock.offset, 30)

    def test_a_changed_host_key_is_refused_by_status_and_up_and_the_pin_is_kept(self):
        with World("darwin") as world:
            up_box(world)
            pinned = known_hosts(world)
            world.rekey()
            changed = "REMOTE HOST IDENTIFICATION HAS CHANGED"
            self.assert_refused(world.run("status"), changed)
            self.assertEqual(world.run("down").code, 0)
            self.assert_refused(world.run("up"), changed)
            self.assertEqual(known_hosts(world), pinned)

    def test_a_stranger_on_the_port_gets_no_root_login_passphrase_or_pin(self):
        with World("darwin") as world:
            stopped_box(world)
            # A stranger answers as an initrd that asks for the passphrase.
            world.box(
                listener="foreign", power="running", stage="initrd", ask_pending=True
            )
            self.assert_refused(world.run("up"))
            self.assertEqual(events_named(world, "passphrase"), [])
            self.assertEqual(events_named(world, "root_login"), [])
            self.assertNotIn(host_key_b64(FOREIGN_SEED), known_hosts(world))

    def test_a_box_that_offers_no_host_key_or_junk_fails_up_and_pins_nothing(self):
        for out, fact in (
            ("", "no parseable ssh host keys"),
            ("this is not a host key\n", ""),
        ):
            with self.subTest(out=out), World("darwin") as world:
                stopped_box(world)
                pinned = known_hosts(world)
                world.fail("ssh", "cat /etc/ssh/ssh_host_", 0, "", out=out)
                self.assert_refused(world.run("up"), fact)
                self.assertEqual(known_hosts(world), pinned)

    def test_yo_ssh_alone_forwards_the_1password_agent_and_no_other_command_does(self):
        with World("darwin") as world:
            up_box(world)
            self.assertEqual(events_named(world, "agent_forwarded"), [])
            execed = world.run("ssh", "true").execed
            self.assertIsNotNone(execed)
            options = effective_of_command(execed)
            self.assertEqual(options["forwardagent"], world.agent_socket_path())
            # A forward on a shared master would outlive the pane.
            self.assertNotIn("controlpath", options)  # ssh -G omits "none"

    def test_the_herdr_machine_is_added_once_reach_allowing_and_removed_by_destroy(
        self,
    ):
        with World("darwin") as world:
            stopped_box(world)
            said = world.run(*BOOTSTRAP)
            self.assertEqual(said.code, 0, said)
            self.assertIn("run the same yo command again", said.err)
            self.assertEqual(world.state["herdr_machines"], [])
            reach_box(world)
            for _ in range(2):
                self.assertEqual(world.run(*BOOTSTRAP).code, 0)
                self.assertEqual(len(world.state["herdr_machines"]), 1)
            result = world.run("destroy", "--yes")
            self.assertEqual(result.code, 0, result)
            self.assertEqual(world.state["herdr_machines"], [])

    def test_unparseable_herdr_output_is_an_error_and_a_missing_herdr_a_notice(self):
        with World("darwin") as world:
            reach_box(world)
            stopped_box(world)
            world.fail("herdr", "machine list", 0, "", out="not json at all\n")
            self.assert_refused(world.run(*BOOTSTRAP), "unparseable")
            world.remove_tool("herdr")
            result = world.run(*BOOTSTRAP)
            self.assertEqual(result.code, 0, result)
            self.assertIn("herdr", result.out + result.err)


class LinuxSsh(unittest.TestCase):
    def test_without_1password_a_forwarded_agent_is_never_passed_on(self):
        with World("linux", forwarded_agent=True) as world:
            world.box(
                exists=True,
                bootstrapped=True,
                encrypted=True,
                power="running",
                stage="stage2",
            )
            result = world.run("up")
            self.assertEqual(result.code, 0, result)
            self.assertIn("has no 1Password", result.err)
            execed = world.run("ssh", "true").execed
            self.assertIsNotNone(execed)
            self.assertEqual(effective_of_command(execed)["forwardagent"], "no")
            self.assertEqual(events_named(world, "agent_forwarded"), [])


if __name__ == "__main__":
    unittest.main()
