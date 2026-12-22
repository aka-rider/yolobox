"""linux/host-setup.sh, run whole under shell_harness.ShellCase against a scratch
root, with fake host tools. The script's paths are pointed into the root and its
root-uid check is removed; everything else is its own. It needs GNU stat and
install.
"""

import os
import shutil
import unittest

from shell_harness import REPO, ShellCase, is_gnu, needs_tool

HOST_SETUP = REPO / "linux" / "host-setup.sh"
ROOT_CHECK = "[[ $EUID -eq 0 ]]"
INSTALLED = (
    "yolobox-libvirt-hook.sh",
    "yolobox-virt-hook.cil",
    "yolobox-host.nft",
    "yolobox-host.service",
)
NET_CONF = "system_u:object_r:net_conf_t:s0"
LOG = 'echo "${0##*/} $*" >>"$CALLS"'
FAKES = {
    **dict.fromkeys(
        ("dnf", "setfacl", "restorecon", "systemd-tmpfiles", "semodule"), LOG
    ),
    "systemd-sysusers": LOG,
    "id": 'test "$2" != ghost',
    "getent": 'echo "x:x:1:1::/nonexistent:/bin/sh"',
    "sudo": 'echo "ssh-ed25519 AAAA yolobox-operator"',
    "nft": LOG + '\nexit "$FAKE_NFT_RC"',
    "stat": 'test "$2" = %C && { echo "$FAKE_LABEL"; exit 0; }\nexec "$REAL_STAT" "$@"',
    "systemctl": (
        "case $1 in\n"
        '  show) echo "$FAKE_STARTED" ;;\n'
        '  is-enabled|is-active) case "$*" in *libvirtd*) exit "$FAKE_LIBVIRTD" ;; '
        '*) exit "$FAKE_IS_ACTIVE" ;; esac ;;\n'
        "  *) %s ;;\n"
        "esac" % LOG
    ),
    "virsh": (
        "shift 2\n"
        "case $1 in\n"
        "  net-list|pool-list) echo default ;;\n"
        '  net-info) if [ "${LC_ALL:-}" = C ]; then echo "Autostart: yes"; '
        'echo "Active: yes"; else echo "Automatischer Start: ja"; fi ;;\n'
        '  pool-info) echo "State: running"; echo "Autostart: yes" ;;\n'
        '  version) echo "Running against daemon: $FAKE_DAEMON" ;;\n'
        '  *) echo "$*" >>"$CALLS" ;;\n'
        "esac"
    ),
}


def called(calls, *words):
    """Whether a call to a fake starts with `words`."""
    return any(call.split()[: len(words)] == list(words) for call in calls)


