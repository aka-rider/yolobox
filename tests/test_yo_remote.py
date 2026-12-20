"""A box on another host, named by `-m ssh://[user@]hostname[:port]`.

`yo` runs against the fakes of the other test modules: ssh to the box is
`FakeOperatorSsh`, and herdr is a fake binary. Nothing starts a hypervisor, and
a call of any tool but ssh and herdr fails the test.

Tools whose absence skips tests: ssh (the ssh config is read back by ssh itself).
"""

import base64
import contextlib
import io
import os
import shutil
import stat
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from shell_harness import needs_tool
from test_yo import (
    LIMA_FACTS,
    FakeHome,
    VirtualClock,
    box_lock_held_elsewhere,
    guest_words,
    load_yo,
    proved_initrd,
    refuse_tcp_to_the_host,
    stub_yo,
    unload_yo,
    yo,
)
from test_yo_commands import FakeOperatorSsh, wanted_specs


def setUpModule():
    refuse_tcp_to_the_host()


INSTANCES_DIR = yo.config.STATE_INSTANCES_DIR
HERDR = "/opt/herdr/bin/herdr"
HOST = "yolobox-kiln.box.example"
URL = "ssh://alice@%s:2222" % HOST
KEY_BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
HOST_BLOB = base64.b64encode(KEY_BLOB).decode("ascii")
HOST_KEYS = "ssh-ed25519 %s root@kiln\n" % HOST_BLOB
# What the first attach says of that key: the fingerprint `ssh-keygen -lf` prints.
PINNED_NOTICE = (
    "yo: pinned kiln's host key SHA256:ZkAslGjFiUHdGf/WUL8rQvkib4PTvQatUV0OUQSncCA "
    "(ssh-ed25519); compare it with `ssh-keygen -lf "
    "/etc/ssh/ssh_host_ed25519_key.pub` on the box\n"
)
STAGE2 = "SSH-2.0-OpenSSH_10.6 " + yo.STAGE2_SSH_BANNER_MARK
INITRD = "SSH-2.0-OpenSSH_10.6 " + yo.INITRD_SSH_BANNER_MARK


def run(argv):
    """yo.entry(argv): its exit code, what it printed and what it said."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = yo.entry(argv)
        except SystemExit as stopped:
            code = stopped.code
    return code, out.getvalue(), err.getvalue()


class FakeKiln(FakeOperatorSsh):
    """FakeOperatorSsh for a box on another host, and herdr beside it. Its
    sshd gives the host keys to the fetch, and may go out of reach once it
    has (`lost_after_pin`)."""

    def __init__(self, test):
        super().__init__(test)
        self.herdr_calls = []
        self.herdr_machines = []
        self.lost_after_pin = False
        self.host_keys = HOST_KEYS

    def run(self, argv, **kwargs):
        if argv[0] != HERDR:
            return super().run(argv, **kwargs)
        self.herdr_calls.append(list(argv))
        listing = argv[1:3] == ["machine", "list"]
        stdout = (
            "[%s]"
            % ", ".join('{"id": "m1", "target": "%s"}' % t for t in self.herdr_machines)
            if listing
            else ""
        )
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def control(self, argv):
        if argv[argv.index("-O") + 1] != "exit":
            return super().control(argv)
        self.die()
        return subprocess.CompletedProcess(argv, 0, "", "")

    def login(self, argv):
        done = super().login(argv)
        words = guest_words(argv[-1])
        if (
            words[:2] == ["sh", "-c"]
            and words[2].startswith("cat ")
            and not done.returncode
        ):
            done.stdout = self.host_keys
            self.reachable = not self.lost_after_pin
        return done


class RemoteCase(FakeHome):
    """`yo` on this device (a Mac, as load_yo makes it) with the box `kiln` on
    another host, whose address is URL."""

    banner = STAGE2

    def setUp(self):
        super().setUp()
        self.addCleanup(yo.set_box, yo.box.driver, yo.DEFAULT_INSTANCE)
        self.yo_log = stub_yo(self)
        self.ssh = FakeKiln(self)
        self.banners_read = []
        for patcher in (
            mock.patch.object(
                yo.agent,
                "ssh_agent_identities",
                return_value=[(KEY_BLOB, "yolobox-operator")],
            ),
            mock.patch.object(yo.unlock, "ssh_banner", self.read_banner),
            mock.patch.object(yo.forwards, "herdr_binary", return_value=HERDR),
            mock.patch.object(yo.aws, "ensure_aws_broker", return_value=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def read_banner(self, address):
        self.banners_read.append(address)
        if address.host == yo.LOOPBACK:
            # A box of this host, waiting in its initrd: the one a lookup of
            # the wrong address would find.
            return INITRD
        if isinstance(self.banner, Exception):
            raise self.banner
        return self.banner

    def instance(self, name="kiln"):
        return os.path.join(self.home, INSTANCES_DIR, name)

    def recorded(self, url=URL):
        """This device has attached to the box at `url` before."""
        yo.remote.record(yo.remote.parse(url))

    def reach_through_the_home_ssh_config(self):
        """~/.ssh/config includes the box's file, as the Include line does."""
        path = os.path.join(self.home, ".ssh", "config")
        os.makedirs(os.path.dirname(path), mode=0o700)
        Path(path).write_text(
            "Include %s\n" % os.path.join(self.instance(), yo.USER_SSH_CONFIG)
        )
        os.chmod(path, 0o600)


