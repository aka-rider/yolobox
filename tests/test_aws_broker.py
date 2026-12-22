"""The AWS broker as a process: its command line, its files and its socket.

Needs a Python with `select.kqueue` or `os.pidfd_open`.
"""

import contextlib
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shell_harness import REPO

BROKER = str(REPO / "aws-broker")
SECRETS = ("s3cr3t-value", "token-value", "AKIAEXAMPLE")
SSO_BODY = (
    "the host's SSO session expired: run `aws sso login --profile %s` on the host\n"
)
DENIED_BODY = (
    "AWS denied profile %s's role to your SSO user; the host's `aws` fails the "
    "same way. Ask your AWS admin for access, or use another profile\n"
)
OTHER_BODY = "mint failed; the detail is in broker.log on the host\n"
FAILED_BODY = "request failed; the detail is in broker.log\n"
HEALTH = b"GET /health HTTP/1.0\r\n\r\n"

# The broker with some of its constants changed, and `prelude` run first to break a
# standard library call. Without either, a test runs the broker file itself.
LAUNCH = """
import importlib.machinery, importlib.util, json, sys
settings, prelude, path = json.loads(sys.argv.pop(1)), sys.argv.pop(1), sys.argv.pop(1)
exec(prelude)
loader = importlib.machinery.SourceFileLoader("aws_broker", path)
broker = importlib.util.module_from_spec(importlib.util.spec_from_loader("aws_broker", loader))
loader.exec_module(broker)
vars(broker).update(settings)
sys.argv[0] = path
broker.main()
"""

# `aws`: records its argv, then answers with the next entry of `answers` (the last one
# repeats). A "gate" is a FIFO it reads to its end before it answers.
FAKE_AWS = """#!PYTHON -IS
import json, os, sys
here = os.path.dirname(os.path.realpath(__file__))
with open(here + "/calls", "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
with open(here + "/answers") as handle:
    answers = json.load(handle)
answer = answers.pop(0) if len(answers) > 1 else answers[0]
with open(here + "/answers", "w") as handle:
    json.dump(answers, handle)
if "gate" in answer:
    with open(answer["gate"]) as gate:
        gate.read()
sys.stdout.buffer.write(answer["out"].encode("latin-1"))
sys.stderr.buffer.write(answer["err"].encode("latin-1"))
sys.exit(answer["code"])
""".replace("PYTHON", sys.executable)

# An `aws` that hangs, with a grandchild that holds the FIFO $MINT_FIFO open: a reader
# of the FIFO sees its end only once the grandchild is dead.
HUNG_AWS = """#!/bin/sh
sh -c 'exec 3>"$MINT_FIFO"; echo started >&3; exec sleep 600' &
exec sleep 600
"""


def expires_in(seconds):
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def answer(out="", err="", code=0, **more):
    return dict(out=out, err=err, code=code, **more)


def credentials(lifetime=86400, **fields):
    """The answer of an `aws` that succeeds; a field of None is left out."""
    data = {
        "Version": 1,
        "AccessKeyId": "AKIAEXAMPLE",
        "SecretAccessKey": "s3cr3t-value",
        "SessionToken": "token-value",
        "Expiration": expires_in(lifetime),
        **fields,
    }
    return answer(json.dumps({k: v for k, v in data.items() if v is not None}))


def failure(err, out="", code=255):
    return answer(out, err, code)


class BrokerCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="awsb", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.root)
        self.dir = os.path.join(self.root, "d")
        self.bin = os.path.join(self.root, "bin")
        os.mkdir(self.dir)
        os.mkdir(self.bin)
        self.sock = os.path.join(self.dir, "guest.sock")
        self.lock = os.path.join(self.dir, "broker.lock")
        self.log = os.path.join(self.dir, "broker.log")
        self.env = {**os.environ, "PATH": self.bin + ":" + os.environ["PATH"]}
        self.fake_aws(FAKE_AWS)
        self.answers(credentials())

    def fake_aws(self, script):
        path = Path(self.bin, "aws")
        path.write_text(script)
        path.chmod(0o755)

    def answers(self, *answers):
        Path(self.bin, "answers").write_text(json.dumps(answers))

    def mints(self):
        """The profiles `aws` was run for, in order."""
        calls = Path(self.bin, "calls")
        lines = calls.read_text().splitlines() if calls.exists() else []
        return [json.loads(line)[3] for line in lines]

    def argv(self, allow, watch_pid, settings=None, prelude=""):
        command = [BROKER]
        if settings or prelude:
            command = ["-c", LAUNCH, json.dumps(settings or {}), prelude, BROKER]
        command += ["--dir", self.dir, "--watch-pid", str(watch_pid)]
        return [sys.executable, *command, "--allow", *allow]

    def run_broker(self, *allow, watch_pid=None, **how):
        """Start a broker; the call returns once it serves or has refused. A broker
        that keeps a pipe of its caller open fails here by the timeout."""
        done = subprocess.run(
            self.argv(allow or ["dev"], watch_pid or os.getpid(), **how),
            env=self.env,
            # A pipe, so that the broker's own stdin is not /dev/null already.
            input="",
            capture_output=True,
            text=True,
            timeout=30,
        )
        if done.returncode == 0:
            self.addCleanup(self.stop, self.written()["pid"])
        return done

    def start(self, *allow, **how):
        done = self.run_broker(*allow, **how)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        return self.written()["pid"]

    def refused(self, fact, *allow, **how):
        done = self.run_broker(*allow, **how)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertEqual(done.stderr.count("\n"), 1, done.stderr)
        self.assertIn(fact, done.stderr)

    def written(self):
        with open(self.lock) as handle:
            return json.load(handle)

    def locked(self):
        with open(self.lock, "rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def wait_for_exit(self):
        """Block until the broker let go of its lock."""
        handle = os.open(self.lock, os.O_RDONLY)
        waiter = threading.Thread(
            target=fcntl.flock, args=(handle, fcntl.LOCK_EX), daemon=True
        )
        waiter.start()
        waiter.join(30)
        # Not closed on failure: macOS blocks a close until the flock returns.
        self.assertFalse(waiter.is_alive(), "the broker did not exit")
        os.close(handle)

    def stop(self, pid):
        if os.path.exists(self.lock) and self.locked():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            self.wait_for_exit()

    def logged(self):
        with open(self.log, errors="replace") as handle:
            return handle.read()

    def connect(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(client.close)
        client.settimeout(10)
        client.connect(self.sock)
        return client

    def exchange(self, request, half_close=False):
        """Send raw bytes, return everything the broker answers until it closes."""
        raw = b""
        with self.connect() as client:
            # The broker may answer and hang up before it has read everything.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                client.sendall(request)
                if half_close:
                    client.shutdown(socket.SHUT_WR)
            with contextlib.suppress(ConnectionResetError):
                while chunk := client.recv(4096):
                    raw += chunk
        return raw

    def get(self, path):
        raw = self.exchange(f"GET {path} HTTP/1.0\r\n\r\n".encode())
        head, _, body = raw.partition(b"\r\n\r\n")
        return int(head.split()[1]), body.decode()

    def token(self, profile="dev"):
        """The SessionToken served for the profile, or the status when it is not 200."""
        status, body = self.get(f"/creds/{profile}")
        return json.loads(body)["SessionToken"] if status == 200 else status


class TestStart(BrokerCase):
    def test_only_a_profile_name_inside_the_pattern_is_accepted(self):
        bad = ["", ".hidden", "_x", "a b", "a\n", "\na", "a/b", "..", "a;b", "é"]
        for name in bad:
            with self.subTest(name=name):
                self.refused("invalid profile name", "ok", name)
        self.assertEqual(os.listdir(self.dir), [])
        names = ["dev", "A", "0", "prod-eu_1.2", "a.b"]
        self.start(*names)
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(self.token(name), "token-value")

    def test_it_writes_who_it_is_keeps_its_files_private_and_runs_alone(self):
        # The umask of a careless caller does not open the socket, lock or log.
        pid = self.start("b", "a", prelude="import os; os.umask(0)")
        self.assertEqual(
            self.written(), {"pid": pid, "watch_pid": os.getpid(), "allow": ["a", "b"]}
        )
        self.assertTrue(self.locked())
        self.assertNotEqual(os.getsid(pid), os.getsid(0))
        for path in (self.sock, self.lock, self.log):
            self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600, path)
        self.refused("another aws-broker runs", "other")
        self.assertEqual(self.written()["pid"], pid)
        self.assertEqual(self.get("/health")[0], 200)

    def test_a_killed_brokers_socket_and_lock_do_not_stop_the_next_start(self):
        os.kill(self.start(), signal.SIGKILL)
        self.wait_for_exit()
        self.assertTrue(os.path.exists(self.sock))
        self.start()
        self.assertEqual(self.get("/health")[0], 200)

    def test_anything_but_a_socket_at_the_socket_path_is_left_alone(self):
        target = os.path.join(self.root, "target")
        Path(target).write_text("precious")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(os.path.join(self.root, "live"))
        for name, make in [
            ("a file", lambda: Path(self.sock).write_text("precious")),
            ("a link to a file", lambda: os.symlink(target, self.sock)),
            ("a link to a socket", lambda: os.symlink(self.root + "/live", self.sock)),
        ]:
            with self.subTest(name):
                make()
                before = os.lstat(self.sock)
                self.refused("is not a socket")
                self.assertEqual(os.lstat(self.sock), before)
                os.remove(self.sock)
        self.assertEqual(Path(target).read_text(), "precious")

    def test_what_stops_a_start_is_one_line_and_leaves_no_socket(self):
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        unwatchable = (
            "import os, select\nselect.__dict__.pop('kqueue', None)\n"
            "os.__dict__.pop('pidfd_open', None)"
        )
        full = (
            "import os\n"
            "def ftruncate(*args): raise OSError('disk full')\n"
            "os.ftruncate = ftruncate"
        )
        crash = (
            "import os, select\n"
            "def boom(*args): raise RuntimeError('lizard')\n"
            "fork = os.fork\n"
            "def fork_and_break():\n"
            "    child = fork()\n"
            "    if child == 0: select.kqueue = os.pidfd_open = boom\n"
            "    return child\n"
            "os.fork = fork_and_break"
        )
        for name, fact, how in [
            ("a crash", self.log, {"prelude": crash}),
            ("dead pid", f"watched pid {gone.pid} is not", {"watch_pid": gone.pid}),
            ("no watch", "neither select.kqueue nor", {"prelude": unwatchable}),
            ("lock not written", "disk full", {"prelude": full}),
        ]:
            with self.subTest(name):
                self.refused(fact, **how)
                self.assertFalse(os.path.lexists(self.sock))
                self.assertFalse(self.locked())
        os.remove(self.lock)
        os.mkdir(self.lock)
        self.refused("cannot lock")
        os.rmdir(self.lock)
        # Past the length a unix socket path may have.
        self.dir = os.path.join(self.dir, "x" * 100)
        os.mkdir(self.dir)
        self.refused("cannot bind unix socket")


class TestEnd(BrokerCase):
    def recording_exits(self):
        """A prelude that appends every os._exit status to a file, and the file."""
        path = os.path.join(self.root, "exits")
        return (
            "import os\nreal = os._exit\n"
            "def _exit(status):\n"
            f"    with open({path!r}, 'a') as handle: handle.write(str(status))\n"
            "    real(status)\n"
            "os._exit = _exit\n"
        ), Path(path)

    def assert_gone(self, why, exits, status):
        self.wait_for_exit()
        self.assertFalse(os.path.lexists(self.sock))
        self.assertIn(f"{why}; shutting down", self.logged())
        # One is the parent that started it, which may still run when the broker ends.
        self.assertEqual(sorted(exits.read_text()), sorted(f"0{status}"))

    def test_sigterm_removes_the_socket_frees_the_lock_and_is_logged(self):
        prelude, exits = self.recording_exits()
        os.kill(self.start(prelude=prelude), signal.SIGTERM)
        self.assert_gone("SIGTERM", exits, 0)
        # The next broker appends to the log.
        self.stop(self.start())
        self.assertEqual(self.logged().count("SIGTERM; shutting down"), 2)

    def test_the_watched_pids_exit_ends_it(self):
        watched = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
        )
        self.addCleanup(watched.wait)
        self.addCleanup(watched.stdin.close)
        prelude, exits = self.recording_exits()
        self.start(watch_pid=watched.pid, prelude=prelude)
        self.assertEqual(self.get("/health")[0], 200)
        watched.stdin.close()
        self.assert_gone(f"watched pid {watched.pid} exited", exits, 0)

    def test_a_watch_that_fails_ends_it_with_status_1(self):
        prelude, exits = self.recording_exits()
        broken = (
            "import select, selectors\n"
            "def fail(*args): raise OSError('watch broke')\n"
            "if hasattr(select, 'kqueue'):\n"
            "    real_queue = select.kqueue\n"
            "    class Queue:\n"
            "        def __init__(self): self.real = real_queue()\n"
            "        def __getattr__(self, name): return getattr(self.real, name)\n"
            "        def control(self, changes, *args):\n"
            "            return fail() if changes is None else "
            "self.real.control(changes, *args)\n"
            "    select.kqueue = Queue\n"
            "else:\n"
            "    select.select = fail\n"
        )
        self.start(prelude=prelude + broken)
        self.assert_gone(f"waiting for pid {os.getpid()} failed: watch broke", exits, 1)

    def test_sigterm_inside_a_log_write_still_ends_it(self):
        # The signal lands on the thread that holds the log's lock.
        prelude = (
            "import os, signal\nreal, fired = os.fstat, []\n"
            "def fstat(fd):\n"
            "    if fd == 2 and not fired:\n"
            "        fired.append(os.kill(os.getpid(), signal.SIGTERM))\n"
            "    return real(fd)\n"
            "os.fstat = fstat\n"
        )
        self.start(prelude=prelude)
        self.exchange(HEALTH)  # its log line takes the lock
        self.wait_for_exit()
        self.assertFalse(os.path.lexists(self.sock))