@needs_tool(
    ["stat", "install"],
    is_gnu("stat") and is_gnu("install"),
    "needs GNU stat and install",
)
class TestHostSetup(ShellCase):
    """A second run changes nothing on a healthy host, finishes what a run that
    died left half done, and refuses a damaged checkout or a host it cannot judge
    before touching anything."""

    def setUp(self):
        super().setUp()
        for name, body in FAKES.items():
            self.fake(name, "#!/bin/sh\n%s\n" % body)
        self.new_host()

    def new_host(self):
        """A scratch root with the checkout and a resolver, nothing installed."""
        shutil.rmtree(self.tmp / "root", ignore_errors=True)
        root = self.root = self.tmp / "root"
        here = self.here = root / "repo"
        here.mkdir(parents=True)
        for name in INSTALLED:
            shutil.copy(HOST_SETUP.parent / name, here / name)
        self.resolv = root / "resolv.conf"
        self.resolv.write_text("nameserver 127.0.0.53\n")
        self.passt = root / "passt"
        self.passt.mkdir()
        self.hook = root / "hooks" / "hook"
        self.rule = root / "conf" / "yolobox-passt.conf"
        seams = dict(
            PASST_HOOK=self.hook,
            NFT_DEST=root / "conf" / "yolobox-host.nft",
            UNIT_DEST=root / "unit-file",
            POLKIT_RULE=root / "polkit" / "rule",
            RESOLV_CONF=self.resolv,
            CONF_DIR=root / "conf",
            PASST_TMPFILES=self.rule,
            PASST_DIR=self.passt,
        )
        nft = str(self.bin_dir / "nft")
        text = HOST_SETUP.read_text().replace("/usr/sbin/nft", nft)
        definitions, rest = text.split(ROOT_CHECK, 1)
        assignments = "".join('%s="%s"\n' % seam for seam in seams.items())
        self.script = here / HOST_SETUP.name
        self.script.write_text(definitions + assignments + "true" + rest)

    def run_setup(self, *, sudo_user="operator", **fake):
        """Run the script; `fake` sets what the fakes answer. Return the process
        and the calls that changed something."""
        calls = self.root / "calls"
        calls.write_text("")
        env = dict(
            CALLS=str(calls),
            REAL_STAT=shutil.which("stat"),
            FAKE_STARTED="",
            FAKE_IS_ACTIVE="3",
            FAKE_LIBVIRTD="1",
            FAKE_LABEL=NET_CONF,
            FAKE_DAEMON="12.2.0",
            FAKE_NFT_RC="0",
        )
        env.update(("FAKE_" + key.upper(), value) for key, value in fake.items())
        if sudo_user is not None:
            env["SUDO_USER"] = sudo_user
        result = self.run_bash(self.script, env=env)
        return result, self.lines(calls)

    def succeed(self, **fake):
        result, calls = self.run_setup(**fake)
        self.assertExit(result, 0)
        return calls

    def assert_refused_untouched(self, says, **fake):
        result, calls = self.run_setup(**fake)
        self.assertExit(result, 1)
        self.assertIn(says, result.stderr)
        self.assertEqual(calls, [])

    def install_hook(self, mtime):
        self.hook.parent.mkdir()
        shutil.copy(self.here / INSTALLED[0], self.hook)
        self.hook.chmod(0o755)
        os.utime(self.hook, (mtime, mtime))

    def test_a_first_run_sets_the_host_up_and_a_second_reloads_the_table(self):
        calls = self.succeed()
        for words in (
            ("dnf", "install"),
            ("net-autostart", "--disable", "default"),
            ("net-destroy", "default"),
            ("semodule", "-i"),
            ("systemd-tmpfiles", "--create", str(self.rule)),
            ("systemctl", "enable", "--now", "yolobox-host.service"),
        ):
            self.assertTrue(called(calls, *words), words)
        self.assertEqual(
            self.rule.read_text(),
            "d %s 0755 qemu qemu -\na+ %s - - - - u:yolobox-vm:rwx,m::rwx\n"
            % (self.passt, self.passt),
        )
        self.assertTrue(
            any(c.startswith("setfacl") and str(self.passt) in c for c in calls)
        )
        calls = self.succeed(is_active="0")
        # Not a restart, which would restart virtqemud with the table.
        self.assertTrue(called(calls, "systemctl", "reload", "yolobox-host.service"))
        self.assertFalse(called(calls, "systemctl", "restart"))
        self.assertTrue(called(calls, "semodule", "-i"))

    def test_only_a_plain_account_run_through_sudo_is_accepted(self):
        for user in (None, "", "root", "1operator", "Operator", "op;rm", "ghost"):
            with self.subTest(sudo_user=user):
                self.assert_refused_untouched("", sudo_user=user)

    def test_a_checkout_missing_an_installed_file_is_refused(self):
        for name in INSTALLED:
            with self.subTest(file=name):
                self.new_host()
                (self.here / name).unlink()
                self.assert_refused_untouched("missing %s/%s" % (self.here, name))

    def test_a_first_nameserver_that_is_not_loopback_stops_the_run(self):
        for resolv in (
            "nameserver 192.168.1.1\n",
            "nameserver 10.0.0.1\nnameserver 127.0.0.53\n",
            "nameserver 10.127.0.1\n",
            "search lan\n",
            "",
        ):
            with self.subTest(resolv=resolv):
                self.resolv.write_text(resolv)
                self.assert_refused_untouched("loopback")

    def test_the_resolver_must_be_labelled_net_conf_t_or_not_at_all(self):
        for label in (NET_CONF + ":c0.c1023", "?"):
            with self.subTest(label=label):
                self.succeed(label=label)
        for label in (
            "unconfined_u:object_r:systemd_resolved_var_run_t:s0",
            "system_u:object_r:net_conf_t_x:s0",
            "system_u:object_r:etc_t:net_conf_t",
            "net_conf_t:object_r:etc_t:s0",
            "",
        ):
            with self.subTest(label=label):
                self.assert_refused_untouched("restorecon -F", label=label)

    def test_a_monolithic_libvirtd_is_refused_before_the_daemons_change(self):
        result, calls = self.run_setup(libvirtd="0")
        self.assertExit(result, 1)
        self.assertIn("monolithic libvirtd.service", result.stderr)
        self.assertEqual({call.split()[0] for call in calls}, {"dnf"})

    def test_the_libvirt_daemon_must_be_12_2_0_or_newer(self):
        for daemon, passes in (
            ("11.99.99", False),
            ("12.1.9", False),
            ("12.2", True),
            ("12.10.0", True),
            ("lizard", False),
            ("", False),
        ):
            with self.subTest(daemon=daemon):
                result, _ = self.run_setup(daemon=daemon)
                self.assertExit(result, 0 if passes else 1)

    def test_virtqemud_restarts_only_when_the_hook_is_newer_than_its_start(self):
        for hook_mtime, started, restarts in (
            (None, "@1000", True),
            (2000, "@1000", True),
            (2000, "@2000", True),
            (2000, "@2001", False),
            (2000, "", False),
        ):
            with self.subTest(hook_mtime=hook_mtime, started=started):
                self.new_host()
                if hook_mtime:
                    self.install_hook(hook_mtime)
                calls = self.succeed(started=started)
                restarted = called(
                    calls, "systemctl", "try-restart", "virtqemud.service"
                )
                self.assertEqual(restarted, restarts)

    def test_a_start_time_it_cannot_read_stops_the_run(self):
        # Skipping the restart would leave the hook unloaded, silently.
        for started in ("Thu 2026-11-05 10:00:00 UTC", "@", "@12a", "1000", "n/a"):
            with self.subTest(started=started):
                result, _ = self.run_setup(started=started)
                self.assertExit(result, 1)
                self.assertIn("try-restart virtqemud", result.stderr)

    def test_a_semodule_that_fails_stops_the_run_before_the_hook(self):
        # Without the module the hook runs only while virtqemud_t is permissive.
        self.fake("semodule", "#!/bin/sh\nexit 1\n")
        result, _ = self.run_setup()
        self.assertExit(result, 1)
        self.assertFalse(self.hook.exists())

    def test_a_host_table_that_nft_rejects_is_not_installed(self):
        result, _ = self.run_setup(nft_rc="1")
        self.assertExit(result, 1)
        self.assertFalse((self.root / "conf" / "yolobox-host.nft").exists())
        self.assertFalse((self.root / "unit-file").exists())

    def test_a_passt_socket_directory_that_is_a_symlink_stops_the_run(self):
        self.passt.rmdir()
        self.passt.symlink_to(self.root)
        result, calls = self.run_setup()
        self.assertExit(result, 1)
        self.assertIn("symlink", result.stderr)
        self.assertFalse(self.rule.exists())
        self.assertFalse(called(calls, "setfacl"))


if __name__ == "__main__":
    unittest.main()
