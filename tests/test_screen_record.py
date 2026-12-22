"""Behaviour of nix/display/yolobox-screen-record.sh, run for real under bash,
with a fake `ffmpeg` and a fake systemd (`systemd-run`, `systemctl`,
`systemd-notify`) ahead on PATH (see ShellCase).

The fake systemd runs the unit's command under a supervisor process and keeps
the unit as a JSON file: Type=notify readiness, KillSignal, SuccessExitStatus
and the unload of a unit that stopped cleanly. The supervisor holds the write
end of `<unit>.alive`, so a reader sees EOF when the unit's process is done.
"""

import os
import select
import sys
import unittest
from pathlib import Path

from shell_harness import REPO, ShellCase

SCRIPT = REPO / "nix" / "display" / "yolobox-screen-record.sh"
UNIT = "yolobox-screen-record.service"

FAKE_SYSTEMD = """#!%s
import json, os, signal, subprocess, sys, threading
units = os.environ["FAKE_UNITS"]
tool = os.path.basename(sys.argv[0])

def path(unit, suffix):
    return os.path.join(units, unit.replace(".service", "") + suffix)

def load(unit):
    try:
        with open(path(unit, ".json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"SubState": "dead", "ActiveState": "inactive", "Result": "success",
                "ExecMainStatus": "0", "Description": unit}

def save(unit, state):
    with open(path(unit, ".tmp"), "w") as f:
        json.dump(state, f)
    os.replace(path(unit, ".tmp"), path(unit, ".json"))

def ended(state, sub, result, status):
    state.update(SubState=sub, Result=result, ExecMainStatus=str(status),
                 ActiveState="failed" if sub == "failed" else "active")
    return state

def supervise(unit, report, options, command):
    alive = os.open(path(unit, ".alive"), os.O_RDWR)
    events, events_w = os.pipe()
    notify = path(unit, ".notify")
    if not os.path.exists(notify):
        os.mkfifo(notify)
    notified = os.open(notify, os.O_RDWR)
    with open(options["StandardError"][len("append:"):], "a") as log:
        child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=log,
                                 env=dict(os.environ, NOTIFY_FIFO=notify),
                                 start_new_session=True)
    threading.Thread(target=lambda: (child.wait(), os.write(events_w, b"x")),
                     daemon=True).start()
    state = {"Description": options["Description"], "pid": child.pid,
             "KillSignal": options.get("KillSignal", "SIGTERM")}
    import select
    ready = select.select([notified, events], [], [])[0]
    if notified in ready:
        os.read(notified, 64)
        save(unit, dict(state, SubState="running", ActiveState="active",
                        Result="success", ExecMainStatus="0"))
        os.write(report, b"0")
        os.close(report)
    child.wait()
    code = child.returncode
    status = abs(code)
    good = str(code) in ("0", options.get("SuccessExitStatus"))
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if notified not in ready:
        save(unit, ended(state, "failed", "protocol", status))
        os.write(report, b"1")
    elif os.path.exists(path(unit, ".timeout")):
        save(unit, ended(state, "failed", "timeout", status))
    elif not good:
        save(unit, ended(state, "failed", "exit-code", status))
    elif os.path.exists(path(unit, ".stopping")):
        os.remove(path(unit, ".json"))
    else:
        save(unit, ended(state, "exited", "success", status))

def run(args):
    options, env = {}, dict(os.environ)
    while args[0] != "--":
        arg = args.pop(0)
        if arg == "-p":
            key, _, value = args.pop(0).partition("=")
            options[key] = value
        elif arg.startswith("--setenv="):
            key, _, value = arg[len("--setenv="):].partition("=")
            env[key] = value
        elif arg.startswith("--unit="):
            unit = arg[len("--unit="):] + ".service"
        elif arg.startswith("--description="):
            options["Description"] = arg[len("--description="):]
    if os.path.exists(path(unit, ".json")):
        sys.exit("Failed to start transient service unit: Unit %%s already exists." %% unit)
    for suffix in (".stopping", ".timeout", ".alive"):
        if os.path.exists(path(unit, suffix)):
            os.remove(path(unit, suffix))
    os.mkfifo(path(unit, ".alive"))
    report, report_w = os.pipe()
    if os.fork() == 0:
        os.setsid()
        os.close(report)
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.environ.update(env)
        supervise(unit, report_w, options, args[1:])
        os._exit(0)
    os.close(report_w)
    sys.exit(int(os.read(report, 1) or b"1"))

def stop(unit):
    state = load(unit)
    if state["SubState"] == "dead":
        print("Failed to stop %%s: Unit %%s not loaded." %% (unit, unit), file=sys.stderr)
        sys.exit(5)
    if state["SubState"] == "exited":
        os.remove(path(unit, ".json"))
    if state["SubState"] != "running":
        return
    alive = os.open(path(unit, ".alive"), os.O_RDONLY | os.O_NONBLOCK)
    open(path(unit, ".stopping"), "w").close()
    number = getattr(signal, state["KillSignal"])
    if os.environ.get("FAKE_STOP_TIMES_OUT"):
        open(path(unit, ".timeout"), "w").close()
        number = signal.SIGKILL
    os.kill(state["pid"], number)
    import select
    select.select([alive], [], [])

if tool == "systemd-run":
    run(sys.argv[1:])
elif tool == "systemd-notify":
    with open(os.environ["NOTIFY_FIFO"], "w") as f:
        f.write("READY=1")
else:
    verb = sys.argv[2]
    if verb == "show":
        key = sys.argv[sys.argv.index("-p") + 1]
        stale = os.environ.get("FAKE_STALE_SHOW")
        if stale and key == "SubState" and not os.path.exists(stale):
            open(stale, "w").close()
            print("dead")
        else:
            print(load(sys.argv[-1])[key])
    elif verb == "stop":
        stop(sys.argv[-1])
    elif verb == "reset-failed":
        os.remove(path(sys.argv[-1], ".json"))
""" % (sys.executable,)

