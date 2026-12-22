"""yo's sessions (ssh, enter, code, zed), the terminal they need and the output a
guest session prints.

Each test enters yo through World.run on a box that is up. A session that yo
execs is read through the command the world recorded; the directory it enters is
the word after `cd` in its remote command.
"""

import contextlib
import os
import selectors
import shlex
import shutil
import sys
import tempfile
import unittest
from unittest import mock

# Every test module loads the home guard in shell_harness.
import shell_harness
from test_contract_ssh import reach_box, stopped_box, up_box
from world import BOX, World

# How long one select of yo really waits while the guest command starts and hangs.
REAL_SELECT_SECONDS = 0.01


def entered(result):
    """The guest directory of an exec'd session: the word after `cd`."""
    words = shlex.split(result.execed[-1])
    if words[:1] != ["cd"]:
        raise AssertionError("the session does not cd first: %r" % (result,))
    return words[1]


@contextlib.contextmanager
def select_on_the_clock(world):
    """selectors' select, as yo calls it with a timeout t. It first waits, in short
    real steps, until the fake has taken the hung call, so the command really runs.
    Then, when nothing is ready, the world's clock advances by t: yo's deadline
    passes as if the command had hung, and no test waits on the wall clock.
    """
    real_select = selectors.DefaultSelector.select

    def select(self, timeout=None):
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if timeout is None or not caller.startswith("yolobox_cli"):
            return real_select(self, timeout)
        ready = real_select(self, REAL_SELECT_SECONDS)
        while not ready and world.state["hangs"]:
            ready = real_select(self, REAL_SELECT_SECONDS)
        if not ready:
            world.clock.offset += timeout
        return ready

    with mock.patch.object(selectors.DefaultSelector, "select", select):
        yield


class SessionCase(unittest.TestCase):
    """A box that is up, with repos in the guest and a host cwd at proj."""

    def setUp(self):
        self.world = World("darwin").__enter__()
        self.addCleanup(self.world.__exit__, None, None, None)
        self.addCleanup(os.chdir, os.getcwd())
        up_box(self.world)
        self.home = os.path.realpath(self.world.home)
        guest = self.world.state["guest_home"]
        for repo in ("proj", "proj-two", "my project", "two\nlines", "projx\x07"):
            os.makedirs(os.path.join(guest, repo, ".git"))
        os.makedirs(os.path.join(guest, "proj", "sub"))
        os.makedirs(os.path.join(self.home, "proj", "sub", "missing"))
        os.chdir(os.path.join(self.home, "proj"))

    def enter(self, *args):
        return self.world.run("enter", *args, tty=True)


class Sessions(SessionCase):
    def test_ssh_execs_into_the_box_with_or_without_a_command(self):
        shell = self.world.run("ssh")
        self.assertIn("lima-" + BOX, shell.execed)
        self.assertNotIn("User=agent", shell.execed)
        command = self.world.run("ssh", "echo", "hi")
        self.assertEqual(command.execed[-2:], ["echo", "hi"])

    def test_enter_lands_in_the_guest_twin_of_the_current_directory(self):
        outside = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        missing = os.path.join(self.home, "proj", "sub", "missing")
        for cwd, twin in (
            (os.getcwd(), "/home/agent/proj"),
            (missing, "/home/agent/proj/sub"),
            (outside, "/home/agent"),
        ):
            with self.subTest(cwd=cwd):
                os.chdir(cwd)
                self.assertEqual(entered(self.enter()), twin)

    def test_enter_with_a_project_name_picks_it_through_fzf(self):
        for answer, name, project in (
            ("proj-two", "proj", "proj-two"),
            (None, "my", "my project"),
            (None, "my project", "my project"),
        ):
            with self.subTest(name=name):
                self.world.fzf(answer)
                result = self.enter(name)
                self.assertEqual(entered(result), "/home/agent/" + project)

    def test_a_project_name_with_a_control_byte_reaches_the_terminal_without_it(self):
        self.world.fzf("proj")
        result = self.enter("proj")
        self.assertNotIn("\x07", " ".join(result.execed))

    def test_a_project_that_cannot_be_picked_refuses_the_session(self):
        for answer, name, code, fact in (
            ("cancel", "proj", 130, ""),
            (None, "nowhere", 1, "nowhere"),
            (None, "lines", 1, "newline"),
        ):
            with self.subTest(name=name):
                self.world.fzf(answer)
                result = self.enter(name)
                self.assertEqual((result.code, result.execed), (code, None), result)
                self.assertIn(fact, result.err)

    def test_enter_runs_as_the_agent_and_never_falls_back_to_the_operator(self):
        self.assertIn("User=agent", self.enter().execed)
        self.world.box(agent_login=False)
        refused = self.enter()
        self.assertNotEqual(refused.code, 0, refused)
        self.assertIsNone(refused.execed)
        self.assertIn("agent", refused.err)

    def test_code_and_zed_open_the_project_given_or_the_current_directory(self):
        reach_box(self.world)
        for editor in ("code", "zed"):
            for project in ("proj-two", "proj"):
                with self.subTest(editor=editor, project=project):
                    named = [project] if project != "proj" else []
                    result = self.world.run(editor, *named, tty=True)
                    self.assertIn("/home/agent/" + project, " ".join(result.execed))
        self.world.remove_tool("code")
        missing = self.world.run("code", "proj", tty=True)
        self.assertNotEqual(missing.code, 0, missing)
        self.assertIn("not found", missing.err)


class GuestOutput(SessionCase):
    def copy_with_guest_saying(self, code, err, out=""):
        self.world.fail("ssh", "-print0", code, err, out=out)
        return self.world.run("cp", ":~/proj", os.path.join(self.home, "dst"))

    def test_a_guest_line_cannot_look_like_yos_own_or_send_control_characters(self):
        result = self.copy_with_guest_saying(
            1, "find: boom\u202e\nyo: FAIL: forged\n\x1b[2J\x07\n"
        )
        said = result.out + result.err
        lines = said.splitlines()
        self.assertFalse(any(line.startswith("yo: FAIL") for line in lines), said)
        for raw in ("\x1b", "\x07", "\u202e"):
            self.assertNotIn(raw, said)
        self.assertTrue(
            any(line.startswith("  | ") and "forged" in line for line in lines), said
        )

    def test_output_above_one_mebibyte_ends_the_session_with_an_error(self):
        result = self.copy_with_guest_saying(0, "", out="x" * ((1 << 20) + 1))
        self.assertNotEqual(result.code, 0, result)
        self.assertRegex(result.err, r"1048576|1 ?MiB")


class BeforeTheBoxAnswers(unittest.TestCase):
    def test_enter_without_terminals_is_refused_before_the_box_is_asked(self):
        with World("darwin") as world:
            stopped_box(world)
            result = world.run("enter")
            self.assertEqual(result.code, 1, result)
            self.assertIn("not a terminal", result.err)
            self.assertNotIn("'ssh'", world.argv_log())

    def test_a_guest_command_that_never_ends_is_killed_at_its_timeout(self):
        # The hook asks the box for its version stamp first, and that probe hangs,
        # as a paused box's ssh does. The stamp's path is in its argv.
        with World("darwin") as world:
            stopped_box(world)
            world.hang("ssh", shell_harness.FACTS["version_stamp"])
            with select_on_the_clock(world):
                result = world.run("_ensure-forwards", BOX)
            self.assertNotEqual(result.code, 0, result)
            self.assertIn("did not answer within", result.err)


if __name__ == "__main__":
    unittest.main()
