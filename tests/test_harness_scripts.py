"""Behaviour of the claude launcher scripts in nix/harnesses/, run for real
under bash.

`yolobox-claude-versions.sh` is the one definition of an installed version; the
build prepends it to the launcher, the keeper and the installer, and so does
`script()` here. Tools whose absence skips the module: GNU find (`-regextype`,
`-printf`) and GNU sort (`-V`).
"""

import getpass
import os
import shutil
import time
import unittest

from shell_harness import REPO, ShellCase, is_gnu, needs_tool

HARNESSES = REPO / "nix" / "harnesses"
VERSIONS = HARNESSES / "yolobox-claude-versions.sh"
LAUNCHER = "claude.sh"
KEEPER = "yolobox-claude-launcher-keep.sh"
INSTALLER = "yolobox-harness-install.sh"

HOUR = 3600


@needs_tool(
    ["find", "sort"], is_gnu("find") and is_gnu("sort"), "needs GNU find and sort"
)
class HarnessCase(ShellCase):
    def setUp(self):
        super().setUp()
        self.versions_dir = self.tmp / "versions"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.tools = self.tmp / "tools"
        self.tools.mkdir()
        self.env.update(
            HOME=str(self.home),
            CLAUDE_VERSIONS_DIR=str(self.versions_dir),
            CLAUDE_VERSIONS_PATH=str(self.tools),
        )

    def script(self, name):
        """The script as the build makes it: the version lister, then `name`."""
        path = self.tmp / name
        path.write_text(VERSIONS.read_text() + (HARNESSES / name).read_text())
        return path

    def list_versions(self):
        path = self.tmp / "list.sh"
        path.write_text(VERSIONS.read_text() + "claude_versions\n")
        return self.run_bash(path)

    def install(self, name, age=HOUR, text='#!/bin/sh\necho "$0 $*"\n', mode=0o755):
        """A file `name` in the versions directory, last written `age` seconds ago."""
        self.versions_dir.mkdir(exist_ok=True)
        path = self.versions_dir / name
        path.write_text(text)
        path.chmod(mode)
        then = time.time() - age
        os.utime(path, (then, then))
        return path

    def broken_find(self):
        self.fake("find", "#!/bin/sh\necho 'find: disk on fire' >&2\nexit 1\n")


class TestInstalledVersions(HarnessCase):
    def test_a_version_is_an_executable_file_so_named_listed_oldest_first(self):
        path = self.tmp / "list.sh"
        path.write_text(VERSIONS.read_text() + "claude_versions\n")
        for name in ("2.1.10", "2.1.9", "2.2.0-beta.1", "10.0.0", "latest"):
            self.install(name)
        self.install("2.1.2", mode=0o644)
        self.install("2.1.3.tmp0f3a")
        (self.versions_dir / "2.1.4").mkdir()
        (self.versions_dir / "nested").mkdir()
        self.install("nested/2.1.5")
        result = self.run_bash(path)
        self.assertExit(result, 0)
        self.assertEqual(
            result.stdout.split(), ["2.1.9", "2.1.10", "2.2.0-beta.1", "10.0.0"]
        )