class TestAddress(unittest.TestCase):
    def test_the_name_is_the_first_label_without_the_prefix_and_the_url_is_normalised(
        self,
    ):
        for url, address, text in (
            (URL, ("kiln", "alice", HOST, 2222), URL),
            (
                "ssh://Kiln.Box.Example",
                ("kiln", None, "kiln.box.example", None),
                "ssh://kiln.box.example",
            ),
            ("ssh://h:", ("h", None, "h", None), "ssh://h"),
        ):
            with self.subTest(url=url):
                parsed = yo.remote.parse(url)
                self.assertEqual(parsed, yo.Address(*address))
                self.assertEqual(yo.remote.spelled(parsed), text)

    def test_what_is_no_address_of_a_box_is_refused_naming_the_form(self):
        for url in (
            "http://h",
            "ssh://",
            "ssh://h/path",
            "ssh://h/",
            "ssh://h?x=1",
            "ssh://h#x",
            "ssh://u:pw@h",
            "ssh://h:0",
            "ssh://h:65536",
            "ssh://h:x",
            "ssh://100.64.0.4",
            "ssh://2130706433",
            "ssh://0x7f.1",
            "ssh://1.2.3",
            "ssh://123",
            "ssh://[fd7a::1]",
            "ssh://[fd7a::1",
            "ssh://h_x.example",
            "ssh://h..example",
            "ssh://Alice@h",
            "ssh://@h",
            "ssh://yolobox-.example",
            "ssh://yolobox.example",
            "ssh://yolobox-yolobox.example",
        ):
            with self.subTest(url=url):
                with self.assertRaises(yo.YoError) as refused:
                    yo.remote.parse(url)
                self.assertIn("ssh://[user@]hostname[:port]", refused.exception.message)

    def test_an_ip_address_is_refused_asking_for_a_dns_name_never_an_ssh_alias(self):
        with self.assertRaises(yo.YoError) as refused:
            yo.remote.parse("ssh://100.64.0.4")
        self.assertTrue(
            refused.exception.message.endswith("no name; use a DNS name"),
            refused.exception.message,
        )

    def test_a_character_urlsplit_would_drop_or_that_is_no_printable_ascii_is_refused(
        self,
    ):
        for url in (
            "ssh://alice@yolobox-ok.example\tx",
            "ssh://alice@yolobox-ok.example\nx",
            "ssh://alice\n@yolobox-ok.example",
            "ssh://alice@yolobox\r-ok.example",
            "ssh://alice@yolobox-ok.example x",
            "ssh://alice@yolobox-ok.exam\u00e4ple",
        ):
            with self.subTest(url=url):
                with self.assertRaises(yo.YoError) as refused:
                    yo.remote.parse(url)
                self.assertIn("printable ASCII", refused.exception.message)


class TestTheNameMustFitTheHost(RemoteCase):
    def refused(self, url):
        code, _, said = run(["-m", url, "destroy"])
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.instance()), "the refusal wrote a file")
        return said

    def test_a_first_label_that_is_no_usable_machine_name_is_a_usage_error(self):
        for url in (
            "ssh://a--b.example",
            "ssh://yolobox-lima-x.example",
            "ssh://%s.example" % ("a" * 60),
        ):
            with self.subTest(url=url):
                self.assertIn("is not a usable machine name", self.refused(url))

    def test_a_name_too_long_for_the_boxs_sockets_is_a_usage_error(self):
        said = self.refused("ssh://%s.example" % ("k" * 50))
        self.assertIn("unix socket path", said)