class TestMintProcesses(BrokerCase):
    """A hung `aws` and what it spawned, watched through a FIFO."""

    def setUp(self):
        super().setUp()
        self.fake_aws(HUNG_AWS)
        fifo = os.path.join(self.root, "fifo")
        os.mkfifo(fifo)
        self.env["MINT_FIFO"] = fifo
        self.reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, self.reader)

    def read_grandchild(self):
        ready, _, _ = select.select([self.reader], [], [], 30)
        self.assertEqual(ready, [self.reader], "the grandchild still holds the FIFO")
        return os.read(self.reader, 8)

    def test_a_timed_out_mint_leaves_no_grandchild(self):
        self.start(settings={"MINT_TIMEOUT_SECONDS": 3})
        self.assertEqual(self.get("/creds/dev"), (500, OTHER_BODY))
        self.assertIn("timed out after 3s", self.logged())
        self.assertEqual(self.read_grandchild(), b"started\n")
        self.assertEqual(self.read_grandchild(), b"")

    def test_a_broker_that_ends_takes_the_mint_in_flight_with_it(self):
        pid = self.start()
        client = self.connect()
        client.sendall(b"GET /creds/dev HTTP/1.0\r\n\r\n")
        self.assertEqual(self.read_grandchild(), b"started\n")
        os.kill(pid, signal.SIGTERM)
        self.assertEqual(self.read_grandchild(), b"")
        self.wait_for_exit()