# $FAKE_FFMPEG is `record`, `fail`, `noisy` (records, logs an error), `crash`
# or `quit` (records, then exits 3 or 255 once a line arrives on
# $FAKE_FFMPEG_CONTROL).
FAKE_FFMPEG = """#!%s
import os, signal, sys
signal.signal(signal.SIGINT, lambda *_: sys.exit(255))
mode = os.environ["FAKE_FFMPEG"]
if mode == "fail":
    sys.exit("boom: cannot open display")
url = sys.argv[sys.argv.index("-progress") + 1]
os.write(int(url[len("pipe:"):]), b"frame=0\\nprogress=continue\\n")
if mode == "noisy":
    print("x11grab: lost the display", file=sys.stderr, flush=True)
if mode in ("crash", "quit"):
    with open(os.environ["FAKE_FFMPEG_CONTROL"]) as control:
        control.readline()
    sys.exit(3 if mode == "crash" else 255)
signal.pause()
""" % (sys.executable,)


class TestScreenRecord(ShellCase):
    timeout = 30

    def setUp(self):
        super().setUp()
        self.artifacts = self.tmp / "artifacts"
        self.control = self.tmp / "control"
        self.units = self.tmp / "units"
        self.units.mkdir()
        for tool in ("systemd-run", "systemctl", "systemd-notify"):
            self.fake(tool, FAKE_SYSTEMD)
        self.fake("ffmpeg", FAKE_FFMPEG)
        self.fake("date", "#!/bin/sh\necho 20260101-000000\n")
        self.env.update(
            HOME=str(self.tmp / "home"),
            YOLOBOX_ARTIFACTS=str(self.artifacts),
            DISPLAY=":0",
            FAKE_FFMPEG="record",
            FAKE_FFMPEG_CONTROL=str(self.control),
            FAKE_UNITS=str(self.units),
        )
        self.addCleanup(self.run_script, "stop")

    def run_script(self, *args):
        return self.run_bash(SCRIPT, *args)

    def start(self):
        started = self.run_script("start")
        self.assertExit(started, 0)
        return started

    def end_on_its_own(self):
        """Releases a `crash` or `quit` ffmpeg and waits for the unit to be done."""
        alive = os.open(
            self.units / "yolobox-screen-record.alive", os.O_RDONLY | os.O_NONBLOCK
        )
        self.addCleanup(os.close, alive)
        with open(self.control, "w") as control:
            control.write("die\n")
        self.assertTrue(select.select([alive], [], [], self.timeout)[0])

    def stop_fails(self, started, *says):
        """`stop` fails saying `says`, and still prints the file `start` named."""
        stopped = self.run_script("stop")
        self.assertEqual((stopped.returncode, stopped.stdout), (1, started.stdout))
        for said in says:
            self.assertIn(said, stopped.stderr)

    def test_stop_ends_the_one_recording_and_a_second_start_leaves_it(self):
        started = self.start()
        self.assertEqual(Path(started.stdout.strip()).parent, self.artifacts)
        # The second time `systemctl` answers stale once: the loser of a race for
        # the unit must leave the winner recording.
        for stale in ("", str(self.tmp / "stale")):
            with self.subTest(stale=bool(stale)):
                self.env["FAKE_STALE_SHOW"] = stale
                again = self.run_script("start")
                self.assertEqual((again.returncode, again.stdout), (1, ""))
                self.assertIn("already recording", again.stderr)
        stopped = self.run_script("stop")
        self.assertEqual((stopped.returncode, stopped.stderr), (0, ""))
        self.assertEqual(stopped.stdout, started.stdout)
        self.start()

    def test_stop_fails_when_ffmpeg_logged_an_error(self):
        self.env["FAKE_FFMPEG"] = "noisy"
        self.stop_fails(self.start(), "x11grab: lost the display")

    def test_stop_that_times_out_says_the_recording_may_be_incomplete(self):
        started = self.start()
        self.env["FAKE_STOP_TIMES_OUT"] = "1"
        self.stop_fails(started, "timeout")

    def test_stop_reports_a_recording_that_ended_on_its_own(self):
        os.mkfifo(self.control)
        for mode, said in (("crash", "status 3"), ("quit", "already ended")):
            with self.subTest(mode=mode):
                self.env["FAKE_FFMPEG"] = mode
                started = self.start()
                self.end_on_its_own()
                self.stop_fails(started, "already ended", said)
                self.assertIn("not recording", self.run_script("stop").stderr)

    def test_an_ffmpeg_that_fails_before_it_records_is_reported_with_its_log(self):
        self.env["FAKE_FFMPEG"] = "fail"
        started = self.run_script("start")
        self.assertEqual((started.returncode, started.stdout), (1, ""))
        self.assertIn("status 1", started.stderr)
        self.assertIn("boom: cannot open display", started.stderr)
        self.env["FAKE_FFMPEG"] = "record"
        self.start()

    def test_start_refuses_an_artifacts_directory_it_cannot_write_to(self):
        self.artifacts.mkdir()
        self.artifacts.chmod(0o555)
        self.addCleanup(self.artifacts.chmod, 0o755)
        started = self.run_script("start")
        self.assertEqual((started.returncode, started.stdout), (1, ""))
        self.assertIn(str(self.artifacts), started.stderr)

    def test_a_relative_artifacts_directory_is_the_callers(self):
        self.env["YOLOBOX_ARTIFACTS"] = os.path.relpath(self.artifacts)
        out = Path(self.start().stdout.strip())
        self.assertTrue(out.is_absolute(), out)
        self.assertEqual(out.parent.resolve(), self.artifacts.resolve())

    def test_a_user_manager_out_of_reach_is_the_error_shown(self):
        for tool in ("systemctl", "systemd-run"):
            self.fake(tool, "#!/bin/sh\necho 'no medium found' >&2\nexit 1\n")
        for command in ("start", "stop"):
            with self.subTest(command):
                result = self.run_script(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no medium found", result.stderr)
                self.assertNotIn("recording", result.stdout + result.stderr)

    def test_a_name_that_is_taken_is_never_overwritten(self):
        # `date` always says 20260101-000000: a taken name is a video, or a log
        # whose video is gone.
        self.artifacts.mkdir()
        (self.artifacts / "screen-20260101-000000.mp4").write_text("")
        (self.artifacts / "screen-20260101-000000-2.log").write_text("")
        self.assertEqual(
            Path(self.start().stdout.strip()),
            self.artifacts / "screen-20260101-000000-3.mp4",
        )

    def test_a_bad_command_line_or_a_stop_with_no_recording_is_refused(self):
        for args, said in (
            ((), "usage"),
            (("pause",), "usage"),
            (("stop",), "not recording"),
        ):
            with self.subTest(args=args):
                result = self.run_script(*args)
                self.assertExit(result, 1)
                self.assertIn(said, result.stderr)


if __name__ == "__main__":
    unittest.main()