class TestSelection(RemoteCase):
    def test_an_address_selects_a_remote_box_and_its_name_selects_it_again(self):
        self.recorded()
        for machine in ("kiln", URL):
            with self.subTest(machine=machine):
                box, name = yo.chosen_box(machine)
                self.assertIsInstance(box, yo.RemoteDriver)
                self.assertEqual((name, box.address), ("kiln", yo.remote.parse(URL)))

    def test_a_record_is_private_and_written_again_only_when_it_differs(self):
        address = yo.remote.parse(URL)
        yo.remote.record(address)
        path = os.path.join(self.instance(), "remote")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.instance()).st_mode), 0o700)
        before = os.stat(path)
        yo.remote.record(address)
        after = os.stat(path)
        self.assertEqual(
            (after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns)
        )
        yo.remote.record(address._replace(port=2223))
        self.assertEqual(Path(path).read_text(), "ssh://alice@%s:2223\n" % HOST)
        yo.remote.record(address._replace(user=None))
        self.assertEqual(Path(path).read_text(), "ssh://%s:2222\n" % HOST)

    def test_a_name_nothing_recorded_is_this_hosts_own_box(self):
        self.assertEqual(yo.chosen_box("kiln"), (yo.LIMA, "kiln"))

    def test_a_record_that_names_another_box_is_an_error_not_a_guess(self):
        self.recorded()
        os.rename(self.instance(), self.instance("other"))
        with self.assertRaisesRegex(yo.YoError, "names the box kiln"):
            yo.chosen_box("other")

    def test_a_record_of_garbage_names_the_file_and_the_directory_whose_deletion_forgets_it(
        self,
    ):
        os.makedirs(self.instance())
        Path(self.instance(), "remote").write_text("garbage\n")
        with self.assertRaises(yo.YoError) as refused:
            yo.chosen_box("kiln")
        message = refused.exception.message
        self.assertIn("~/%s/kiln/remote" % INSTANCES_DIR, message)
        self.assertIn("'garbage' is not the address of a box", message)
        # `yo destroy --yes` cannot select the box, so it is no remedy.
        code, _, said = run(["-m", "kiln", "destroy", "--yes"])
        self.assertEqual((code, said), (1, "yo: %s\n" % message))
        directory = message.split("delete the directory ")[1].split(" to forget")[0]
        shutil.rmtree(directory.replace("~", self.home, 1))
        self.assertEqual(yo.chosen_box("kiln"), (yo.LIMA, "kiln"))

    def test_a_remote_name_that_a_box_of_this_host_has_is_refused_and_writes_nothing(
        self,
    ):
        os.makedirs(os.path.join(self.home, ".lima", "kiln"))
        with self.assertRaisesRegex(yo.YoError, "already has a box named kiln"):
            yo.chosen_box(URL)
        self.assertFalse(os.path.exists(os.path.join(self.home, INSTANCES_DIR)))

    def test_a_recorded_name_that_a_box_of_this_host_has_too_is_refused_naming_the_directory_that_forgets_it(
        self,
    ):
        self.recorded()
        os.makedirs(os.path.join(self.home, ".lima", "kiln"))
        with self.assertRaises(yo.YoError) as refused:
            yo.chosen_box("kiln")
        self.assertIn("already has a box named kiln", refused.exception.message)
        self.assertTrue(
            refused.exception.message.endswith(
                "delete the directory ~/%s/kiln to forget the recorded address"
                % INSTANCES_DIR
            ),
            refused.exception.message,
        )

    def test_on_linux_the_one_directory_is_taken_unless_it_holds_the_remote_record(
        self,
    ):
        linux = load_yo("yo_remote_linux")
        self.addCleanup(unload_yo, "yo_remote_linux")
        linux.config.HOST_PLATFORM = "linux"
        os.makedirs(self.instance())
        with self.assertRaisesRegex(linux.YoError, "already has a box named kiln"):
            linux.chosen_box(URL)
        linux.remote.record(linux.remote.parse(URL))
        self.assertIsInstance(linux.chosen_box(URL)[0], linux.RemoteDriver)


@needs_tool("ssh")
class TestARecordOfAnotherHost(RemoteCase):
    def test_a_name_recorded_for_one_host_is_not_pointed_at_another_and_the_remedy_frees_it(
        self,
    ):
        self.recorded()
        other = yo.remote.parse("ssh://yolobox-kiln.other.example")
        with self.assertRaises(yo.YoError) as refused:
            yo.remote.record(other)
        remedy = refused.exception.message.rsplit(": ", 1)[1]
        self.assertEqual(remedy, "yo -m kiln destroy --yes")
        self.assertEqual(
            Path(self.instance(), "remote").read_text(), URL + "\n", "it was kept"
        )
        self.assertEqual(run(remedy.split()[1:])[0], 0)
        yo.remote.record(other)
        self.assertEqual(
            Path(self.instance(), "remote").read_text(),
            "ssh://yolobox-kiln.other.example\n",
        )


class TestTheProbesDialTheBoxsHost(unittest.TestCase):
    def test_the_banner_is_read_from_the_host_and_port_it_is_given(self):
        dialled = []

        def refuse(address, timeout):
            dialled.append(address)
            raise ConnectionRefusedError(111, "Connection refused")

        with mock.patch.object(yo.unlock.socket, "create_connection", refuse):
            banner = yo.unlock.endpoint_kind(yo.SshAddress(HOST, 2222))
        self.assertEqual((dialled, banner.kind), ([(HOST, 2222)], yo.Endpoint.NONE))

    def test_the_login_before_any_ssh_config_exists_dials_the_hosts_address(self):
        facts = yo.SshFacts(2222, "alice", "/k", "none", HOST)
        self.assertEqual(yo.unlock.operator_argv("true", facts)[-2:], [HOST, "true"])


