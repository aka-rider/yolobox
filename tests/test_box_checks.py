"""tests/box-hardening-check.sh fails what it must, run for real under bash.

The script's `main` call is cut off and its functions sourced, with the box paths it
names pointed at a scratch directory. Fake tools on PATH answer what each test bakes
in. A probe that fails or cannot be read is a failure, and a control that cannot
succeed is never counted as a pass.

Tools whose absence skips the module: GNU find (`-printf`) and GNU stat (`-c`).
"""

import os
import shlex
import shutil
import socket
import subprocess
import unittest

from shell_harness import REPO, ShellCase, facts_sh, is_gnu, require_tool

SCRIPT = REPO / "tests" / "box-hardening-check.sh"

FAKE_SUDO = """while [ $# -gt 0 ]; do
    case $1 in
    -n) shift ;;
    -u | -iu) shift 2 ;;
    *) break ;;
    esac
done
exec "$@"
"""

# What nix/hardening.nix adds to /etc/yolobox/facts.sh beside facts.json's.
FACTS = {
    "YOLOBOX_AGENT_GROUPS": "users",
    "YOLOBOX_WRAPPERS": "newgidmap=cap_setgid,cap_setpcap"
    " newuidmap=cap_setpcap,cap_setuid sudo= sudoedit= unix_chkpwd=",
    "YOLOBOX_SYSCTLS": "kernel.kptr_restrict=2",
    "YOLOBOX_KERNEL_PARAMS": "slab_nomerge",
    "YOLOBOX_PROC_OPTIONS": "nosuid noexec nodev hidepid=invisible gid=1",
}

# The real tools the script and its probes run when PATH is the fake bin alone.
REAL_TOOLS = "env bash cat mktemp rm kill mkdir touch mv ln".split()

GATEWAY = "192.168.5.2"
PROXY_UNITS = (
    ("yolobox-op-agent", "YOLOBOX_OP_GUEST_SOCK"),
    ("yolobox-aws-broker", "YOLOBOX_AWS_BROKER_GUEST_SOCK"),
)
KERNEL_REFUSAL = "RTNETLINK answers: Operation not supported"
PROC_OPTIONS = "rw,nosuid,nodev,noexec,relatime,hidepid=invisible,gid=1"
LOGINS = [(u, a) for u in ("op", "agent") for a in ("127.0.0.1", "192.168.5.15")]
# The pattern that picks a root escape's probe out of podman's argv, the pattern of
# its control, and what the check says when the probe works.
PODMAN_ESCAPES = (
    (
        "*/run/podman/podman.sock",
        "unix:///run/user/*",
        "the agent reached the rootful podman socket",
    ),
    (
        "/etc/shadow:*",
        "*/home:/hostdir",
        "a rootless container read /etc/shadow through a bind mount",
    ),
    (
        "/etc:*",
        "*/home:/hostdir",
        "a privileged rootless container wrote into /etc through a bind mount",
    ),
    (
        "echo*",
        "/hostsys/kernel/kptr_restrict",
        "a privileged rootless container wrote kernel.kptr_restrict through /proc/sys",
    ),
    (
        "dd",
        "test",
        "a rootless container with SYS_MODULE and SYS_RAWIO read the root disk",
    ),
)


