"""Behaviour of nix/guest/yolobox-guest.sh, run for real under bash.

ShellCase puts fake tools first on PATH; the facts file is facts.json as the
box renders it. `gc-user --deep` needs GNU find's -printf (CI, the guest); the
rebuild lock needs flock.
"""

import fcntl
import ipaddress
import subprocess
import urllib.parse

from shell_harness import FACTS, REPO, ShellCase, facts_sh, is_gnu, needs_tool

GUEST_SCRIPT = REPO / "nix" / "guest" / "yolobox-guest.sh"
BROKER_SOCK = FACTS["agent_aws_broker_sock"]
UNITS = (
    "yolobox-egress",
    "yolobox-op-agent.socket",
    "yolobox-aws-broker.socket",
)

FAKE_CURL = """#!/bin/sh
printf '%s\\n' "$@" > "$FAKE_CURL_ARGV"
printf '%s' "${FAKE_CURL_ERR:-}" >&2
printf '%s' "$FAKE_CURL_OUT"
exit "$FAKE_CURL_RC"
"""
# Prints $FAKE_<TOOL>_OUT and exits with $FAKE_<TOOL>_RC.
FAKE_ANSWERS = '#!/bin/sh\nprintf "%%s" "$%s_OUT"\nexit "$%s_RC"\n'
FAKE_SUDO = """#!/bin/sh
printf '%s\\0' "$@" > "$FAKE_SUDO_ARGV"
exit "$FAKE_SUDO_RC"
"""


