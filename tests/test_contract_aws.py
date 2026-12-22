"""The AWS credentials broker on this host: which profiles reach the guest, the
broker's socket and its life, the guest's config, and the rule that no credential
reaches any output or file.

The broker is a real process and its socket a real unix socket. The fake aws
answers the credential export. Its protocol is tested in test_aws_broker.py. A
Linux box's broker is the same code under the same paths, so a Mac is enough.
"""

import contextlib
import fcntl
import http.client
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import unittest
from unittest import mock

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
from test_contract_ssh import SSO_DEV, read_text, stopped_box, up_box, write_file
from world import World

SECRETS = (b"fake-secret", b"fake-token", b"AKIAFAKE")
SSO = "sso_start_url = https://corp.example.test/start\n"
REGION = "region = us-east-1\n"
# Left out, each with the warning's words when yo says why: no SSO, no region, a
# region that is not one, and names it will not pass to the guest.
EXCLUDED = (
    ("static", "aws_access_key_id = AKIAEXCLUDED\n", ""),
    ("noregion", SSO, ""),
    ("badregion", SSO + "region = nowhere\n", ""),
    ("quoted", SSO + 'region = "us-east-1;rm"\n', "profile 'quoted' has region"),
    ("-option", SSO + REGION, "profile '-option'"),
    ("semi;colon", SSO + REGION, "profile 'semi;colon'"),
    ("/etc/x", SSO + REGION, "profile '/etc/x'"),
)

# Holds broker.lock with the text of argv[2] in it, PID standing for its own pid, and
# ignores SIGTERM, until its stdin closes. A yo that waits for the lock with no end
# would hang the test: the holder gives up after 60 s and leaves a mark that fails it.
STUCK_BROKER = """
import fcntl, os, select, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], "a+") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lock.truncate(0)
    lock.write(sys.argv[2].replace("PID", str(os.getpid())))
    lock.flush()
    print("locked", flush=True)
    if not select.select([sys.stdin], [], [], 60)[0]:
        open(sys.argv[1] + ".gave-up", "w").close()
"""


def write_aws_config(world, text):
    write_file(os.path.join(world.home, ".aws", "config"), text)


def broker_file(world, name):
    return os.path.join(world.instance_dir(), "aws-broker", name)


def only_broker(world):
    pids = list(world.broker_pids())
    assert len(pids) == 1, "expected one broker, found %r" % (pids,)
    return pids[0]


def stop_broker(world, pid):
    """Kill the broker and wait until it has let go of its lock."""
    os.kill(pid, signal.SIGKILL)
    with open(broker_file(world, "broker.lock"), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)


@contextlib.contextmanager
def stuck_broker(world, text):
    """The box's broker replaced by a process that holds its lock."""
    stop_broker(world, only_broker(world))
    holder = subprocess.Popen(
        [sys.executable, "-IS", "-c", STUCK_BROKER]
        + [broker_file(world, "broker.lock"), text],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert holder.stdout.readline() == b"locked\n"
        yield
    finally:
        holder.stdin.close()
        holder.stdout.close()
        holder.wait()
    gave_up = os.path.exists(broker_file(world, "broker.lock.gave-up"))
    assert not gave_up, "yo waited for a lock that was never freed"


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=30)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


def get(world, path):
    """What the guest socket answers for `path`: (status, body)."""
    connection = UnixConnection(broker_file(world, "guest.sock"))
    connection.request("GET", path)
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response.status, body


def guest_aws_config(world):
    for path, text in world.state["guest_files"].items():
        if path.endswith("aws-config"):
            return text
    return None


class AwsCase(unittest.TestCase):
    """A box that is up, with one SSO profile on the host."""

    config = SSO_DEV

    def setUp(self):
        self.world = World("darwin").__enter__()
        self.addCleanup(self.world.__exit__, None, None, None)
        write_aws_config(self.world, self.config)
        up_box(self.world)

    def check(self, code=0):
        result = self.world.run("aws-check")
        self.assertEqual(result.code, code, result)
        return result