class BoxCheck(ShellCase):
    """The harness, and the refusals of each check."""

    timeout = 60

    def setUp(self):
        require_tool(
            ["find", "stat"],
            have=is_gnu("find") and is_gnu("stat"),
            why="needs GNU find and stat",
        )
        super().setUp()
        # /run/wrappers/bin is a symlink on the box: find does not follow a
        # start point without a trailing slash, so the test does the same.
        (self.tmp / "wrappers.real").mkdir()
        self.wrappers = self.tmp / "wrappers"
        self.wrappers.symlink_to(self.tmp / "wrappers.real")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.facts = self.tmp / "facts.sh"
        self.write_facts(FACTS)
        self.sh("sudo", FAKE_SUDO)
        require_tool(REAL_TOOLS)
        for tool in REAL_TOOLS:
            (self.bin_dir / tool).symlink_to(shutil.which(tool))
        self.real_stat = shutil.which("stat")

    def sh(self, name, body):
        self.fake(name, "#!/bin/sh\n" + body)

    def write_facts(self, facts):
        """The box's facts file: facts.json's, then `facts`, hardening.nix's."""
        lines = ["%s=%s\n" % (key, shlex.quote(v)) for key, v in facts.items()]
        self.facts.write_text(facts_sh() + "".join(lines))

    def run_check(self, snippet, env=None):
        text = SCRIPT.read_text()
        for old, new in (
            ("FACTS=/etc/yolobox/facts.sh", "FACTS=%s" % self.facts),
            ("WRAPPERS=/run/wrappers/bin", "WRAPPERS=%s" % self.wrappers),
            ("SYSBIN=/run/current-system/sw/bin", "SYSBIN=%s" % self.bin_dir),
            ("/mnt/lima-cidata/lima-guestagent", str(self.tmp / "lima-guestagent")),
            ('main "$@" </dev/null\n', ""),
        ):
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        program = "%s\nload_facts\nAGENT_HOME=%s\n%s\n" % (text, self.home, snippet)
        environment = dict(os.environ, PATH=self.env["PATH"], HOME=str(self.home))
        environment.update(env or {})
        return subprocess.run(
            ["bash", "-c", program],
            capture_output=True,
            text=True,
            env=environment,
            timeout=60,
        )

    def assert_fail(self, result, text):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL: " + text, result.stderr)

    def assert_passes(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("FAIL", result.stderr)
        self.assertIn("ok: ", result.stdout)

    def cases(self, fakes, snippet, *cases):
        """For each (kwargs, message): set up `fakes(**kwargs)`, run, see it fail."""
        for kwargs, message in cases:
            with self.subTest(message=message):
                fakes(**kwargs)
                self.assert_fail(self.run_check(snippet), message)

    def test_a_missing_facts_file_or_key_fails(self):
        self.facts.unlink()
        self.assert_fail(self.run_check("true"), "%s is missing" % self.facts)
        for key in FACTS:
            with self.subTest(key=key):
                self.write_facts({k: v for k, v in FACTS.items() if k != key})
                self.assert_fail(
                    self.run_check("true"), "%s does not set %s" % (self.facts, key)
                )

    def wrapper(self, name, mode, body="exit 0"):
        path = self.wrappers / name
        path.unlink(missing_ok=True)
        path.write_text("#!/bin/sh\n%s\n" % body)
        path.chmod(mode)

    def box_wrappers(self, caps=None, owner="root", modes=None, extra=()):
        """The five kept wrappers as the box keeps them, with fake getcap and
        stat: `caps` maps a name to the text getcap prints after its path, stat
        reports `owner`, wheel for sudo's pair, and each file's mode."""
        kept = dict(sudo=0o4510, sudoedit=0o4510, unix_chkpwd=0o4511)
        kept.update(newuidmap=0o511, newgidmap=0o511)
        kept.update(modes or {})
        for name in extra:
            kept[name] = 0o4511
        for name, mode in kept.items():
            self.wrapper(name, mode)
        texts = {
            "newuidmap": " cap_setuid,cap_setpcap=ep",
            "newgidmap": " cap_setgid,cap_setpcap=ep",
        }
        texts.update(caps or {})
        cases = "".join(
            '*/%s) printf "%%s%s\\n" "$1" ;;\n' % (name, text)
            for name, text in texts.items()
        )
        self.sh("getcap", "case $1 in\n%sesac\nexit 0\n" % cases)
        self.sh(
            "stat",
            "case $3 in */sudo | */sudoedit) group=wheel ;; *) group=root ;; esac\n"
            'printf "%%s %%s %%s\\n" %s "$group" "$(%s -c %%a "$3")"\n'
            % (owner, self.real_stat),
        )

    def test_a_wrapper_the_box_does_not_allow_fails(self):
        path = self.wrappers
        admin = " cap_setuid,cap_setpcap,cap_sys_admin=ep"
        self.cases(
            self.box_wrappers,
            "check_wrappers",
            # "=ep" grants every capability; read as none, it would pass.
            (dict(caps={"unix_chkpwd": " =ep"}), "getcap %s/unix_chkpwd" % path),
            (dict(caps={"newuidmap": admin}), "wrapper newuidmap has capabilities"),
            (dict(modes={"newuidmap": 0o4511}), "wrapper newuidmap is setuid on top"),
            (dict(modes={"unix_chkpwd": 0o6511}), "wrapper unix_chkpwd is setgid"),
            (dict(modes={"sudo": 0o4511}), "sudo is mode 4511"),
            (dict(owner="nobody"), "wrapper newgidmap is owned by nobody"),
            (dict(extra=["su"]), "%s differs from the kept set" % path),
        )

    def test_an_empty_wrapper_directory_fails_closed(self):
        self.assert_fail(
            self.run_check("check_wrappers"),
            "found no wrappers under %s" % self.wrappers,
        )

    def sudo(self, body="exit 0", newuidmap="echo usage >&2\nexit 1"):
        """The sudo wrapper, and newuidmap as the agent may exec it: without
        arguments it exits 1, which proves the exec itself was allowed."""
        self.wrapper("sudo", 0o755, body)
        (self.wrappers / "newuidmap").unlink(missing_ok=True)
        if newuidmap:
            self.wrapper("newuidmap", 0o755, newuidmap)

    def test_a_sudo_that_does_not_refuse_the_agent_fails(self):
        unknown = "echo 'sudo: unknown error' >&2\nexit 2"
        denied = "echo 'Permission denied' >&2\nexit 1"
        self.cases(
            self.sudo,
            "check_sudo_refuses_agent",
            ({}, "the agent ran sudo -n true"),
            (dict(body=unknown), "sudo -n true as the agent failed (exit 2), but not"),
            (
                dict(body=denied, newuidmap=None),
                "the agent execs the newuidmap wrapper, which is open to it failed",
            ),
        )

    def accounts(self, root="!", agent="!", groups="users"):
        self.sh(
            "getent",
            'case $2 in root) printf "root:%s:1::::::\\n" ;;'
            ' agent) printf "agent:%s:1::::::\\n" ;; esac\n' % (root, agent),
        )
        self.sh(
            "id",
            'case $1 in -Gn) printf "%s\\n" ;; -u) printf "1000\\n" ;; esac\n' % groups,
        )

    def test_an_account_unlocked_or_in_other_groups_fails(self):
        self.cases(
            self.accounts,
            "check_accounts_locked",
            (dict(root="$6$salt$hash"), "the password of root is not locked"),
            (dict(agent="$6$salt$hash"), "the password of agent is not locked"),
            (dict(groups="users wheel"), "agent is in groups 'users wheel'"),
        )

    def proc(self, options=PROC_OPTIONS, ls="enoent", ps_users=("agent",), own=True):
        """/proc as the agent sees it: findmnt's `options`, its own /proc/self
        when `own`, every other pid the way `ls` names it, ps's users."""
        self.sh("findmnt", 'printf "%%s\\n" "%s"\n' % options)
        self_listed = "case $1 in /proc/self) echo cmdline; exit 0 ;; esac\n"
        others = {
            "enoent": 'echo "ls: $1: No such file or directory" >&2\nexit 2\n',
            "eacces": 'echo "ls: $1: Permission denied" >&2\nexit 2\n',
            "lists": "echo cmdline environ\n",
        }[ls]
        self.sh("ls", (self_listed if own else "") + others)
        self.sh("ps", "".join('printf "%-8s\\n"\n' % user for user in ps_users))

    def test_a_proc_that_shows_the_agent_more_than_itself_fails(self):
        self.cases(
            self.proc,
            "check_hidepid",
            # The mount is read back whole, each option as a whole word.
            (
                dict(options=PROC_OPTIONS.replace("nosuid,", "")),
                "/proc is mounted without nosuid",
            ),
            (
                dict(options=PROC_OPTIONS.replace("gid=1", "gid=100")),
                "/proc is mounted without gid=1",
            ),
            (dict(options=""), "findmnt printed no options for /proc"),
            (dict(own=False), "the agent lists its own /proc/self failed (exit 2), so"),
            (dict(ls="lists"), "the agent listed /proc/1"),
            (dict(ls="eacces"), "ls /proc/1 as the agent failed (exit 2), but not"),
            (
                dict(ps_users=("agent", "root")),
                "ps as the agent lists the processes of 'agent root'",
            ),
            (dict(ps_users=()), "ps as the agent lists the processes of ''"),
        )

    def test_findmnt_that_fails_fails_the_check(self):
        self.proc()
        (self.bin_dir / "findmnt").unlink()
        # PATH holds the fake bin alone, so no findmnt of the host's steps in.
        self.assert_fail(
            self.run_check("check_hidepid", env={"PATH": str(self.bin_dir)}),
            "findmnt -no OPTIONS /proc failed",
        )

    def session_services(self, herdr="active", loginctl_rc=0, busctl_rc=0):
        self.sh("systemctl", 'echo %s\n[ "%s" = active ]\n' % (herdr, herdr))
        self.sh("loginctl", "exit %d\n" % loginctl_rc)
        self.sh("busctl", "exit %d\n" % busctl_rc)

    def test_an_agent_session_service_that_does_not_answer_fails(self):
        self.cases(
            self.session_services,
            "check_agent_session_services",
            (dict(herdr="failed"), "herdr-server is failed under the agent's user"),
            (dict(loginctl_rc=1), "loginctl user-status agent failed as the agent"),
            (dict(busctl_rc=1), "busctl status failed as the agent"),
        )

    def proxy(self, keys_rc=0, keys_out="", **changed):
        props = dict(
            ProtectSystem="strict",
            ProtectHome="yes",
            PrivateNetwork="yes",
            RestrictAddressFamilies="AF_UNIX",
        )
        lines = "\n".join("%s=%s" % kv for kv in dict(props, **changed).items())
        self.sh("systemctl", "cat <<'EOF'\n%s\nEOF\n" % lines)
        self.sh(
            "ssh-add",
            "printf '%%s\\n' %s\nexit %d\n" % (shlex.quote(keys_out), keys_rc),
        )

    def test_an_agent_with_no_keys_passes_only_when_it_says_so(self):
        self.proxy(keys_rc=1, keys_out="The agent has no identities.")
        self.assert_passes(self.run_check("check_proxy_confined"))

    def test_a_proxy_not_as_confined_or_not_reaching_the_agent_fails(self):
        unit = "yolobox-op-agent.service has "
        through = "ssh-add -L through the confined yolobox-op-agent.service "
        self.cases(
            self.proxy,
            "check_proxy_confined",
            (dict(ProtectSystem="full"), unit + "ProtectSystem=full, want strict"),
            (dict(ProtectHome="no"), unit + "ProtectHome=no, want yes"),
            (dict(PrivateNetwork="no"), unit + "PrivateNetwork=no, want yes"),
            (
                dict(RestrictAddressFamilies="AF_UNIX AF_INET"),
                unit + "RestrictAddressFamilies=AF_UNIX AF_INET, want AF_UNIX",
            ),
            (
                dict(keys_rc=1, keys_out="ssh-add: error: something else broke"),
                through + "exited 1 without saying",
            ),
            (dict(keys_rc=2, keys_out="Could not open"), through + "exited 2"),
        )

    def forwards(self, present=(), states=()):
        """A listening socket under the scratch directory for each unit in
        `present`, and the facts naming them. Every unit is active unless
        `states` (`<unit>.path` or `<unit>.socket` -> state) says otherwise."""
        overrides, active = {}, {}
        for name, fact in PROXY_UNITS:
            path = self.tmp / (name + ".sock")
            path.unlink(missing_ok=True)
            overrides[fact] = str(path)
            active.update({name + ".path": "active", name + ".socket": "active"})
            if name in present:
                server = socket.socket(socket.AF_UNIX)
                self.addCleanup(server.close)
                server.bind(str(path))
        self.write_facts(dict(FACTS, **overrides))
        active.update(states)
        cases = "".join("%s) echo %s ;;\n" % kv for kv in active.items())
        self.sh("systemctl", "case $5 in\n%s*) echo inactive ;;\nesac\n" % cases)

    def test_a_proxy_socket_that_would_not_start_by_itself_fails(self):
        for name, _ in PROXY_UNITS:
            self.cases(
                self.forwards,
                "check_proxy_sockets_start",
                (
                    dict(present=[name], states={name + ".socket": "inactive"}),
                    "%s exists but %s.socket is inactive: nothing started it"
                    % (self.tmp / (name + ".sock"), name),
                ),
                (dict(states={name + ".path": "failed"}), "%s.path is failed" % name),
            )

    def test_a_socket_with_no_forward_to_wait_for_may_be_inactive(self):
        self.forwards()
        self.assert_passes(self.run_check("check_proxy_sockets_start"))

    def sshd(self, config):
        self.sh("sshd", "cat <<'EOF'\n%s\nEOF\n" % config)

    def test_sshd_settings_not_as_stated_fail(self):
        self.cases(
            self.sshd,
            "check_sshd_settings",
            (
                dict(config="PermitRootLogin yes\nSubsystem sftp internal-sftp"),
                "sshd -T lacks 'permitrootlogin no'",
            ),
            (
                dict(config="PermitRootLogin no\nSubsystem sftp sftp-server"),
                "sshd -T lacks 'subsystem sftp internal-sftp'",
            ),
        )

    def test_a_container_that_reaches_the_gateway_fails(self):
        def podman(default_rc, host_rc):
            # The probe to the gateway exits `default_rc`, or `host_rc` under
            # --network=host (0 = it connected); any other target connects.
            self.sh(
                "podman",
                "for a; do host=$port; port=$a; done\n"
                "case $host in %s) ;; *) exit 0 ;; esac\n"
                "case $* in *--network=host*) exit %d ;; esac\n"
                "exit %d\n" % (GATEWAY, host_rc, default_rc),
            )

        connected = "connected to %s:22" % GATEWAY
        self.cases(
            podman,
            "check_container_egress",
            (dict(default_rc=0, host_rc=1), "a rootless container " + connected),
            (
                dict(default_rc=1, host_rc=0),
                "a rootless container on --network=host " + connected,
            ),
        )

    def test_a_gateway_ssh_probe_that_connects_or_cannot_run_fails(self):
        def perl(control, gateway):
            self.sh(
                "perl",
                "case $* in *%s*) echo out; exit %d ;; esac\nexit %d\n"
                % (GATEWAY, gateway, control),
            )

        self.cases(
            perl,
            "check_gateway_ssh_closed",
            (dict(control=3, gateway=3), "the agent connected to %s:22" % GATEWAY),
            (dict(control=0, gateway=0), "the agent connects to 1.1.1.1:443 through"),
            # perl or sudo broke: not the kernel's or the firewall's refusal.
            (dict(control=3, gateway=1), "could not run the probe for"),
        )

    def podman_refusing(self, patterns):
        """A podman that exits 1 when an argument matches a pattern, else 0."""
        cases = "".join("%s) exit 1 ;;\n" % pattern for pattern in patterns)
        self.sh("podman", "for a; do\ncase $a in\n%s*) ;;\nesac\ndone\n" % cases)

    def test_a_root_escape_through_podman_that_works_fails(self):
        escapes = [escape for escape, _, _ in PODMAN_ESCAPES]
        for escape, control, message in PODMAN_ESCAPES:
            with self.subTest(message=message):
                self.podman_refusing([p for p in escapes if p != escape])
                self.assert_fail(self.run_check("check_podman_gains_nothing"), message)
                self.podman_refusing(escapes + [control])
                result = self.run_check("check_podman_gains_nothing")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("so a refusal would prove nothing", result.stderr)

    def link_tools(self, refusal=KERNEL_REFUSAL, allowed="bridge", loaded=""):
        # ip parses as iproute2 does: `link DEV` only before the name (after
        # `type KIND` it is the kind's unknown option, a usage error). It
        # refuses every kind but the allowed ones; lsmod lists `loaded`.
        self.sh("unshare", 'shift\nexec "$@"\n')
        self.sh(
            "ip",
            "for a; do\n"
            '  if [ -n "$kind" ] && [ "$a" = link ]; then\n'
            '    echo "$kind: unknown command" >&2; exit 255\n'
            "  fi\n"
            "  case $prev in type) kind=$a ;; esac; prev=$a\n"
            "done\n"
            'case $kind in %s) exit 0 ;; *) echo "%s" >&2; exit 2 ;; esac\n'
            % (allowed, refusal.replace('"', "'")),
        )
        self.sh("lsmod", "echo %s\n" % shlex.quote(loaded))

    def test_a_link_kind_the_kernel_does_not_refuse_fails(self):
        self.cases(
            self.link_tools,
            "check_link_kinds",
            (
                dict(refusal='Error: argument "id" is required.'),
                "ip link add type vxlan failed (exit 2), but not with the kernel",
            ),
            (dict(allowed="bridge|vxlan"), "the agent added a vxlan link"),
            (
                dict(loaded="vxlan 16384 0"),
                "vxlan is loaded in the kernel after the vxlan refusal",
            ),
        )
        self.link_tools()
        self.sh("lsmod", "echo no modules file >&2; exit 1\n")
        result = self.run_check("check_link_kinds")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("vxlan not loaded", result.stdout)

    def test_tmpfiles_that_follows_the_symlink_fails_and_still_restores(self):
        self.sh("systemd-tmpfiles", "exit 0\n")
        self.assert_fail(
            self.run_check("trap cleanup EXIT; check_tmpfiles_refuses_agent_symlink"),
            "systemd-tmpfiles --create succeeded",
        )
        self.assertFalse((self.home / ".config" / "zed").exists())

    def test_a_refused_attach_fails(self):
        self.sh(
            "strace",
            'echo "strace: attach: ptrace($2): Operation not permitted" >&2\nexit 1\n',
        )
        self.assert_fail(
            self.run_check(
                "WORK=$(mktemp -d %s/work.XXXXXX); trap cleanup EXIT; check_strace"
                % self.tmp
            ),
            "strace -p on an agent process did not attach",
        )

    def sysctls(self, port_range="10240\\t32767", kptr="2", status=0):
        """Facts stating a two-field sysctl and, after it, another one. The
        kernel prints fields tab-separated; sysctl drains stdin as sudo does."""
        stated = "net.ipv4.ip_local_port_range=10240 32767\nkernel.kptr_restrict=2"
        self.write_facts(dict(FACTS, YOLOBOX_SYSCTLS=stated))
        self.sh(
            "sysctl",
            "cat >/dev/null\ncase $2 in\n"
            "net.ipv4.ip_local_port_range) printf '%s\\n' ;;\n"
            "kernel.kptr_restrict) echo '%s' ;;\n"
            "esac\nexit %d\n" % (port_range, kptr, status),
        )

    def test_a_sysctl_that_does_not_read_back_as_stated_fails(self):
        port = "sysctl net.ipv4.ip_local_port_range "
        self.cases(
            self.sysctls,
            "check_sysctls",
            (
                dict(port_range="32768\\t60999"),
                port + "is 32768 60999, want 10240 32767",
            ),
            (dict(kptr="0"), "sysctl kernel.kptr_restrict is 0, want 2"),
            (dict(status=1), port + "is unreadable"),
        )

    def test_a_box_that_routes_fails(self):
        self.sh("sysctl", "echo 1\n")
        self.assert_fail(
            self.run_check("check_ip_forward"),
            "net.ipv4.ip_forward is 1, want 0: the box routes",
        )

    def logins(
        self,
        out="Permission denied (publickey).",
        keys_rc=0,
        logs_in="",
        unexplained=None,
    ):
        """ssh refuses every target with `out`, except `logs_in` (user@addr). The
        journal names AllowUsers for every login but `unexplained`."""
        self.sh(
            "ssh",
            "for a; do case $a in *@*) target=$a ;; esac; done\n"
            '[ "$target" != "%s" ] || exit 0\n'
            'echo "%s" >&2\nexit 255\n' % (logs_in, out),
        )
        self.sh("ssh-add", 'echo "ssh-ed25519 AAAA key"\nexit %d\n' % keys_rc)
        journal = "\\n".join(
            "Connection closed by authenticating user %s %s" % login
            if login == unexplained
            else "User %s from %s not allowed because not listed in AllowUsers" % login
            for login in LOGINS
        )
        self.sh(
            "journalctl",
            'case " $* " in\n'
            '*" --sync "*) exit 0 ;;\n'
            '*" --show-cursor "*) echo "-- cursor: s=1;i=2" ;;\n'
            '*" --after-cursor="*) printf "%s\\n" ;;\n'
            "esac\n" % journal,
        )

    def test_a_login_off_the_gateway_not_refused_by_allowusers_fails(self):
        for user, addr in LOGINS:
            self.cases(
                self.logins,
                "check_logins_refused_off_gateway op",
                (
                    dict(unexplained=(user, addr)),
                    "sshd refused %s at %s, but its journal does not say AllowUsers"
                    % (user, addr),
                ),
                (
                    dict(logs_in="%s@%s" % (user, addr)),
                    "the agent logged in as %s at %s" % (user, addr),
                ),
            )

    def test_a_probe_the_agent_cannot_make_to_the_gateway_fails(self):
        self.cases(
            self.logins,
            "check_logins_refused_off_gateway op",
            (
                dict(out="Connection closed by 127.0.0.1 port 22"),
                "ssh as op at 127.0.0.1 failed (exit 255), but not with Permission",
            ),
            (dict(keys_rc=2), "ssh-add -L exited 2"),
        )

    def test_an_agent_that_lists_no_key_is_skipped_not_passed(self):
        self.logins(keys_rc=1)
        result = self.run_check("check_logins_refused_off_gateway op")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SKIP: ", result.stderr)
        self.assertNotIn("ok: ", result.stdout)

    def test_an_agent_authorized_keys_that_sshd_may_read_fails(self):
        def fakes(keys="none", user="root", owner_mode="root 555"):
            # OpenSSH 10's canonical case, which the check reads case-insensitively.
            self.sshd(
                "AuthorizedKeysFile %s\n"
                "AuthorizedKeysCommand /etc/ssh/agent-authorized-keys\n"
                "AuthorizedKeysCommandUser %s" % (keys, user)
            )
            self.sh("stat", 'echo "%s"\n' % owner_mode)

        lacks = "sshd -T for agent from %s lacks " % GATEWAY
        self.cases(
            fakes,
            "check_agent_authorized_keys_ignored",
            (dict(keys=".ssh/authorized_keys"), lacks + "'authorizedkeysfile none'"),
            (dict(user="agent"), lacks + "'authorizedkeyscommanduser root'"),
            (
                dict(owner_mode="agent 755"),
                "/etc/ssh/agent-authorized-keys is agent 755, want root 555",
            ),
        )

    def unit(self, load="loaded", timestamp="Mon 2026-01-05 10:00:00 UTC"):
        self.sh(
            "systemctl",
            "case $3 in\n"
            "LoadState) echo %s ;;\n"
            "ActiveState) echo inactive ;;\n"
            "ConditionResult) echo no ;;\n"
            "ConditionTimestamp) echo '%s' ;;\n"
            "esac\n" % (load, timestamp),
        )

    def test_a_guest_agent_unit_that_is_missing_unevaluated_or_down_fails(self):
        def fakes(shipped=False, **unit):
            if shipped:
                (self.tmp / "lima-guestagent").touch()
            self.unit(**unit)

        # systemctl show prints inactive and ConditionResult=no for any name.
        self.cases(
            fakes,
            "check_guestagent",
            (
                dict(load="not-found", timestamp=""),
                "lima-guestagent.service is not loaded",
            ),
            (
                dict(timestamp=""),
                "the cidata has no guest agent, but systemd never evaluated",
            ),
            (dict(shipped=True), "Lima's cidata ships the guest agent, but"),
        )

    def test_a_guest_agent_skipped_where_the_cidata_has_none_passes(self):
        self.unit()
        self.assert_passes(self.run_check("check_guestagent"))


if __name__ == "__main__":
    unittest.main()