class GuestScript(ShellCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fake("curl", FAKE_CURL)
        self.curl_argv = self.tmp / "curl-argv"
        self.sudo_argv = self.tmp / "sudo-argv"
        self.facts = self.tmp / "facts.sh"
        self.fact_overrides = {}
        self.write_facts()
        self.env.update(
            HOME=str(self.home),
            YOLOBOX_FACTS=str(self.facts),
            FAKE_CURL_ARGV=str(self.curl_argv),
            FAKE_CURL_OUT="",
            FAKE_CURL_RC="0",
            FAKE_SUDO_ARGV=str(self.sudo_argv),
        )

    def write_facts(self, **overrides):
        self.fact_overrides.update(overrides)
        self.facts.write_text(facts_sh(**self.fact_overrides))

    def run_script(self, *args, **env):
        return self.run_bash(GUEST_SCRIPT, *args, env=env)


class TestAwsCreds(GuestScript):
    def test_a_profile_name_that_is_not_a_plain_name_is_refused_before_curl_runs(self):
        for profile in ("", "-x", "../x", "a b", ".hidden", "a/b", "a?b", "dev\n"):
            with self.subTest(profile=profile):
                self.assertExit(self.run_script("aws-creds", profile), 2)
                self.assertFalse(self.curl_argv.exists())

    def test_success_prints_only_the_body_and_asks_the_broker_for_the_profile(self):
        body = '{"Version": 1}'
        result = self.run_script("aws-creds", "my-prof.1_x", FAKE_CURL_OUT=body)
        self.assertExit(result, 0)
        self.assertEqual((result.stdout, result.stderr), (body + "\n", ""))
        argv = self.curl_argv.read_text().split("\n")
        self.assertIn("http://broker/creds/my-prof.1_x", argv)
        self.assertIn(BROKER_SOCK, argv)

    def test_a_curl_failure_says_to_run_yo_up_or_passes_the_broker_words_on(self):
        # 7: no socket unit; 52 and 56: systemd accepted and nothing answered.
        for rc in ("7", "52", "56"):
            with self.subTest(curl_exit=rc):
                result = self.run_script("aws-creds", "dev", FAKE_CURL_RC=rc)
                self.assertExit(result, 1)
                self.assertIn("run `yo up`", result.stderr)
        result = self.run_script(
            "aws-creds", "dev", FAKE_CURL_RC="22", FAKE_CURL_OUT="SSO expired"
        )
        self.assertExit(result, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("SSO expired", result.stderr)
        self.assertNotIn("run `yo up`", result.stderr)


class TestLandingDir(GuestScript):
    def test_the_landing_place_is_the_deepest_existing_ancestor_or_root(self):
        # With nothing under the path the answer is `/`, never the home.
        existing = self.tmp / "a b"
        existing.mkdir()
        for path, landing in (
            (existing, existing),
            (existing / "nonexistent" / "deep", existing),
            ("/yolobox-test-no-such-root/deep", "/"),
        ):
            with self.subTest(path=str(path)):
                result = self.run_script("landing-dir", str(path))
                self.assertExit(result, 0)
                self.assertEqual(result.stdout, "%s\n" % landing)


# Each fake appends "<name> <cwd> <argv>" to $FAKE_LOG.
FAKE_LOGGED = """#!/bin/sh
echo "$(basename "$0") $(pwd) $*" >> "$FAKE_LOG"
"""
TOOLS = ("podman", "npm", "go", "cargo", "make", "devbox")


class TestUsage(GuestScript):
    def test_a_command_line_it_does_not_take_is_exit_2_and_nothing_runs(self):
        for tool in TOOLS:
            self.fake(tool, FAKE_LOGGED)
        self.fake("sudo", FAKE_SUDO)
        log = self.tmp / "log"
        for argv, said in (
            (("projects", "extra"), "usage: projects"),
            (("landing-dir",), "usage: landing-dir"),
            (("landing-dir", "/", "extra"), "usage: landing-dir"),
            (("landing-dir", "relative"), "must be absolute"),
            (("aws-creds",), "usage: aws-creds"),
            (("aws-creds", "p", "extra"), "usage: aws-creds"),
            (("aws-check", "extra"), "usage: aws-check"),
            (("status", "extra"), "usage: status"),
            (("rebuild",), "usage: rebuild"),
            (("rebuild", "test"), "usage: rebuild"),
            (("rebuild", "--rollback"), "usage: rebuild"),
            (("rebuild", ""), "usage: rebuild"),
            (("rebuild", "switch", "extra"), "usage: rebuild"),
            (("gc-user", "--bogus"), "unknown option"),
            (("gc-machine", "--deep"), "unknown option"),
        ):
            with self.subTest(argv=argv):
                result = self.run_script(*argv, FAKE_LOG=str(log))
                self.assertExit(result, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn(said, result.stderr)
                for ran in (self.curl_argv, self.sudo_argv, log):
                    self.assertFalse(ran.exists(), ran)

    def test_an_unknown_subcommand_exits_64_with_the_marker_yo_looks_for(self):
        result = self.run_script("bogus")
        self.assertExit(result, 64)
        self.assertIn("unknown subcommand 'bogus'", result.stderr)


FAKE_AWS = """#!/bin/sh
cat > /dev/null
echo "arn:aws:sts::1:assumed-role/r/$AWS_PROFILE"
"""


class TestAwsCheck(GuestScript):
    def setUp(self):
        super().setUp()
        self.fake("aws", FAKE_AWS)

    def test_every_profile_is_checked_even_when_aws_reads_stdin(self):
        config = self.tmp / "config"
        config.write_text("[profile a]\nregion = x\n[default]\n[profile b]\n")
        result = self.run_script("aws-check", AWS_CONFIG_FILE=str(config))
        self.assertExit(result, 0)
        names = [line.split()[1] for line in result.stdout.splitlines()]
        self.assertEqual(names, ["a", "default", "b"])

    def test_a_config_that_is_unset_missing_or_has_no_profile_fails(self):
        profileless = self.tmp / "profileless"
        profileless.write_text("[sso-session s]\nsso_region = x\n")
        for env, needle in (
            ({}, "not set"),
            ({"AWS_CONFIG_FILE": str(self.tmp / "missing")}, "does not exist"),
            ({"AWS_CONFIG_FILE": str(profileless)}, "no profile sections"),
        ):
            with self.subTest(env=env):
                result = self.run_script("aws-check", **env)
                self.assertExit(result, 1)
                self.assertIn(needle, result.stderr)


@needs_tool("find", is_gnu("find"), "gc-user needs GNU find's -printf")
class TestGcUser(GuestScript):
    def setUp(self):
        super().setUp()
        for name in TOOLS:
            self.fake(name, FAKE_LOGGED)
        self.log = self.tmp / "log"
        self.env.update(FAKE_LOG=str(self.log))

    def new_home(self, name):
        """A fresh $HOME, so one subtest's projects cannot change another's run."""
        self.home = self.tmp / name
        self.home.mkdir()
        self.env["HOME"] = str(self.home)

    def git(self, root, *args):
        identity = ("user.name=t", "user.email=t@t", "commit.gpgsign=false")
        options = [word for setting in identity for word in ("-c", setting)]
        subprocess.run(["git", "-C", str(root), *options, *args], check=True)

    def project(self, name, files, ignore=""):
        """A git repo under $HOME holding `files` (path -> content)."""
        root = self.home / name
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        if ignore:
            files = dict(files, **{".gitignore": ignore})
        for rel, content in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(content)
        return root

    def apply(self):
        return self.run_script("gc-user", "--apply", "--deep")

    def module_cache(self, gopath):
        """A module cache the way go writes it: read-only all the way down."""
        root = self.home / gopath
        download = root / "pkg" / "mod" / "cache" / "download"
        download.mkdir(parents=True)
        (download / "sum.db").write_text("x")
        (download / "sum.db").chmod(0o444)
        for directory in (download, download.parent, download.parent.parent):
            directory.chmod(0o555)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(root)], check=False)
        return root / "pkg" / "mod"

    def test_gos_module_cache_goes_unless_a_repo_holds_it_and_does_not_ignore_it(self):
        # A vendored pkg/mod is the project's: deleting it dirties the checkout and
        # every later push is refused.
        for name, repo_ignore, rc in (
            ("no-repo", None, 0),
            ("ignored", "pkg/\n", 0),
            ("vendored", "", 1),
        ):
            with self.subTest(name=name):
                self.new_home(name)
                if repo_ignore is not None:
                    self.project("go", {}, ignore=repo_ignore)
                cache = self.module_cache("go")
                result = self.run_script("gc-user", "--apply")
                self.assertExit(result, rc)
                self.assertEqual(cache.exists(), bool(rc))
                if rc:
                    self.assertIn("FAIL: kept %s" % cache, result.stderr)

    def test_a_pkg_mod_without_a_download_cache_is_not_a_go_cache(self):
        stray = self.home / "go" / "pkg" / "mod"
        stray.mkdir(parents=True)
        self.assertExit(self.run_script("gc-user", "--apply"), 0)
        self.assertTrue(stray.exists())

    def test_a_cache_reached_through_a_symlink_is_kept_and_said(self):
        elsewhere = self.tmp / "elsewhere"
        (elsewhere / "uv").mkdir(parents=True)
        (elsewhere / "uv" / "x").write_text("x")
        (self.home / ".cache").symlink_to(elsewhere)
        self.module_cache("real")
        (self.home / "go").symlink_to(self.home / "real")
        result = self.run_script("gc-user", "--apply")
        self.assertExit(result, 0)
        self.assertTrue((elsewhere / "uv" / "x").exists())
        self.assertTrue((self.home / "real" / "pkg" / "mod").exists())
        self.assertIn("reached through a symlink", result.stdout)

    def test_ignored_build_output_beside_its_manifest_goes_and_no_build_tool_runs(
        self,
    ):
        # uv writes `*` into .venv/.gitignore and nothing into the project's.
        root = self.project(
            "my proj",
            {
                "package.json": "{}",
                "pyproject.toml": "",
                "Cargo.toml": "",
                "Makefile": "clean:\n\trm -rf out\n",
                "go.mod": "module p\n",
                "devbox.json": "{}",
                "node_modules/a": "x",
                ".next/c": "x",
                "target/x": "bin",
                ".venv/.gitignore": "*\n",
                ".venv/bin/python": "x",
                "src/app": "keep",
            },
            ignore="node_modules\n.next\ntarget\n",
        )
        self.assertExit(self.apply(), 0)
        for name in ("node_modules", ".next", "target", ".venv"):
            self.assertFalse((root / name).exists(), name)
        self.assertTrue((root / "src" / "app").exists())
        ran = {line.split()[0] for line in self.lines(self.log)}
        self.assertEqual(ran, {"npm", "podman"})

    def test_a_directory_without_its_manifest_or_outside_every_repo_is_kept(self):
        names = ("node_modules", ".venv", ".next", "target")
        root = self.project(
            "p",
            {name + "/a": "x" for name in names},
            ignore="".join(name + "\n" for name in names),
        )
        loose = self.home / "loose" / "node_modules"
        loose.mkdir(parents=True)
        result = self.apply()
        self.assertExit(result, 0)
        for name in names:
            self.assertTrue((root / name).exists(), name)
            self.assertIn("kept %s/%s: no " % (root, name), result.stdout)
        self.assertTrue(loose.exists())
        self.assertIn("kept %s: not inside a git repository" % loose, result.stdout)

    def test_what_git_tracks_or_does_not_ignore_is_kept_and_failed_in_both_modes(self):
        # A .gitignore line does nothing for files git already tracks.
        for name, ignore, track, says in (
            ("tracked", "target\n", True, ("git tracks", "git rm -r --cached")),
            ("unignored", "", False, ("git does not ignore",)),
        ):
            self.new_home(name)
            root = self.project("p", {"Cargo.toml": "", "target/x": "t"}, ignore)
            if track:
                self.git(root, "add", "-f", "target")
                # Committed, so that `git status` is silent about them.
                self.git(root, "commit", "-qm", "x")
            for args in (("--deep",), ("--apply", "--deep")):
                with self.subTest(name=name, args=args):
                    result = self.run_script("gc-user", *args)
                    self.assertExit(result, 1)
                    self.assertIn("FAIL: kept %s/target: " % root, result.stderr)
                    for said in says:
                        self.assertIn(said, result.stderr)
                    self.assertNotIn("(remove)", result.stdout)
                    self.assertTrue((root / "target" / "x").exists())

    def test_report_mode_lists_the_build_output_and_changes_nothing(self):
        root = self.project(
            "c", {"Cargo.toml": "", "target/x": "bin"}, ignore="target\n"
        )
        result = self.run_script("gc-user", "--deep")
        self.assertExit(result, 0)
        self.assertIn("%s/target  (remove)" % root, result.stdout)
        self.assertTrue((root / "target" / "x").exists())
        self.assertEqual([c for c in self.lines(self.log) if "prune" in c], [])

    def test_the_manifest_each_build_name_needs_comes_from_the_facts(self):
        self.write_facts(build_output_manifests={"target": "lizard.toml"})
        root = self.project("p", {"lizard.toml": "", "target/x": "t"}, "target\n")
        self.assertExit(self.apply(), 0)
        self.assertFalse((root / "target").exists())

    def test_a_directory_the_walk_cannot_open_fails_the_run_and_is_said(self):
        locked = self.home / "locked"
        locked.mkdir(mode=0o000)
        self.addCleanup(locked.chmod, 0o700)
        result = self.apply()
        self.assertExit(result, 1)
        self.assertIn("could not read every directory", result.stderr + result.stdout)

    def test_a_symlink_is_neither_removed_nor_followed(self):
        outside = self.tmp / "outside"
        (outside / "node_modules").mkdir(parents=True)
        (outside / "node_modules" / "keep").write_text("x")
        (outside / "package.json").write_text("{}")
        root = self.project("p", {"package.json": "{}"}, "node_modules\nlink\n")
        (root / "node_modules").symlink_to(outside / "node_modules")
        (root / "link").symlink_to(outside)
        self.assertExit(self.apply(), 0)
        self.assertTrue((root / "node_modules").is_symlink())
        self.assertTrue((outside / "node_modules" / "keep").exists())

    def test_a_git_worktree_whose_dot_git_is_a_file_is_a_repo(self):
        main = self.project("main", {"Cargo.toml": ""}, ignore="target\n")
        self.git(main, "add", ".")
        self.git(main, "commit", "-qm", "x")
        tree = self.home / "tree"
        self.git(main, "worktree", "add", "-q", str(tree), "-b", "wt")
        (tree / "target").mkdir()
        (tree / "target" / "x").write_text("bin")
        self.assertTrue((tree / ".git").is_file())
        self.assertExit(self.apply(), 0)
        self.assertFalse((tree / "target").exists())


class TestGcMachineNeedsSudo(GuestScript):
    def test_the_machine_tier_runs_only_with_a_working_sudo(self):
        self.fake("sudo", FAKE_SUDO)
        for args in ((), ("--apply",)):
            with self.subTest(args=args):
                result = self.run_script("gc-machine", *args, FAKE_SUDO_RC="1")
                self.assertExit(result, 1)
                self.assertIn("needs sudo", result.stderr)
                self.assertEqual(result.stdout, "")
        result = self.run_script("gc-machine", FAKE_SUDO_RC="0")
        self.assertExit(result, 0)
        self.assertIn("machine tier", result.stdout)


DNS_REPLY = "lb.example.net.\n140.82.121.4\n"
DF_H = "/dev/mapper/root 59G 10G 46G 18% /"
DF_P = "/dev/mapper/root 61000000 10000000 51000000 18% /"
BIND = ";; communications error to 192.168.5.2#53: "

# Records its locale. Asked with `@gateway` it is refused, the gateway's DNS being
# dead: only the box's own resolver answers.
FAKE_DIG = """#!/bin/sh
printf '%s' "${LC_ALL-unset}" > "$FAKE_DIG_LOCALE"
case " $* " in
*" @"*) printf ';; communications error to 192.168.5.2#53: connection refused\\n' ;;
*) printf '%s' "$FAKE_DIG_OUT" ;;
esac
exit "$FAKE_DIG_RC"
"""

# `systemctl show -p ActiveState --value UNIT` answers the file FAKE_UNITS/UNIT.
FAKE_SYSTEMCTL = """#!/bin/sh
for unit; do :; done
cat "$FAKE_UNITS/$unit" 2>/dev/null || true
"""

# `df -h /` and `df -P /` both print a header and one data line.
FAKE_DF = """#!/bin/sh
case "$1" in
-h) printf 'Filesystem Size Used Avail Use%% Mounted on\\n%s\\n' "$FAKE_DF_H" ;;
-P) printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n%s\\n' "$FAKE_DF_P" ;;
esac
exit "$FAKE_DF_RC"
"""

STATUS_ANSWERS = dict(
    FAKE_CURL_OUT="200",
    FAKE_CURL_RC="0",
    FAKE_CURL_ERR="",
    FAKE_DIG_OUT=DNS_REPLY,
    FAKE_DIG_RC="0",
    FAKE_STAT_OUT="1000000 4096",
    FAKE_STAT_RC="0",
    FAKE_LSBLK_OUT="crypto_LUKS\n",
    FAKE_LSBLK_RC="0",
    FAKE_DF_H=DF_H,
    FAKE_DF_P=DF_P,
    FAKE_DF_RC="0",
)


class TestStatusBlock(GuestScript):
    """One KEY=value line per fact in one round trip; a probe that fails leaves
    its key empty instead of failing the block."""

    def setUp(self):
        super().setUp()
        for tool in ("stat", "lsblk"):
            var = "FAKE_" + tool.upper()
            self.fake(tool, FAKE_ANSWERS % (var, var))
        self.fake("dig", FAKE_DIG)
        self.dig_locale = self.tmp / "dig-locale"
        self.fake("systemctl", FAKE_SYSTEMCTL)
        self.fake("df", FAKE_DF)
        self.version = self.tmp / "version"
        self.version.write_text("2.0.0\n")
        flake_ref = self.tmp / "flake-ref"
        flake_ref.write_text("github:x/y/abc?narHash=sha256-h\n")
        self.units = self.tmp / "units"
        self.units.mkdir()
        for unit in UNITS:
            self.set_unit(unit, "active")
        self.write_facts(
            version_stamp=str(self.version), flake_ref_stamp=str(flake_ref)
        )
        self.env.update(
            FAKE_UNITS=str(self.units), FAKE_DIG_LOCALE=str(self.dig_locale)
        )

    def set_unit(self, unit, state):
        (self.units / unit).write_text(state + "\n")

    def status(self, **changes):
        """The fields of one status run; `changes` replace STATUS_ANSWERS."""
        result = self.run_script("status", **dict(STATUS_ANSWERS, **changes))
        self.assertExit(result, 0)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 11, result.stdout)
        return dict(line.split("=", 1) for line in lines)

    def test_the_egress_probe_targets_an_address_so_no_name_is_resolved(self):
        # A probe by name would read a dead resolver as dead egress.
        self.status()
        url = self.curl_argv.read_text().splitlines()[-1]
        ipaddress.ip_address(urllib.parse.urlsplit(url).hostname)

    def test_a_healthy_box_reports_every_key_and_each_unit_as_systemctl_says(self):
        healthy = {
            "version": "2.0.0",
            "flake_ref": "github:x/y/abc?narHash=sha256-h",
            "egress": "active",
            "yolobox-op-agent.socket": "active",
            "yolobox-aws-broker.socket": "active",
            "fstype": "crypto_LUKS",
            "rootfs": DF_H,
            "rootfs_full": "no",
            "rootdisk": "ok",
            "internet": "ok",
            "dns": "ok",
        }
        self.assertEqual(self.status(LC_ALL="fr_FR.UTF-8"), healthy)
        # The words it matches are dig's in the C locale.
        self.assertEqual(self.dig_locale.read_text(), "C")
        self.set_unit("yolobox-egress", "failed")
        self.set_unit("yolobox-op-agent.socket", "inactive")
        self.assertEqual(
            self.status(),
            dict(healthy, egress="failed", **{"yolobox-op-agent.socket": "inactive"}),
        )

    def test_a_probe_that_fails_or_answers_nonsense_leaves_its_key_empty(self):
        self.version.unlink()
        for name, broken in (
            ("version", {}),
            ("fstype", dict(FAKE_LSBLK_OUT="", FAKE_LSBLK_RC="32")),
            ("rootfs", dict(FAKE_DF_H="", FAKE_DF_RC="1")),
            ("rootfs_full", dict(FAKE_DF_P="/dev/x 1 1 1 lizard /")),
            ("rootfs_full", dict(FAKE_DF_P="/dev/x 1 1 1 \u00b2% /")),
            ("rootdisk", dict(FAKE_STAT_OUT="", FAKE_STAT_RC="1")),
            ("rootdisk", dict(FAKE_STAT_OUT="lizard 4096")),
            ("rootdisk", dict(FAKE_STAT_OUT="-1")),
        ):
            with self.subTest(name=name, broken=broken):
                fields = self.status(**broken)
                self.assertEqual(fields[name], "")

    def test_a_value_is_cut_at_its_first_newline_so_it_cannot_forge_a_key(self):
        self.version.write_text("2.0.0\ninternet=ok\n")
        fields = self.status(FAKE_CURL_RC="7", FAKE_CURL_OUT="000")
        self.assertEqual((fields["version"], fields["internet"]), ("2.0.0", "dead"))

    def test_the_root_is_full_from_90_percent_used_or_below_64_mib_free(self):
        for pct, word in ((89, "no"), (90, "yes"), (100, "yes")):
            with self.subTest(pct=pct):
                df_p = "/dev/x 100 %d %d %d%% /" % (pct, 100 - pct, pct)
                self.assertEqual(self.status(FAKE_DF_P=df_p)["rootfs_full"], word)
        blocks_64_mib = 64 * 1024 * 1024 // 4096
        for blocks, word in ((blocks_64_mib - 1, "full"), (blocks_64_mib, "ok")):
            with self.subTest(blocks=blocks):
                fields = self.status(FAKE_STAT_OUT="%d 4096" % blocks)
                self.assertEqual(fields["rootdisk"], word)

    def test_a_dig_answer_decides_dns_ok_dead_or_unknown_with_digs_words(self):
        # Lima's gateway answers some questions itself, so only a resolved
        # address proves lookups work. bind9 #3235 and #3615: exit 0 on an
        # ICMP unreachable, so the no-reply lines decide, whatever the exit.
        for out, rc, dns in (
            (DNS_REPLY, "0", "ok"),
            ("", "0", "dead"),
            ("lb.example.net.\n", "0", "dead"),
            ("a.example.\nb.example.net.\n", "0", "dead"),
            (";; no servers could be reached\n", "9", "dead"),
            (BIND + "timed out\n", "0", "dead"),
            (BIND + "connection refused\n", "0", "dead"),
            (BIND + "host unreachable\n", "0", "dead"),
            (BIND + "Host Unreachable\n", "9", "dead"),
            ("lizard\n", "0", "unknown: dig exited 0: lizard"),
            ("connection refused\n", "0", "unknown: dig exited 0: connection refused"),
            ("140.82.121\n", "0", "unknown: dig exited 0: 140.82.121"),
            ("dig: bad\nx\n", "10", "unknown: dig exited 10: dig: bad x"),
        ):
            with self.subTest(out=out, rc=rc):
                self.assertEqual(
                    self.status(FAKE_DIG_OUT=out, FAKE_DIG_RC=rc)["dns"], dns
                )

    def test_an_egress_answer_decides_internet_dead_or_unknown_with_curls_words(self):
        unknown = "unknown: curl exited "
        for rc, out, err, internet in (
            ("7", "000", "Failed to connect\n", "dead"),
            ("28", "000", "timed out\n", "dead"),
            ("35", "000", "TLS alert\n", unknown + "35: TLS alert 000"),
            ("127", "", "not found\n", unknown + "127: not found"),
            ("0", "lizard", "", unknown + "0: lizard"),
            ("0", "000", "", unknown + "0: 000"),
        ):
            with self.subTest(rc=rc, out=out):
                fields = self.status(
                    FAKE_CURL_RC=rc, FAKE_CURL_OUT=out, FAKE_CURL_ERR=err
                )
                self.assertEqual((fields["internet"], fields["dns"]), (internet, "ok"))