class TestLauncher(HarnessCase):
    def setUp(self):
        super().setUp()
        self.env["YOLOBOX_AGENT_USER"] = getpass.getuser()

    def test_the_newest_settled_version_runs_with_the_arguments_and_herdr_agent(self):
        self.install("2.1.9", text='#!/bin/sh\necho "old $*"\n')
        self.install(
            "2.1.10",
            text='#!/bin/sh\necho "new $* $HERDR_AGENT [$CLAUDE_VERSIONS_DIR$CLAUDE_VERSIONS_PATH]"\n',
        )
        result = self.run_bash(self.script(LAUNCHER), "--resume", "x")
        self.assertExit(result, 0)
        self.assertEqual(result.stdout, "new --resume x claude []\n")

    def test_a_project_shells_own_find_and_sort_do_not_stop_it(self):
        self.install("2.1.1", text="#!/bin/sh\ncommand -v find\n")
        for tool in ("find", "sort"):
            (self.tools / tool).symlink_to(shutil.which(tool))
            self.fake(tool, "#!/bin/sh\necho 'not GNU' >&2\nexit 1\n")
        result = self.run_bash(self.script(LAUNCHER))
        self.assertExit(result, 0)
        # claude itself keeps the project's.
        self.assertEqual(result.stdout, "%s\n" % (self.bin_dir / "find"))

    def test_a_download_in_flight_runs_only_when_no_settled_version_is_there(self):
        self.install("2.1.1", text="#!/bin/sh\necho settled\n")
        self.install("2.1.2", age=0, text="#!/bin/sh\necho fresh\n")
        self.assertEqual(self.run_bash(self.script(LAUNCHER)).stdout, "settled\n")
        self.versions_dir.joinpath("2.1.1").unlink()
        self.assertEqual(self.run_bash(self.script(LAUNCHER)).stdout, "fresh\n")

    def test_no_install_exits_127_and_says_where_to_look(self):
        for versions in (False, True):
            with self.subTest(directory_exists=versions):
                if versions:
                    self.versions_dir.mkdir()
                result = self.run_bash(self.script(LAUNCHER))
                self.assertExit(result, 127)
                self.assertIn("yolobox-harness-install", result.stderr)

    def test_another_account_is_refused(self):
        self.install("2.1.1")
        result = self.run_bash(
            self.script(LAUNCHER),
            env={"YOLOBOX_AGENT_USER": "not-" + getpass.getuser()},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("run it as not-", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_a_version_list_that_fails_is_not_read_as_no_install(self):
        self.install("2.1.1")
        self.broken_find()
        result = self.run_bash(self.script(LAUNCHER))
        self.assertNotIn(result.returncode, (0, 127))
        self.assertIn("disk on fire", result.stderr)


class TestKeeper(HarnessCase):
    def setUp(self):
        super().setUp()
        self.launcher = self.tmp / "launcher"
        self.launcher.write_text("#!/bin/sh\n")
        self.link = self.home / ".local" / "bin" / "claude"
        self.env.update(
            CLAUDE_LAUNCHER=str(self.launcher), CLAUDE_LAUNCHER_LINK=str(self.link)
        )

    def kept(self):
        if not self.versions_dir.exists():
            return []
        return sorted(path.name for path in self.versions_dir.iterdir())

    def test_the_launcher_link_is_made_replaced_and_left_alone_when_right(self):
        result = self.run_bash(self.script(KEEPER))
        self.assertExit(result, 0)
        self.assertEqual(self.link.resolve(), self.launcher)
        self.assertIn("relinked", result.stdout)
        self.link.unlink()
        self.link.symlink_to("/nonexistent")
        self.assertEqual(self.run_bash(self.script(KEEPER)).returncode, 0)
        self.assertEqual(os.readlink(self.link), str(self.launcher))
        self.assertEqual(self.run_bash(self.script(KEEPER)).stdout, "")

    def test_only_settled_versions_beyond_the_newest_two_are_pruned(self):
        for versions, kept in (
            (
                [("2.1.1", HOUR), ("2.1.2", HOUR), ("2.1.3", HOUR), ("2.1.10", HOUR)],
                ["2.1.10", "2.1.3"],
            ),
            ([("2.1.1", HOUR), ("2.1.2", HOUR)], ["2.1.1", "2.1.2"]),
            ([("2.1.1", HOUR)], ["2.1.1"]),
            (
                [("2.1.1", HOUR), ("2.1.2", 0), ("2.1.3", 0), ("2.1.4", 0)],
                ["2.1.2", "2.1.3", "2.1.4"],
            ),
        ):
            with self.subTest(kept=kept):
                shutil.rmtree(self.versions_dir, ignore_errors=True)
                for name, age in versions:
                    self.install(name, age=age)
                result = self.run_bash(self.script(KEEPER))
                self.assertExit(result, 0)
                self.assertEqual(self.kept(), kept)

    def test_a_version_list_that_fails_prunes_nothing_and_says_so(self):
        for name in ("2.1.1", "2.1.2", "2.1.3"):
            self.install(name)
        self.broken_find()
        result = self.run_bash(self.script(KEEPER))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("disk on fire", result.stderr)
        self.assertEqual(self.kept(), ["2.1.1", "2.1.2", "2.1.3"])


class TestInstaller(HarnessCase):
    """Phases: claude, pi, herdr's pi integration, then each tool's --version."""

    def setUp(self):
        super().setUp()
        self.calls = self.tmp / "calls"
        self.calls.touch()
        self.env["FAKE_CALLS"] = str(self.calls)
        for name in ("claude", "pi", "node", "yolobox-claude-launcher-keep"):
            self.fake(name, '#!/bin/sh\necho "%s $*" >> "$FAKE_CALLS"\n' % name)
        self.fake("curl", '#!/bin/sh\necho "curl $*" >> "$FAKE_CALLS"\necho true\n')
        self.herdr(0, "pi: current")
        self.pi = self.home / ".pi" / "agent" / "bin" / "pi"
        self.pi.parent.mkdir(parents=True)
        self.pi.write_text("#!/bin/sh\n")
        self.pi.chmod(0o755)
        self.install("2.1.1")

    def herdr(self, status_rc, status_out, status_err=""):
        self.fake(
            "herdr",
            "#!/bin/sh\n"
            'echo "herdr $*" >> "$FAKE_CALLS"\n'
            'case "$1 $2" in\n'
            "  'integration status') echo '%s'; echo '%s' >&2; exit %d ;;\n"
            "esac\n" % (status_out, status_err, status_rc),
        )

    def called(self, prefix):
        return [c for c in self.lines(self.calls) if c.startswith(prefix)]

    def run_installer(self, code=0):
        result = self.run_bash(self.script(INSTALLER))
        self.assertExit(result, code)
        return result

    def test_claude_is_downloaded_only_when_none_is_installed_and_pi_is_linked(self):
        self.run_installer()
        self.assertEqual(self.called("curl"), [])
        self.assertEqual(len(self.called("yolobox-claude-launcher-keep")), 1)
        link = self.home / ".local" / "bin" / "pi"
        self.assertEqual(os.readlink(link), str(self.pi))
        for path in self.versions_dir.iterdir():
            path.unlink()
        self.run_installer()
        self.assertEqual(len(self.called("curl")), 1)

    def test_a_version_list_that_fails_downloads_nothing_and_fails_the_unit(self):
        self.broken_find()
        result = self.run_installer(code=1)
        self.assertIn("phase 'claude' failed", result.stderr)
        self.assertEqual(self.called("curl"), [])

    def test_herdr_integration_is_installed_only_when_its_probe_is_not_current(self):
        for status_rc, status_out, status_err, installs in (
            (0, "pi: current", "", False),
            (0, "pi: missing", "", True),
            (1, "", "herdr: config is broken", True),
        ):
            with self.subTest(status_out=status_out):
                self.herdr(status_rc, status_out, status_err)
                self.calls.write_text("")
                result = self.run_installer()
                self.assertIn(status_err, result.stderr)
                installed = bool(self.called("herdr integration install"))
                self.assertEqual(installed, installs)

    def test_a_failing_phase_does_not_stop_the_others_and_fails_the_unit(self):
        self.fake("claude", "#!/bin/sh\nexit 3\n")
        result = self.run_installer(code=1)
        self.assertIn("claude --version", result.stderr)
        self.assertEqual(self.called("pi"), ["pi --version"])


if __name__ == "__main__":
    unittest.main()