class TestRequests(BrokerCase):
    def test_health_says_it_is_up_and_names_nothing_about_the_host(self):
        self.start()
        raw = self.exchange(HEALTH)
        self.assertIn(b"\r\nServer: aws-broker\r\n", raw)
        self.assertIn(b"Content-Type: application/json\r\n", raw)
        self.assertNotIn(b"Python", raw)
        self.assertEqual(json.loads(raw.partition(b"\r\n\r\n")[2]), {"ok": True})

    def test_only_an_allowed_profile_is_served(self):
        self.start("dev", "prod")
        for path in ["/creds/other", "/creds/", "/creds/dev?x=1", "/creds/../dev"]:
            with self.subTest(path=path):
                status, body = self.get(path)
                self.assertEqual(status, 403)
                self.assertIn("is not allowlisted; allowed: dev, prod\n", body)
        for path in ["/nope", "/creds", "/credsdev", "/x/creds/dev", "/"]:
            with self.subTest(path=path):
                self.assertEqual(self.get(path), (404, ""))
        self.assertEqual(self.mints(), [])
        raw = self.exchange(b"GET /creds/other HTTP/1.0\r\n\r\n")
        self.assertIn(b"Content-Type: text/plain\r\n", raw)

    def test_the_credentials_are_served_in_the_credential_process_shape(self):
        self.start()
        status, body = self.get("/creds/dev")
        self.assertEqual(status, 200)
        served = json.loads(body)
        self.assertEqual(served.pop("Expiration")[-1], "Z")
        self.assertEqual(
            served,
            {
                "Version": 1,
                "AccessKeyId": "AKIAEXAMPLE",
                "SecretAccessKey": "s3cr3t-value",
                "SessionToken": "token-value",
            },
        )
        for secret in SECRETS:
            self.assertNotIn(secret, self.logged())

    def test_every_expiration_the_cli_prints_is_served_as_utc_with_a_zone(self):
        shapes = [
            "2099-01-01T00:00:00",
            "2099-01-01T00:00:00Z",
            "2099-01-01 00:00:00+00:00",
            "2099-01-01T00:00:00+0000",
            "2099-01-01T00:00:00.5Z",
            "2099-01-01T00:00:00.0000000009Z",
            "2099-01-01T01:00:00+01:00",
            "2098-12-31T19:00:00-0500",
        ]
        profiles = [f"p{n}" for n in range(len(shapes))]
        self.answers(*[credentials(Expiration=shape) for shape in shapes])
        self.start(*profiles)
        for profile, shape in zip(profiles, shapes):
            with self.subTest(shape=shape):
                served = json.loads(self.get(f"/creds/{profile}")[1])
                self.assertEqual(served["Expiration"], "2099-01-01T00:00:00Z")

    def test_a_failed_mint_is_a_500_that_keeps_the_detail_in_the_log(self):
        detail = "arn:aws:iam::123456789012:role/x /Users/u/.aws/sso/cache"
        good = credentials()["out"]
        unusable = "field Expiration is unusable"
        field = "is missing or not a non-empty string"
        cases = [
            (failure(f"{wording} {detail}"), SSO_BODY, detail)
            for wording in [
                "Token has expired",
                "refresh failed",
                "Error loading SSO Token: none",
                "The SSO session associated with this profile has expired",
            ]
        ]
        cases += [
            (failure(f"{wording} {detail}"), DENIED_BODY, detail)
            for wording in [
                "ForbiddenException",
                "AccessDenied",
                "UnauthorizedException",
            ]
        ]
        cases += [
            (answer(text), OTHER_BODY, fact)
            for text, fact in [
                ("", "unparseable"),
                ("not json", "unparseable"),
                ("\xff\xfe", "unparseable"),
                ("[]", "is a list, not an object"),
                ("null", "is a NoneType, not an object"),
                ('"x"', "is a str, not an object"),
                ("3", "is a int, not an object"),
            ]
        ]
        cases += [
            (credentials(Expiration=value), OTHER_BODY, unusable)
            for value in [
                "soon",
                "2030-01-02",
                "2030-01-02T03:04:05ZZ",
                "9999-99-99T99:99:99Z",
                "9999-12-31T23:59:59-01:00",
            ]
        ]
        cases += [
            (credentials(**{name: value}), OTHER_BODY, f"{name} {field}")
            for name, value in [
                ("Expiration", ""),
                ("Expiration", 12345),
                ("AccessKeyId", ""),
                ("AccessKeyId", None),
                ("SecretAccessKey", 7),
            ]
        ]
        cases += [
            (credentials(SessionToken=None), OTHER_BODY, "long-lived"),
            (credentials(SessionToken=""), OTHER_BODY, "long-lived"),
            (failure(f"kaboom {detail}"), OTHER_BODY, detail),
            (failure("bad \xff\xfe byte"), OTHER_BODY, "bad \ufffd\ufffd byte"),
            # A CLI that fails after it printed the credentials.
            (failure("", good, 1), OTHER_BODY, f"(exit 1): no stderr, {len(good)} b"),
            (failure("warning: x", good), OTHER_BODY, "warning: x"),
        ]
        profiles = [f"p{n}" for n in range(len(cases))]
        self.answers(*[reply for reply, _, _ in cases])
        self.start(*profiles)
        for profile, (reply, body, fact) in zip(profiles, cases):
            with self.subTest(profile=profile, reply=reply):
                expected = body % profile if "%s" in body else body
                self.assertEqual(self.get(f"/creds/{profile}"), (500, expected))
                line = self.logged().split(f"{profile}: mint failed: ")[1]
                self.assertIn(fact, line.split("\n")[0])
        for secret in SECRETS:
            self.assertNotIn(secret, self.logged())
        os.remove(os.path.join(self.bin, "aws"))
        self.stop(self.written()["pid"])
        self.env["PATH"] = self.bin
        self.start()
        self.assertEqual(self.get("/creds/dev"), (500, OTHER_BODY))
        self.assertIn("'aws' is not on PATH", self.logged())

    def test_the_cli_is_asked_for_the_profile_and_reads_no_stdin_of_the_broker(self):
        self.fake_aws(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "null = os.path.samestat(os.fstat(0), os.stat(os.devnull))\n"
            "print(json.dumps({'AccessKeyId': 'a', 'SecretAccessKey': 's',\n"
            "  'SessionToken': ' '.join(sys.argv[1:]) if null else 'inherited',\n"
            "  'Expiration': '2099-01-01T00:00:00Z'}))\n"
        )
        # /dev/null as fd 0 of the broker must not be what makes this pass.
        self.start(prelude="import os; os.dup2 = lambda a, b, real=os.dup2: "
                   "None if b == 0 else real(a, b)")  # fmt: skip
        self.assertEqual(
            self.token(),
            "configure export-credentials --profile dev --format process",
        )

    def test_a_bug_or_crash_answers_no_detail_and_logs_a_sanitized_traceback(self):
        self.start(
            prelude="import json\nreal = json.dumps\n"
            "def dumps(value):\n"
            "    if value == {'ok': True}: raise RuntimeError('/Users/u \\x1b[31m')\n"
            "    return real(value)\n"
            "json.dumps = dumps\n"
        )
        self.assertEqual(self.get("/health"), (500, FAILED_BODY))
        self.assertIn("request failed: /health\nTraceback", self.logged())
        self.assertIn("RuntimeError: /Users/u ?[31m", self.logged())
        self.assertEqual(self.get("/nope")[0], 404)
        self.stop(self.written()["pid"])
        self.start(
            prelude="import http.client\n"
            "def parse(*a, **k): raise RuntimeError('guest said \\x1b[31m')\n"
            "http.client.parse_headers = parse\n"
        )
        for _ in range(2):
            self.assertEqual(self.exchange(HEALTH), b"")
        self.assertIn("request handler crashed: Traceback", self.logged())
        self.assertIn("RuntimeError: guest said ?[31m", self.logged())
        self.assertNotIn("\x1b", self.logged())

    def test_odd_requests_get_the_generic_text_or_nothing_and_break_nothing(self):
        self.start()
        for request in [b"BREW / HTTP/1.0\r\n\r\n", b"not http at all\r\n\r\n"]:
            with self.subTest(request=request):
                raw = self.exchange(request)
                head, _, body = raw.partition(b"\r\n\r\n")
                self.assertIn(int(head.split()[1]), (400, 501))
                self.assertIn(b"Content-Type: text/plain\r\n", head)
                self.assertEqual(body, FAILED_BODY.encode())
                self.assertNotIn(b"Python", raw)
        self.assertEqual(self.exchange(b"", half_close=True), b"")
        for request in [
            b"GET /creds/\xff\xfe HTTP/1.0\r\n\r\n",
            b"GET /health HTTP/1.0\r\nX-Bad: \xff\xfe\r\n\r\n",
            b"GET /health HTTP/1.0\n\n",
        ]:
            with self.subTest(request=request):
                self.assertRegex(self.exchange(request), rb"^HTTP/1\.0 (200|403) ")

    def test_a_client_that_hangs_up_early_costs_one_line_and_no_traceback(self):
        gate = os.path.join(self.root, "gate")
        os.mkfifo(gate)
        self.answers({**credentials(), "gate": gate})
        self.start()
        client = self.connect()
        client.sendall(b"GET /creds/dev HTTP/1.0\r\n\r\n")
        # The open returns once the mint reads the gate; in a thread, to bound it.
        opened = []
        opener = threading.Thread(
            target=lambda: opened.append(os.open(gate, os.O_WRONLY)), daemon=True
        )
        opener.start()
        opener.join(30)
        self.assertTrue(opened, "the mint never read the gate")
        client.close()
        os.close(opened[0])
        self.assertEqual(self.get("/health")[0], 200)
        self.assertEqual(self.logged().count("client connection failed"), 1)
        self.assertNotIn("Traceback", self.logged())