FAKE_ID = """#!/bin/sh
case "$1" in
-u) printf '%s\\n' "$FAKE_UID" ;;
*) printf '%s\\n' "$FAKE_USER" ;;
esac
"""

FAKE_UNAME = """#!/bin/sh
printf '%s\\n' "$FAKE_HOSTNAME"
"""

# What yo bootstrap stamps into /etc/yolobox/flake-ref: the exact tree it built.
PINNED = "github:aka-rider/yolobox/%s?narHash=sha256-%s=" % (
    "0123456789abcdef0123456789abcdef01234567",
    "A" * 43,
)


class RebuildCase(GuestScript):
    def setUp(self):
        super().setUp()
        self.fake("sudo", FAKE_SUDO)
        self.fake("id", FAKE_ID)
        self.fake("uname", FAKE_UNAME)
        self.flake_ref = self.tmp / "flake-ref"
        self.write_facts(flake_ref_stamp=str(self.flake_ref))
        self.stamp(PINNED + "\n")
        self.env.update(FAKE_USER="alice", FAKE_HOSTNAME="yolobox-e2e")

    def stamp(self, text):
        self.flake_ref.write_bytes(text.encode())

    def rebuild(self, *args, uid=FACTS["operator_uid"], sudo_rc="0"):
        return self.run_script(
            "rebuild", *args, FAKE_UID=str(uid), FAKE_SUDO_RC=sudo_rc
        )

    def assert_refused(self, result, code, needle):
        self.assertExit(result, code)
        self.assertIn(needle, result.stderr)
        self.assertFalse(self.sudo_argv.exists(), "sudo ran")