@needs_tool("ssh")
class TestSshConfig(RemoteCase):
    def written(self, url):
        if os.path.isdir(self.instance()):
            shutil.rmtree(self.instance())
        self.recorded(url)
        code, _, said = run(["-m", "kiln", "destroy"])
        self.assertEqual((code, said), (0, ""))
        return Path(yo.state.ssh_cfg()).read_text().split("\n\n")

    def test_the_operator_and_the_agent_blocks_dial_the_box_as_the_url_says(self):
        for url, port, user in ((URL, 2222, "alice"), ("ssh://%s" % HOST, 22, "op")):
            with self.subTest(url=url):
                _, operator, herdr = self.written(url)
                for block, host, account in (
                    (operator, "lima-kiln", user),
                    (herdr, "kiln", yo.AGENT_USER),
                ):
                    lines = block.splitlines()
                    self.assertEqual(lines[0], "Host %s" % host)
                    for line in (
                        "  Hostname %s" % HOST,
                        "  Port %d" % port,
                        "  User %s" % account,
                    ):
                        self.assertIn(line, lines)
                self.assertEqual(
                    yo.sshconfig.written_endpoint(), yo.SshAddress(HOST, port)
                )

    def test_a_proxy_in_the_users_own_config_for_the_alias_does_not_reroute_yos_roles(
        self,
    ):
        self.written(URL)
        config = os.path.join(self.home, "stale.ssh.config")
        Path(config).write_text(
            "Include %s\n\nHost kiln lima-kiln\n  Hostname 127.0.0.1\n  Port 2222\n"
            "  ProxyJump stale-jump\n  ProxyCommand nc %%h %%p\n"
            % yo.state.user_ssh_cfg()
        )
        for alias in ("kiln", "lima-kiln"):
            with self.subTest(alias=alias):
                resolved = subprocess.run(
                    ["ssh", "-F", config, "-G", alias],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.splitlines()
                keywords = dict(line.split(" ", 1) for line in resolved)
                self.assertEqual(keywords["hostname"], HOST)
                self.assertEqual(keywords["port"], "2222")
                self.assertNotIn("proxyjump", keywords)
                self.assertNotIn("proxycommand", keywords)

    def test_the_included_file_starts_with_the_hook_naming_the_derived_name(self):
        self.written(URL)
        hook = Path(yo.state.user_ssh_cfg()).read_text().splitlines()[0]
        self.assertTrue(
            hook.startswith("Match originalhost lima-kiln,kiln exec "), hook
        )
        self.assertIn(" _ensure-forwards kiln; exit 1", hook)


@needs_tool("ssh")
class TestUp(RemoteCase):
    def setUp(self):
        super().setUp()
        self.reach_through_the_home_ssh_config()

    def test_up_attaches_this_device_to_the_box_and_touches_no_hypervisor(self):
        code, _, said = run(["-m", URL, "up"])
        self.assertEqual((code, said), (0, PINNED_NOTICE))
        self.assertEqual(
            Path(self.instance(), "known_hosts").read_text(),
            "lima-kiln ssh-ed25519 %s\n" % HOST_BLOB,
        )
        self.assertEqual(
            Path(self.instance(), "operator.pub").read_text(),
            yo.agent.public_key_line(KEY_BLOB) + "\n",
        )
        self.assertIn(
            [HERDR, "machine", "add", "kiln", "--label", "kiln"], self.ssh.herdr_calls
        )
        self.assertEqual(
            self.ssh.specs(),
            wanted_specs()[:1]
            + [
                "[%s]:[%s]"
                % (
                    yo.AWS_BROKER_GUEST_SOCK,
                    os.path.join(self.instance(), "aws-broker", "guest.sock"),
                )
            ],
        )
        self.assertEqual(self.banners_read, [(HOST, 2222)])

    def test_the_first_attach_says_the_fingerprints_it_pinned_and_a_later_one_says_nothing(
        self,
    ):
        self.assertEqual(run(["-m", URL, "up"])[2], PINNED_NOTICE)
        self.assertEqual(run(["-m", URL, "up"]), (0, "", ""))

    def test_a_host_key_that_is_no_base64_is_refused_and_the_attach_is_undone(self):
        self.ssh.host_keys = "ssh-ed25519 AAAAC3abc== root@kiln\n"
        code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertIn("host key is not valid base64", err)
        self.assertFalse(os.path.exists(self.instance()), "it left the box recorded")

    def test_the_operators_key_is_private_and_written_again_only_when_it_differs(self):
        self.assertEqual(run(["-m", URL, "up"])[0], 0)
        path = os.path.join(self.instance(), "operator.pub")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        before = os.stat(path)
        self.assertEqual(run(["-m", URL, "up"])[0], 0)
        after = os.stat(path)
        self.assertEqual(
            (after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns)
        )

    def test_up_that_the_box_does_not_answer_changes_nothing_and_names_the_hosts_command(
        self,
    ):
        for banner, said in (
            (
                yo.unlock.NoBanner("no ssh banner: Connection refused"),
                "no ssh banner: Connection refused",
            ),
            (INITRD, "its initrd answers"),
            ("lizard", "lizard"),
        ):
            with self.subTest(said=said):
                self.banner = banner
                code, _, err = run(["-m", URL, "up"])
                self.assertEqual(code, 1)
                self.assertIn("cannot reach %s:2222 (%s)" % (HOST, said), err)
                self.assertTrue(err.rstrip().endswith(yo.remote.host_remedy("up")), err)
                self.assertFalse(os.path.exists(self.instance()), "it recorded the box")

    def test_a_box_that_stops_answering_after_the_host_key_is_pinned_names_the_hosts_command(
        self,
    ):
        self.ssh.lost_after_pin = True
        code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertIn("cannot reach %s:2222 (" % HOST, err)
        self.assertIn("may not admit this device's login", err)
        self.assertTrue(err.rstrip().endswith(yo.remote.host_remedy("up")), err)
        self.assertFalse(os.path.exists(self.instance()), "it left the box recorded")

    def test_a_login_the_box_refuses_leaves_nothing_and_the_name_is_this_hosts_own(
        self,
    ):
        self.ssh.fails_on = "sh"
        code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertIn("could not fetch the guest's ssh host keys", err)
        self.assertFalse(os.path.exists(self.instance()), "it left the box recorded")
        self.assertEqual(yo.chosen_box("kiln"), (yo.LIMA, "kiln"))

    def test_an_interrupted_first_attach_is_not_undone_and_the_same_up_finishes_it(
        self,
    ):
        with mock.patch.object(yo.vm, "register_box", side_effect=KeyboardInterrupt):
            code, _, _ = run(["-m", URL, "up"])
        self.assertEqual(code, 130)
        self.assertEqual(Path(self.instance(), "remote").read_text(), URL + "\n")
        self.assertEqual(run(["-m", URL, "up"])[0], 0)

    def test_a_box_attached_before_stays_attached_when_a_later_attach_is_refused(self):
        self.recorded()
        self.ssh.fails_on = "sh"
        code, _, _ = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertEqual(Path(self.instance(), "remote").read_text(), URL + "\n")

    def test_a_refused_attach_that_cannot_be_undone_names_both_failures(self):
        self.ssh.fails_on = "sh"
        with mock.patch.object(
            yo.proc, "delete_tree", side_effect=yo.YoError("cannot delete the tree")
        ):
            code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertIn("could not fetch the guest's ssh host keys", err)
        undo = "; and undoing the attach failed: cannot delete the tree"
        self.assertTrue(err.rstrip().endswith(undo), err)

    def test_a_banner_of_a_kind_yo_has_no_word_for_is_no_box_that_answers(self):
        banner = yo.unlock.Banner("a kind from the future", "SSH-9.9")
        with mock.patch.object(yo.unlock, "endpoint_kind", return_value=banner):
            code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertIn("cannot reach %s:2222 (SSH-9.9)" % HOST, err)
        self.assertFalse(os.path.exists(self.instance()))

    def test_an_ssh_server_that_is_no_yolobox_is_refused_and_nothing_is_recorded(self):
        self.banner = "SSH-2.0-OpenSSH_10.6"
        code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 1)
        self.assertIn(
            "%s:2222 answers as an ssh server that is not a yolobox" % HOST, err
        )
        self.assertFalse(os.path.exists(self.instance()), "it recorded the host")
        self.assertEqual(self.ssh.herdr_calls, [])

    def test_a_box_recorded_for_another_host_is_not_re_pointed_by_up(self):
        self.recorded()
        other = "ssh://yolobox-kiln.other.example"
        code, _, err = run(["-m", other, "up"])
        self.assertEqual(code, 1)
        self.assertTrue(err.rstrip().endswith("yo -m kiln destroy --yes"), err)
        self.assertEqual(Path(self.instance(), "remote").read_text(), URL + "\n")

    def test_the_remedy_of_a_command_on_an_unattached_box_attaches_it(self):
        code, _, err = run(["-m", URL, "destroy"])
        self.assertEqual(code, 1)
        remedy = err.rstrip().rsplit("attach first: ", 1)[1]
        self.assertEqual(remedy, "yo -m %s up" % URL)
        self.assertEqual(run(remedy.split()[1:])[0], 0)
        self.assertEqual(run(["-m", URL, "destroy"])[0], 0)

    def test_a_size_flag_is_a_usage_error_since_the_hosts_yo_sizes_the_box(self):
        code, _, err = run(["-m", URL, "up", "--memory", "8"])
        self.assertEqual(code, 2)
        self.assertIn("size a box its host runs", err)
        self.assertFalse(os.path.exists(self.instance()))