class TestHeadBounds(BrokerCase):
    cap = 8192

    def test_the_head_may_be_as_long_as_the_cap_and_no_longer(self):
        self.start()

        def head(size):
            filler = size - len(b"GET /health HTTP/1.0\r\nX: \r\n\r\n")
            return b"GET /health HTTP/1.0\r\nX: " + b"a" * filler + b"\r\n\r\n"

        self.assertRegex(self.exchange(head(self.cap)), rb"^HTTP/1\.0 200 ")
        many = b"".join(b"X-%d: %s\r\n" % (n, b"a" * 90) for n in range(90))
        for name, request in [
            ("one line, a byte over", head(self.cap + 1)),
            ("many headers together", b"GET /health HTTP/1.0\r\n" + many),
        ]:
            with self.subTest(name):
                self.assertEqual(self.exchange(request), b"")
                self.assertEqual(self.get("/health")[0], 200)
        self.assertEqual(self.logged().count(f"head over {self.cap} bytes"), 2)

    def test_a_client_that_stops_or_trickles_is_cut_off_after_a_total_time(self):
        self.start(settings={"REQUEST_HEAD_SECONDS": 0.3})
        for sent in [b"", b"GET /hea", b"GET /health HTTP/1.0\r\nX: y"]:
            with self.subTest(sent=sent):
                self.assertEqual(self.exchange(sent), b"")
        client = self.connect()
        # A byte every 10 ms never lets a per-read timeout run out. The wait between
        # bytes ends early when the broker hangs up.
        for _ in range(1000):
            try:
                client.sendall(b"a")
            except (BrokenPipeError, ConnectionResetError):
                break
            if select.select([client], [], [], 0.01)[0]:
                break
        else:
            self.fail("the broker let a client trickle for over 10 s")
        self.assertEqual(self.get("/health")[0], 200)
        self.assertIn("head not complete after 0.3s", self.logged())
        self.assertNotIn("Traceback", self.logged())