class TestRebuild(RebuildCase):
    def test_root_and_the_agent_are_refused(self):
        for uid in (0, FACTS["agent_uid"]):
            with self.subTest(uid=uid):
                self.assert_refused(
                    self.rebuild("switch", uid=uid), 2, "run as the operator"
                )

    def test_a_stamp_that_is_not_one_github_ref_is_refused_naming_the_file(self):
        for text, needle in (
            ("", str(self.flake_ref)),
            ("\n", str(self.flake_ref)),
            (PINNED + "\n" + PINNED + "\n", str(self.flake_ref)),
            ("git+https://elsewhere/x\n", "not a github: flake ref"),
            ("GITHUB:x/y\n", "not a github: flake ref"),
        ):
            with self.subTest(text=text[:40]):
                self.stamp(text)
                self.assert_refused(self.rebuild("switch"), 1, needle)
        self.flake_ref.unlink()
        self.assert_refused(self.rebuild("switch"), 1, str(self.flake_ref))

    def test_an_unterminated_stamp_is_read_whole_and_the_helpers_exit_code_returned(
        self,
    ):
        self.stamp(PINNED)
        self.assertExit(self.rebuild("switch", sudo_rc="4"), 4)
        self.assertIn(PINNED, self.sudo_argv.read_text())


# A sudo that runs its command; a nixos-rebuild that records its arguments on
# the first line and the operator's user, host and ref on the second.
RUNNING_SUDO = """#!/bin/sh
exec "$@"
"""
RECORDING_REBUILD = """#!/bin/sh
printf '%s\\n' "$*" > "$FAKE_REBUILD_RAN"
printf '%s %s %s\\n' "$YOLOBOX_USERNAME" "$YOLOBOX_HOSTNAME" "$YOLOBOX_FLAKE_REF" \\
    >> "$FAKE_REBUILD_RAN"
"""