@needs_tool("ssh")
class TestUpBeforeTheIncludeLine(RemoteCase):
    def test_the_remedy_it_prints_for_the_missing_include_line_attaches_again(self):
        code, _, err = run(["-m", URL, "up"])
        self.assertEqual(code, 0)
        remedy = "yo -m kiln up"
        self.assertIn("then run %s again:" % remedy, err)
        self.assertNotIn("bootstrap", err)
        self.assertNotIn(
            [HERDR, "machine", "add", "kiln", "--label", "kiln"], self.ssh.herdr_calls
        )
        self.reach_through_the_home_ssh_config()
        self.assertEqual(run(remedy.split()[1:])[0], 0)
        self.assertIn(
            [HERDR, "machine", "add", "kiln", "--label", "kiln"], self.ssh.herdr_calls
        )


class TestWhatOnlyTheHostDoes(RemoteCase):
    def test_each_command_is_refused_with_the_hosts_command_and_nothing_runs_or_is_written(
        self,
    ):
        for argv in (
            ["down"],
            ["bootstrap"],
            ["disk-grow", "20"],
            ["port", "80"],
            ["status"],
        ):
            with self.subTest(argv=argv):
                with mock.patch.object(
                    yo.proc, "run", side_effect=AssertionError("ran a tool")
                ):
                    code, out, err = run(["-m", URL] + argv)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(
                    err.rstrip().endswith(yo.remote.host_remedy(argv[0])), err
                )
                self.assertFalse(os.path.exists(self.instance()))

    def test_an_account_the_box_would_refuse_is_refused_before_anything_is_recorded(
        self,
    ):
        code, _, err = run(["-m", "ssh://agent@%s" % HOST, "destroy"])
        self.assertEqual(code, 2)
        self.assertIn("the user 'agent' is the box's agent account", err)
        self.assertFalse(os.path.exists(self.instance()))


