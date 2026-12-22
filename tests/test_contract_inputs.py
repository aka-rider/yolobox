"""What yo refuses in what it reads: ssh config files, a home ssh cannot be given
and the 1Password agent's answers. Each test runs yo through World.run and checks
the exit code, the fact, the remedy and the world.
"""

import hashlib
import os
import socket
import stat
import struct
import unittest
from unittest import mock

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
import world as worlds
from test_contract_ssh import (
    config_path,
    read_text,
    stopped_box,
    up_box,
    user_ssh_config,
    write_file,
)
from world import World

SIGN, IDENTITIES = 13, 11
# The disk passphrase yo derives from the fake agent's fixed disk key. A change of the
# derivation makes existing boxes unopenable, so this literal fails it.
DISK_PASSPHRASE = b"6027b9b5f2e6b85ad8e37d809cfc503364f57755085750a5ab8474c4b2b24796"
RSA = worlds.ssh_string(b"ssh-rsa") + worlds.ssh_string(b"\x01" * 257)
DISK = (worlds.ed25519_blob(worlds.DISK_SEED), "yolobox-disk")
OPERATOR = (worlds.ed25519_blob(worlds.OPERATOR_SEED), "yolobox-operator")
OTHER = worlds.ed25519_blob(worlds.FOREIGN_SEED)


def zed(world):
    return world.run("zed", stdin="y\n", tty=True)


class Case(unittest.TestCase):
    def refused(self, result, *facts):
        self.assertEqual(result.code, 1, result)
        for fact in facts:
            self.assertIn(fact, result.err)


class SshConfigFiles(Case):
    def test_a_user_config_ssh_refuses_is_named_with_its_fix_and_kept(self):
        with World("darwin") as world:
            up_box(world)
            path = user_ssh_config(world)
            for text, mode, uid_shift, fact in (
                ("Lizard yes\n", 0o600, 0, "Bad configuration option"),
                ("Host other\n", 0o664, 0, "chmod go-w"),
                ("Host other\n", 0o602, 0, "chmod go-w"),
                ("Host other\n", 0o600, 1, "sudo chown %d" % (os.getuid() + 1)),
                ("Host other\n", 0o000, 0, "cannot read"),
            ):
                with self.subTest(fact=fact, mode=oct(mode)):
                    write_file(path, text)
                    os.chmod(path, mode)
                    uid = os.getuid() + uid_shift
                    with mock.patch.object(os, "getuid", return_value=uid):
                        self.refused(zed(world), path, fact)
                    self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode)
                    os.chmod(path, 0o600)
                    self.assertEqual(read_text(path), text)

    def test_a_config_yo_cannot_write_is_refused_and_nothing_is_made(self):
        with World("darwin") as world:
            up_box(world)
            config = user_ssh_config(world)
            ssh_dir = os.path.dirname(config)
            write_file(config, "Host other\n")
            os.chmod(ssh_dir, 0o500)
            try:
                self.refused(zed(world))
            finally:
                os.chmod(ssh_dir, 0o700)
            self.assertEqual(read_text(config), "Host other\n")
            os.remove(config)
            target = os.path.join(os.path.realpath(world.home), "gone", "config")
            os.symlink(target, config)
            self.refused(zed(world), 'symlink to "%s"' % target)
            self.assertFalse(os.path.lexists(os.path.dirname(target)))

    def test_a_home_ssh_cannot_be_given_is_refused_and_nothing_is_written(self):
        for suffix, fact in (
            ('q"x', "double quote"),
            ("a\tb", "cannot be written into an ssh config"),
            ("a${HOME}b", "cannot be passed to ssh"),
        ):
            with self.subTest(fact=fact), World("darwin") as world:
                up_box(world)
                world.home = os.path.join(world.root, suffix)
                os.makedirs(os.path.join(world.home, ".lima", "yolobox"))
                self.refused(zed(world), fact)
                self.assertFalse(os.path.exists(config_path(world, "yo.ssh.config")))


class AgentAnswers(Case):
    def test_a_sign_request_the_agent_fails_is_refused_and_derives_no_passphrase(self):
        for label, answers, fact in (
            ("dropped", {SIGN: b""}, "declined or timed out"),
            ("reset", {SIGN: "reset"}, "declined or timed out"),
            ("hung up", {SIGN: struct.pack(">I", 40) + b"\x0e"}, "hung up"),
            ("refused", {}, "declined to sign"),
            ("empty", {SIGN: b"\0\0\0\0"}, "a reply of 0 bytes"),
            ("unknown", {IDENTITIES: worlds.ssh_string(b"\x63")}, "message type 99"),
        ):
            with self.subTest(label), World("darwin") as world:
                stopped_box(world)
                world.agent_answers = answers
                world.agent_refuses_sign = label == "refused"
                result = world.run("up")
                self.refused(result, fact)
                self.assertNotIn("passphrase", world.events)
                if fact.startswith("declined"):
                    self.assertIn("run the same yo command again", result.err)
                    self.assertNotIn("yo up", result.err)

    def test_a_missing_or_dead_agent_socket_is_1password_not_running(self):
        for platform, stale, cause in (
            ("darwin", False, "No such file or directory"),
            ("linux", True, "Connection refused"),
        ):
            with self.subTest(platform=platform), World(platform) as world:
                if platform == "darwin":
                    stopped_box(world)
                path = world.agent_socket_path()
                os.remove(path)
                if stale:
                    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    listener.bind(path)
                    listener.close()
                self.refused(
                    world.run("up"),
                    "1Password is not running on this host",
                    "(%s)" % cause,
                )

    def test_each_key_yo_names_must_be_exactly_one_key(self):
        for platform, keys, fact in (
            ("darwin", [OPERATOR], "no key titled yolobox-disk"),
            (
                "darwin",
                [DISK, (OTHER, "yolobox-disk")],
                "offers 2 keys titled yolobox-disk",
            ),
            ("darwin", [(RSA, "yolobox-disk")], "must be an Ed25519 key, not ssh-rsa"),
            ("linux", [DISK], "has no key titled yolobox-operator"),
            (
                "linux",
                [OPERATOR, (OTHER, "yolobox-operator")],
                "offers 2 keys titled yolobox-operator",
            ),
            ("linux", [], "1Password lists no key"),
        ):
            with self.subTest(fact=fact), World(platform) as world:
                if platform == "darwin":
                    stopped_box(world)
                world.agent_keys = keys
                self.refused(world.run("up"), fact)

    def test_the_disk_passphrase_derivation_is_pinned(self):
        with World("darwin") as world:
            up_box(world)
            events = [e for e in world.event_log() if e["event"] == "passphrase"]
            digest = hashlib.sha256(DISK_PASSPHRASE).hexdigest()
            self.assertEqual(events[0]["digest"], digest)


if __name__ == "__main__":
    unittest.main()