class TestCache(BrokerCase):
    def tokens(self, lifetime, then, settings=None):
        """Two requests: the first mint lives `lifetime` s, `then` answers the next."""
        self.answers(credentials(lifetime, SessionToken="first"), then)
        self.start(settings={"MIN_REMINT_INTERVAL_SECONDS": 0, **(settings or {})})
        return [self.token(), self.token()], len(self.mints())

    def test_when_the_cache_is_served_and_when_it_is_minted_again(self):
        second = credentials(3600, SessionToken="second")
        boom = failure("boom")
        window = {"REMINT_WINDOW_SECONDS": 100}
        for name, lifetime, then, settings, served, mints in [
            ("fresh", 3600, second, None, ["first", "first"], 1),
            ("just outside the window", 1200, second, None, ["first", "first"], 1),
            ("inside ten minutes", 300, second, None, ["first", "second"], 2),
            ("a smaller window", 300, second, window, ["first", "first"], 1),
            ("a failed remint", 300, boom, None, ["first", "first"], 2),
            ("expired at once", -60, boom, None, [500, 500], 2),
        ]:
            with self.subTest(name):
                Path(self.bin, "calls").unlink(missing_ok=True)
                self.assertEqual(self.tokens(lifetime, then, settings), (served, mints))
                self.stop(self.written()["pid"])

    def test_each_profile_has_its_own_cache(self):
        self.answers(*[credentials(SessionToken=name) for name in ("dev", "prod")])
        self.start("dev", "prod")
        for profile in ("dev", "prod", "dev"):
            self.assertEqual(self.token(profile), profile)
        self.assertEqual(self.mints(), ["dev", "prod"])

    def test_a_failed_mint_is_followed_by_the_next_requests_own(self):
        self.answers(failure("AccessDenied"), credentials(-60), credentials())
        self.start(settings={"MIN_REMINT_INTERVAL_SECONDS": 0})
        self.assertEqual(self.get("/creds/dev"), (500, DENIED_BODY % "dev"))
        # The success in between clears the denial.
        self.assertEqual(self.get("/creds/dev"), (500, OTHER_BODY))
        self.assertEqual(self.token(), "token-value")

    def test_mints_are_throttled_whether_they_failed_or_not(self):
        cases = [
            ("failed", failure("\xff"), [500, 500], OTHER_BODY),
            ("expired", credentials(-60), [500, 500], OTHER_BODY),
            ("inside the window", credentials(300), ["token-value"] * 2, None),
        ]
        for name, reply, served, body in cases:
            with self.subTest(name):
                Path(self.bin, "calls").unlink(missing_ok=True)
                self.answers(reply, credentials(SessionToken="again"))
                pid = self.start()
                self.assertEqual([self.token(), self.token()], served)
                if body:
                    self.assertEqual(self.get("/creds/dev"), (500, body))
                self.assertEqual(self.mints(), ["dev"])
                self.stop(pid)