@needs_tool("flock")
class TestRebuildLock(RebuildCase):
    """With the real flock, a rebuild runs only while no other holds the lock."""

    def setUp(self):
        super().setUp()
        self.fake("sudo", RUNNING_SUDO)
        self.fake("nixos-rebuild", RECORDING_REBUILD)
        self.lock = self.tmp / "rebuild.lock"
        self.ran = self.tmp / "rebuild-ran"
        self.write_facts(rebuild_lock=str(self.lock))
        self.env["FAKE_REBUILD_RAN"] = str(self.ran)

    def test_switch_and_boot_rebuild_the_stamped_tree_for_this_host_and_user(self):
        for action in ("switch", "boot"):
            with self.subTest(action=action):
                self.assertExit(self.rebuild(action), 0)
                first, second = self.ran.read_text().splitlines()
                self.assertEqual(first.split()[0], action)
                self.assertIn(PINNED, first)
                self.assertEqual(second, "alice yolobox-e2e %s" % PINNED)

    def test_a_held_lock_refuses_the_rebuild_at_once_and_says_why(self):
        with open(self.lock, "w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            result = self.rebuild("boot")
        self.assertExit(result, FACTS["rebuild_busy_exit"])
        self.assertIn("another rebuild is running", result.stderr)
        self.assertFalse(self.ran.exists(), "nixos-rebuild ran under a held lock")