@needs_tool("ssh")
class TestAnotherYoHoldsTheLock(RemoteCase):
    def test_the_refusal_names_only_the_commands_that_run_on_this_device(self):
        self.recorded()
        yo.set_box(*yo.chosen_box("kiln"))
        with box_lock_held_elsewhere():
            code, _, err = run(["-m", "kiln", "destroy", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn(
            "another yo is acting on kiln (yo -m kiln up, yo -m kiln destroy --yes "
            "or yo -m kiln _ensure-forwards (which an ssh to the box runs) holds "
            "its lock)",
            err,
        )


class TestARemoteBoxOnALinuxHostThatHoldsAForwardedAgent(RemoteCase):
    """`ssh -A device yo -m ssh://... up` on a Linux host without 1Password: the
    session's agent logs in to the box, and nothing of it reaches the box."""

    def setUp(self):
        super().setUp()
        self.linux = load_yo("yo_remote_linux_agent")
        self.addCleanup(unload_yo, "yo_remote_linux_agent")
        self.linux.config.HOST_PLATFORM = "linux"
        environment = mock.patch.dict(
            os.environ,
            {
                "SSH_AUTH_SOCK": "/forwarded/agent.sock",
                "SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        box, name = self.linux.chosen_box(URL)
        self.linux.set_box(box, name)

    def test_the_box_is_remote_on_a_host_that_takes_the_sessions_agent(self):
        self.assertIsInstance(self.linux.state.driver(), self.linux.RemoteDriver)
        self.assertFalse(self.linux.state.driver().forwards_op())

    def test_the_ssh_config_names_the_sessions_agent_for_both_blocks_never_its_path(
        self,
    ):
        os.makedirs(self.instance())
        self.linux.sshconfig.write_ssh_config()
        text = Path(self.linux.state.ssh_cfg()).read_text()
        self.assertEqual(text.count('  IdentityAgent "SSH_AUTH_SOCK"\n'), 2)
        self.assertNotIn("/forwarded/agent.sock", text)
        self.assertIn("  Hostname %s\n" % HOST, text)

    def test_the_operators_master_declares_the_aws_forward_alone(self):
        (declared,) = self.linux.sshx.reverse_forwards()
        self.assertEqual(declared[0], "AWS broker")
        guest_side = "[%s]:" % self.linux.AWS_BROKER_GUEST_SOCK
        self.assertTrue(declared[1].startswith(guest_side), declared)

    def test_yo_ssh_reads_the_sessions_agent_and_forwards_none(self):
        self.assertEqual(
            self.linux.sshx.forward_agent_opts(), ["-o", "IdentityAgent=SSH_AUTH_SOCK"]
        )


class TestThePlaceThatActsOnTheVmIsNotHere(RemoteCase):
    def test_a_remote_box_has_no_hypervisor_to_reach_for(self):
        self.recorded()
        yo.set_box(*yo.chosen_box("kiln"))
        with self.assertRaisesRegex(yo.YoError, "reached the hypervisor of kiln"):
            yo.state.hypervisor()


@needs_tool("ssh")
class TestEnsureForwards(RemoteCase):
    def setUp(self):
        super().setUp()
        self.recorded()

    def test_the_hook_opens_the_master_and_declares_both_forwards_for_a_recorded_name(
        self,
    ):
        code, _, err = run([yo.ENSURE_FORWARDS_COMMAND, "kiln"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(self.ssh.specs()), 2)

    def test_a_box_out_of_reach_is_judged_at_its_own_address_never_by_the_local_remedy(
        self,
    ):
        self.ssh.reachable = False
        self.banner = yo.unlock.NoBanner("no ssh banner: Connection refused")
        code, _, err = run([yo.ENSURE_FORWARDS_COMMAND, "kiln"])
        self.assertEqual(code, 1)
        (line,) = err.splitlines()
        self.assertTrue(line.startswith("yo: forwards not set up: cannot reach "), line)
        self.assertNotIn("yo -m kiln up", line)
        self.assertEqual(self.banners_read, [(HOST, 2222)])


class TestACommandNeedsTheBoxAttached(RemoteCase):
    def test_every_command_but_up_refuses_an_address_nothing_attached_and_writes_nothing(
        self,
    ):
        for argv in (
            ["destroy"],
            ["destroy", "--yes"],
            ["gc"],
            ["aws-check"],
            ["ssh", "true"],
        ):
            with self.subTest(argv=argv):
                with (
                    mock.patch.object(
                        yo.proc, "run", side_effect=AssertionError("ran a tool")
                    ),
                    mock.patch.object(
                        yo.proc, "exec_process", side_effect=AssertionError("exec")
                    ),
                ):
                    code, out, err = run(["-m", URL] + argv)
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    "yo: kiln is not attached on this device at this address; "
                    "attach first: yo -m %s up\n" % URL,
                )
                self.assertFalse(os.path.exists(self.instance()))
                self.assertFalse(os.path.exists(os.path.join(self.home, INSTANCES_DIR)))

    def test_an_address_that_differs_from_the_recorded_one_in_its_port_is_not_attached(
        self,
    ):
        self.recorded()
        code, _, err = run(["-m", "ssh://alice@%s:2223" % HOST, "destroy"])
        self.assertEqual(code, 1)
        self.assertIn("attach first: yo -m ssh://alice@%s:2223 up" % HOST, err)
        self.assertEqual(Path(self.instance(), "remote").read_text(), URL + "\n")

    def test_an_address_recorded_for_another_host_names_the_command_that_frees_the_name(
        self,
    ):
        self.recorded()
        code, _, err = run(["-m", "ssh://yolobox-kiln.other.example", "destroy"])
        self.assertEqual(code, 1)
        self.assertTrue(err.rstrip().endswith("yo -m kiln destroy --yes"), err)


@needs_tool("ssh")
class TestARemedyOfARemoteBoxRunsOnItsHost(RemoteCase):
    def setUp(self):
        super().setUp()
        self.recorded()
        self.ssh.reachable = False

    def test_a_box_out_of_reach_asks_whether_it_is_up_on_its_host_not_here(self):
        code, _, err = run(["-m", "kiln", "gc"])
        self.assertEqual(code, 1)
        self.assertIn("is it up? ssh -A HOST yo -m INSTANCE status", err)
        self.assertNotIn("yo -m kiln status", err)

    def test_a_box_waiting_in_its_initrd_is_unlocked_on_its_host_not_here(self):
        self.banner = INITRD
        code, _, err = run([yo.ENSURE_FORWARDS_COMMAND, "kiln"])
        self.assertEqual(code, 1)
        (line,) = err.splitlines()
        self.assertTrue(
            line.endswith("; unlock it with: ssh -A HOST yo -m INSTANCE up"), line
        )
        self.assertNotIn("yo -m kiln up", line)


class TestARemedyThatActsOnARemoteBoxNamesItsHostsYo(RemoteCase):
    def setUp(self):
        super().setUp()
        self.recorded()
        yo.set_box(*yo.chosen_box("kiln"))

    def test_building_the_box_is_the_hosts_bootstrap_not_this_devices(self):
        message = yo.sshx.not_bootstrapped_message()
        self.assertTrue(
            message.endswith("build it with: ssh -A HOST yo -m INSTANCE bootstrap"),
            message,
        )

    def test_recreating_the_box_destroys_and_builds_it_on_its_host(self):
        chain = yo.state.recreate_chain()
        self.assertTrue(
            chain.endswith(
                "ssh -A HOST yo -m INSTANCE destroy --yes && "
                "ssh -A HOST yo -m INSTANCE bootstrap"
            ),
            chain,
        )
        self.assertNotIn("yo -m kiln", chain)


class TestARemedyThatStartsStopsOrGrowsTheBoxNamesItsHostsYo(FakeHome):
    """The remedies of the commands that run only where the VM does. A box on
    another host never reaches them (its hypervisor is on its host), so the box
    here is a Lima one whose hints say where such a command runs."""

    HOST_YO = "ssh -A HOST yo -m INSTANCE"

    def setUp(self):
        super().setUp()
        hints = yo.LIMA.hints._replace(box_yo=self.HOST_YO)
        patcher = mock.patch.object(yo.LIMA, "hints", hints)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_size_flag_on_a_box_that_runs_is_met_by_the_hosts_down_and_up(self):
        running = yo.VmStatus(yo.VmState.RUNNING, "Running")
        refusal = yo.vm.started_box_refusal(running, yo.Size(8, None, None), "up")
        self.assertTrue(
            refusal.endswith(
                "stop it and start it at that size: %s down && %s up --memory 8"
                % (self.HOST_YO, self.HOST_YO)
            ),
            refusal,
        )

    def test_the_warning_before_an_encrypting_boot_names_the_hosts_up_and_this_devices_gc(
        self,
    ):
        warning = yo.vm.in_place_encryption_warning()
        self.assertIn("until %s up reports" % self.HOST_YO, warning)
        self.assertIn("yo gc --deep --yes first shrinks the work", warning)

    def test_a_box_stuck_in_its_initrd_is_finished_and_stopped_by_the_host(self):
        initrd = proved_initrd(yo.SshFacts(60022, "op", "/k", "none", yo.LOOPBACK))
        refusal = yo.vm.initrd_down_refusal(initrd)
        self.assertIn(
            "Finish the boot with %s up, then %s down." % (self.HOST_YO, self.HOST_YO),
            refusal,
        )

    def test_the_status_of_a_full_disk_names_the_hosts_disk_grow_and_this_devices_gc(
        self,
    ):
        status = yo.status.GuestStatus("rootfs_full=yes\n")
        (line,) = [
            line
            for line in yo.status.guest_lines(status, {})
            if line.text.startswith("disk: WARNING")
        ]
        self.assertIn("reclaim with: yo gc --deep --yes", line.text)
        self.assertIn(
            "raise the ceiling with: %s disk-grow <GiB>" % self.HOST_YO, line.text
        )

    def test_a_down_refused_for_the_lock_is_run_again_where_the_vm_is(self):
        with box_lock_held_elsewhere():
            with self.assertRaises(yo.YoError) as busy:
                yo.vm.cmd_down(None)
        self.assertTrue(
            busy.exception.message.endswith("then run %s down again" % self.HOST_YO),
            busy.exception.message,
        )

    def test_a_root_growth_that_failed_is_finished_by_the_hosts_disk_grow(self):
        with (
            mock.patch.object(yo.vm, "vm_up", return_value=lambda: b"key"),
            mock.patch.object(yo.vm, "require_encrypted_root"),
            mock.patch.object(yo.guest, "guest_root_usage"),
            mock.patch.object(
                yo.vm, "grow_mapping_and_filesystem", side_effect=yo.YoError("failed")
            ),
            yo.box_lock(wait=True) as held,
            self.assertRaises(yo.YoError) as failed,
        ):
            yo.vm.grow_disk(held, yo.vm.DiskGrowth(50, 50))
        self.assertEqual(
            failed.exception.message,
            "failed\nrun %s disk-grow 50 to finish" % self.HOST_YO,
        )

    def test_an_operator_that_never_answers_is_looked_into_by_the_hosts_status(self):
        with (
            mock.patch.object(yo.LIMA, "ssh_facts", return_value=LIMA_FACTS),
            mock.patch.object(
                yo.unlock, "probe_operator", return_value=(yo.SshOutcome.REFUSED, "")
            ),
            mock.patch.object(
                yo.unlock,
                "vm_is_running",
                return_value=yo.VmStatus(yo.VmState.RUNNING, "Running"),
            ),
            VirtualClock(),
            self.assertRaises(yo.YoError) as stuck,
        ):
            yo.unlock.wait_for_operator()
        self.assertTrue(
            stuck.exception.message.endswith("— %s status" % self.HOST_YO),
            stuck.exception.message,
        )

    def test_the_status_of_a_locked_or_unreachable_box_names_the_hosts_up(self):
        self.assertTrue(
            yo.status.initrd_disk_line(True).endswith("; %s up" % self.HOST_YO)
        )
        self.assertTrue(
            yo.status.initrd_disk_line(False).endswith("with: %s up" % self.HOST_YO)
        )
        report = yo.ui.Report()
        with mock.patch.object(yo.ui, "out"):
            yo.status.report_stage(report, yo.unlock.Stage(yo.BootStage.NONE, ""))
        self.assertIn("start it with: %s up" % self.HOST_YO, " ".join(report.warnings))


@needs_tool("ssh")
class TestDestroy(RemoteCase):
    def setUp(self):
        super().setUp()
        self.recorded()
        self.ssh.herdr_machines = ["kiln"]

    def test_without_yes_it_lists_the_registration_and_says_the_box_is_untouched(self):
        code, out, err = run(["-m", "kiln", "destroy"])
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[0], "Destroying kiln would:")
        self.assertIn("  - delete directory ~/%s/kiln" % INSTANCES_DIR, lines)
        self.assertIn("  - delete the herdr machine kiln", lines)
        self.assertIn(
            "Only this device's registration of kiln is removed; the box itself is untouched.",
            out,
        )
        self.assertNotIn("Everything on", out)
        self.assertTrue(os.path.isdir(self.instance()))

    def test_the_operators_master_is_closed_before_its_directory_goes(self):
        self.ssh.master_up = True
        _, out, _ = run(["-m", "kiln", "destroy"])
        self.assertIn("  - close the operator's ssh master", out.splitlines())
        run(["-m", "kiln", "destroy", "--yes"])
        self.assertFalse(self.ssh.master_up)

    def test_with_yes_the_instance_directory_and_the_herdr_machine_go(self):
        code, _, err = run(["-m", "kiln", "destroy", "--yes"])
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(os.path.exists(self.instance()))
        self.assertIn([HERDR, "machine", "remove", "m1"], self.ssh.herdr_calls)
        self.assertEqual(yo.chosen_box("kiln"), (yo.LIMA, "kiln"))


if __name__ == "__main__":
    unittest.main()