class TestLog(BrokerCase):
    def test_every_line_has_its_utc_time_and_shows_no_control_bytes(self):
        controls = "".join(map(chr, [*range(9), *range(11, 32), *range(127, 160)]))
        mint = f"<{controls}\tend>".encode().decode("latin-1")
        self.answers(failure(mint))
        self.start()
        self.get("/creds/a\x1b[31m\x07")
        self.get("/creds/dev")
        self.assertIn("/creds/a?[31m?", self.logged())
        self.assertRegex(self.logged(), r"<\?+[?\n]*\?+\tend>")
        self.assertEqual(set(controls) & set(self.logged()), set())
        for line in self.logged().splitlines():
            self.assertRegex(line, r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ")

    def test_a_flood_of_long_requests_is_clipped_and_kept_under_the_cap(self):
        cap = 4096
        self.start(settings={"LOG_MAX_BYTES": cap})
        path = "/" + "x" * 4000
        self.assertEqual(self.get(path)[0], 404)
        self.assertNotIn(path, self.logged())
        self.assertRegex(self.logged(), r"x\.\.\.\(\d+ more\)")
        for n in range(200):
            self.assertEqual(self.get("/nope-%d" % n)[0], 404)
        for name in (self.log, self.log + ".1"):
            self.assertLessEqual(os.path.getsize(name), cap, name)
            self.assertEqual(stat.S_IMODE(os.stat(name).st_mode), 0o600, name)
        self.assertIn("/nope-199 ", self.logged())


if __name__ == "__main__":
    unittest.main()