class Broker(AwsCase):
    def test_the_broker_serves_health_and_credentials_on_its_private_socket(self):
        self.assertEqual(get(self.world, "/health")[0], 200)
        status, body = get(self.world, "/creds/dev")
        self.assertEqual(status, 200)
        self.assertIn(b"AKIAFAKE", body)
        self.assertEqual(get(self.world, "/creds/nope")[0], 403)
        mode = os.stat(broker_file(self.world, "guest.sock")).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_one_broker_is_kept_and_replaced_when_dead_or_out_of_date(self):
        first = only_broker(self.world)
        self.check()
        self.assertEqual(only_broker(self.world), first)
        stop_broker(self.world, first)
        self.check()
        second = only_broker(self.world)
        self.assertNotEqual(second, first)
        # A changed allow list.
        write_aws_config(self.world, SSO_DEV + SSO_DEV.replace("dev", "ops"))
        self.check()
        third = only_broker(self.world)
        self.assertNotEqual(third, second)
        self.assertEqual(get(self.world, "/creds/ops")[0], 200)
        # A new host process to watch.
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
        )
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.stdin.close)
        self.world.box(host_agent_pid=sleeper.pid)
        self.assertIn("broker running but stale", self.world.run("status").out)
        self.check()
        self.assertNotEqual(only_broker(self.world), third)
        lock = json.loads(read_text(broker_file(self.world, "broker.lock")))
        self.assertEqual(lock["watch_pid"], sleeper.pid)

    def test_no_profile_left_removes_the_guest_config_and_stops_the_broker(self):
        os.remove(os.path.join(self.world.home, ".aws", "config"))
        self.world.fail("ssh", "rm -f", 1, "rm: cannot remove: Permission denied\n")
        failed = self.world.run("up")
        self.assertEqual(failed.code, 1, failed)
        self.assertIn("Permission denied", failed.err)
        result = self.world.run("up")
        self.assertEqual(result.code, 0, result)
        self.assertIsNone(guest_aws_config(self.world))
        removed = self.world.state["guest_removed"]
        self.assertTrue(any(path.endswith("aws-config") for path in removed), removed)
        self.assertEqual(self.world.broker_pids(), {})

    def test_destroy_stops_the_broker(self):
        only_broker(self.world)
        result = self.world.run("destroy", "--yes")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.world.broker_pids(), {})

    def test_aws_check_passes_the_guest_helpers_exit_code(self):
        self.world.fail("ssh", "aws-check", 3, "")
        self.check(code=3)

    def test_the_broker_dir_and_log_stay_private_and_the_log_is_kept(self):
        broker = os.path.join(self.world.instance_dir(), "aws-broker")
        log = broker_file(self.world, "broker.log")
        self.assertEqual(stat.S_IMODE(os.stat(broker).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)
        os.chmod(broker, 0o755)
        write_aws_config(self.world, SSO_DEV.replace("dev", "two"))
        self.assertEqual(self.world.run("up").code, 0)
        self.assertEqual(stat.S_IMODE(os.stat(broker).st_mode), 0o700)
        # The replaced broker's lines stay, ahead of the new one's.
        self.assertIn("SIGTERM; shutting down", read_text(log))

    def test_no_credential_reaches_any_output_log_or_file(self):
        outputs = [self.world.run("aws-check"), self.world.run("up")]
        get(self.world, "/creds/dev")
        for secret in SECRETS:
            for result in outputs:
                self.assertNotIn(secret, (result.out + result.err).encode(), result)
            for directory, _, names in os.walk(self.world.root):
                for path in (os.path.join(directory, name) for name in names):
                    if stat.S_ISREG(os.lstat(path).st_mode):
                        with open(path, "rb") as handle:
                            self.assertNotIn(secret, handle.read(), path)

    def test_yo_empties_the_lock_file_before_it_starts_a_broker(self):
        stop_broker(self.world, only_broker(self.world))
        # A broker that dies before it writes must not leave the old pid to read.
        python = os.path.join(self.world.bin, "python3")
        os.remove(python)
        os.symlink(os.path.join(self.world.bin, "false"), python)
        self.assertIn("aws-broker failed (exit 1)", self.check(code=1).err)
        self.assertEqual(read_text(broker_file(self.world, "broker.lock")), "")

    def test_a_held_lock_with_no_broker_in_it_is_still_starting(self):
        for text in (
            "",
            "{",
            "[]",
            '{"pid": 1, "watch_pid": 2, "allow": []}',
            '{"pid": true, "watch_pid": 2, "allow": []}',
            '{"pid": "7", "watch_pid": 2, "allow": []}',
        ):
            with self.subTest(text=text), stuck_broker(self.world, text):
                said = self.check(code=1).err
                self.assertIn("is still starting; run this again", said)
                self.assertIn("still starting", self.world.run("status").out)
            self.check()

    def test_a_broker_that_ignores_sigterm_is_reported_with_its_pid(self):
        with stuck_broker(self.world, '{"pid": PID, "watch_pid": 2, "allow": []}'):
            said = self.check(code=1).err
            self.assertRegex(said, r"\(pid \d+\) did not exit within 10s")

    def test_status_reads_the_broker_only_under_yos_lock(self):
        written = read_text(broker_file(self.world, "broker.lock"))
        yo_lock = os.stat(broker_file(self.world, "yo.lock"))
        real_flock = fcntl.flock

        def flock(target, operation):
            fd = target if isinstance(target, int) else target.fileno()
            if operation == fcntl.LOCK_EX and os.path.samestat(os.fstat(fd), yo_lock):
                # The other yo's broker finishes its start, then yo lets go.
                write_file(broker_file(self.world, "broker.lock"), written)
                real_flock(starter, fcntl.LOCK_UN)
            return real_flock(target, operation)

        # Another yo is starting a broker: it holds yo.lock, and the new broker
        # holds its own lock with nothing written yet.
        with open(broker_file(self.world, "yo.lock"), "rb") as starter:
            real_flock(starter, fcntl.LOCK_EX)
            os.truncate(broker_file(self.world, "broker.lock"), 0)
            with mock.patch.object(fcntl, "flock", flock):
                result = self.world.run("status")
        self.assertIn("aws: broker healthy", result.out, result)


class Profiles(unittest.TestCase):
    def test_only_sso_profiles_with_a_valid_region_reach_the_guest(self):
        excluded = "".join("[profile %s]\n%s" % row[:2] for row in EXCLUDED)
        with World("darwin") as world:
            write_aws_config(world, SSO_DEV + excluded)
            stopped_box(world)
            result = world.run("up")
            self.assertEqual(result.code, 0, result)
            text = guest_aws_config(world)
            self.assertIn("[profile dev]", text)
            self.assertIn(REGION.strip(), text)
            for name, _, warning in EXCLUDED:
                self.assertNotIn(name, text)
                self.assertIn(warning, result.err)

    def test_an_aws_config_yo_cannot_read_stops_up_and_names_the_file(self):
        with World("darwin") as world:
            stopped_box(world)
            path = os.path.join(world.home, ".aws", "config")
            os.makedirs(os.path.dirname(path))
            for data, fact in (
                (b"[profile dev\n", "cannot parse"),
                (b"[profile\n", "cannot parse"),
                (b"[profile dev]\n\xff\n", "cannot read"),
                (None, "Is a directory"),
            ):
                with self.subTest(fact=fact):
                    os.mkdir(path) if data is None else write_file(path, data)
                    result = world.run("up")
                    self.assertEqual(result.code, 1, result)
                    self.assertIn(fact, result.err)
                    self.assertIn(path, result.err)
                    os.rmdir(path) if data is None else os.remove(path)
            elsewhere = write_file(os.path.join(world.home, "elsewhere.cfg"), "[p\n")
            world.env = {"AWS_CONFIG_FILE": elsewhere}
            self.assertIn("cannot parse %s" % elsewhere, world.run("up").err)

    def test_no_aws_tool_means_no_broker(self):
        with World("darwin") as world:
            write_aws_config(world, SSO_DEV)
            world.remove_tool("aws")
            up_box(world)
            self.assertEqual(world.broker_pids(), {})
            self.assertFalse(os.path.exists(broker_file(world, "guest.sock")))


if __name__ == "__main__":
    unittest.main()
