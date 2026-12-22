"""Agreement between files that cannot import each other, and repo-wide rules.

facts.json is the one spelling of every literal yo, the box and the scripts
share. Some files are static and read by a tool that knows nothing of it, so a
change to one side alone fails here instead of on a user's box.

Tools whose absence skips tests: git (the tracked-file tests), ssh.
"""

import ast
import collections
import re
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

import shell_harness
from shell_harness import FACTS, REPO, require_tool
from world import LIMA_CONFIG
from yolobox_cli import agent, libvirt, lima

PKG = REPO / "yolobox_cli"
YOLOBOX_YAML = REPO / "lima" / "yolobox.yaml"
DOMAIN_XML = REPO / "libvirt" / "domain.xml"
HOST_SETUP = REPO / "linux" / "host-setup.sh"
HOOK = REPO / "linux" / "yolobox-libvirt-hook.sh"
HOST_NFT = REPO / "linux" / "yolobox-host.nft"
HOST_UNIT = REPO / "linux" / "yolobox-host.service"
EGRESS_NFT = REPO / "nix" / "egress" / "yolobox-egress.nft"
VERIFY_WORKFLOW = REPO / ".github" / "workflows" / "verify.yml"


def found(pattern, text, what):
    """The first group of the one match of `pattern` in `text`."""
    matches = re.findall(pattern, text, re.M)
    assert len(matches) == 1, "%s: want one match of %r, got %r" % (
        what,
        pattern,
        matches,
    )
    return matches[0]


def uncommented(path: Path) -> str:
    """The file's text without its `#` comment lines (nix, systemd units)."""
    return "\n".join(
        line
        for line in path.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )


class TestGuestSubcommandsMatchTheCaseTable(unittest.TestCase):
    def test_yo_and_the_guest_script_name_the_same_subcommands(self):
        yo = "\n".join(p.read_text() for p in sorted(PKG.glob("*.py")))
        invoked = set(re.findall(r'\[\s*HELPER,\s*"([a-z-]+)"', yo))
        # The guest's AWS config runs `<helper> aws-creds <profile>` itself.
        invoked.update(re.findall(r"credential_process = %s ([a-z-]+) %s", yo))
        script = (REPO / "nix" / "guest" / "yolobox-guest.sh").read_text()
        main = script[script.index("\nmain() {") :]
        table = main[main.index('case "${sub}" in') : main.index("\n    *)")]
        labels = set(re.findall(r"^    ([a-z-]+)\)", table, re.M))
        self.assertTrue(invoked)
        # A person runs `rebuild` inside the box; yo never does.
        self.assertEqual(invoked, labels - {"rebuild"})


def yaml_scalar(value):
    value = value.strip().strip('"')
    if value in ("true", "false"):
        return value == "true"
    if value.isdigit():
        return int(value)
    if value.startswith("["):
        return [int(number) for number in re.findall(r"\d+", value)]
    return value


def yaml_block(key):
    """The lines indented under lima/yolobox.yaml's one top-level `key:` line."""
    return found(
        r"^%s:\n((?:(?:[ \t#].*)?\n)*)" % key, YOLOBOX_YAML.read_text(), key
    ).splitlines()


def yaml_entries(key):
    """The block under `key:` as a list of the mappings its `- ` items open."""
    entries = []
    for line in yaml_block(key):
        name, colon, value = line.strip().partition(":")
        if name.startswith("- "):
            entries.append({})
            name = name[2:].strip()
        if colon and entries and not name.startswith("#"):
            entries[-1][name] = yaml_scalar(value)
    return entries


class TestLimaYamlStatesTheFacts(unittest.TestCase):
    """lima reads lima/yolobox.yaml once, at creation, and knows nothing of
    facts.json or of yo's constants."""

    def test_lima_mirrors_only_dev_ports_onto_the_host_loopback(self):
        rules = yaml_entries("portForwards")
        # lima takes the first matching rule, so the order is the setting.
        self.assertEqual(rules, LIMA_CONFIG["portForwards"])
        for rule in rules:
            self.assertEqual(rule.get("hostIP", "127.0.0.1"), "127.0.0.1", rule)
        # Login tools take an OAuth callback or an ephemeral port, and a UDP
        # one collides with the host's Tailscale (41641) or its DHCP (68).
        never = [
            ("tcp", p) for p in (1, 1023, 1455, 8085, 18000, 49152, 54545, 65535)
        ] + [("udp", p) for p in (1, 68, 1024, 41641, 49151, 65535)]
        for proto, port in never:
            with self.subTest(proto=proto, port=port):
                first = next(
                    rule
                    for rule in rules
                    if rule.get("proto") == proto
                    and rule.get("guestPortRange", [1, 65535])[0] <= port
                    and port <= rule.get("guestPortRange", [1, 65535])[1]
                )
                self.assertTrue(first.get("ignore"), first)

    def test_the_settings_that_leak_the_host_into_the_guest_are_pinned_off(self):
        text = YOLOBOX_YAML.read_text()
        for key, value in (
            ("mounts", "[]"),
            ("vmType", "vz"),
            ("propagateProxyEnv", "false"),
        ):
            with self.subTest(key=key):
                given = re.findall(r"^%s:[ \t]*(.*?)[ \t]*$" % key, text, re.M)
                self.assertEqual(given, [value])
        ssh = [line.strip() for line in yaml_block("ssh")]
        self.assertIn("loadDotSSHPubKeys: false", ssh)
        self.assertIn("overVsock: false", ssh)
        self.assertIn("localPort: %d" % FACTS["ssh_local_port"], ssh)
        self.assertEqual(
            [line.strip() for line in yaml_block("user") if line.strip()],
            ["uid: %d" % FACTS["operator_uid"]],
        )

    def test_the_x86_64_image_is_the_libvirt_seed(self):
        (image,) = [i for i in yaml_entries("images") if i.get("arch") == "x86_64"]
        self.assertEqual(image["digest"], "sha512:" + libvirt.SEED_SHA512)
        self.assertEqual(image["location"].rsplit("/", 1)[1], libvirt.SEED_NAME)


def shell_value(path, name):
    """`NAME="value"` or `readonly NAME="${SEAM:-value}"` in a shell script."""
    return found(
        r'^(?:readonly )?%s="(?:\$\{\w+:-)?([^"}]+)\}?"$' % name,
        path.read_text(),
        path.name,
    )


def address_set(path, rule):
    """The addresses of the one `{ a, b }` set `rule` matches in an nft file."""
    return {a.strip() for a in found(rule, path.read_text(), path.name).split(",")}


class TestLinuxHostFilesStateTheFacts(unittest.TestCase):
    """The domain template, the passt hook, host-setup.sh and the host table
    are static files libvirt, systemd and nft read on a host where nothing
    renders facts.json into them."""

    def test_the_domain_gives_the_guest_lima_s_address_plan_and_nic(self):
        domain = DOMAIN_XML.read_text()
        route = found(r"<route [^>]*gateway='([^']+)'", domain, "domain.xml")
        address = found(r"<ip [^>]*address='([^']+)'", domain, "domain.xml")
        self.assertEqual((route, address), (FACTS["gateway"], FACTS["guest_addr"]))
        # systemd names a PCI NIC enp<bus>s<slot> (function 0 has no suffix).
        bus, slot = found(
            r"<address type='pci' domain='0x0+' bus='0x([0-9a-f]+)'"
            r" slot='0x([0-9a-f]+)' function='0x0'/>\s*</interface>",
            domain,
            "domain.xml",
        )
        self.assertEqual("enp%ds%d" % (int(bus, 16), int(slot, 16)), FACTS["guest_nic"])

    def test_the_shell_scripts_spell_the_facts(self):
        for script, names in (
            (HOOK, "VM_USER PASST_DIR DOMAIN_NS"),
            (HOST_SETUP, "VM_USER PASST_DIR"),
        ):
            for name in names.split():
                with self.subTest(script=script.name, name=name):
                    self.assertEqual(shell_value(script, name), FACTS[name.lower()])
        # The resolver host-setup.sh judges is the one the preflight judges.
        for name in ("RESOLV_CONF", "RESOLV_CONF_TYPE"):
            with self.subTest(name=name):
                fact = FACTS["host_" + name.lower()]
                self.assertEqual(shell_value(HOST_SETUP, name), fact)
        self.assertIn("xmlns:yolobox='%s'" % FACTS["domain_ns"], DOMAIN_XML.read_text())

    def installed_to(self, name):
        """Where host-setup.sh puts the file it names `name`."""
        conf_dir = shell_value(HOST_SETUP, "CONF_DIR")
        return shell_value(HOST_SETUP, name).replace("$CONF_DIR", conf_dir)

    def test_the_host_table_judges_the_vm_account_and_is_the_file_its_unit_loads(self):
        rule = 'meta skuid "%s" goto vm' % FACTS["vm_user"]
        self.assertIn(rule, HOST_NFT.read_text())
        dest = self.installed_to("NFT_DEST")
        self.assertEqual(Path(dest).name, HOST_NFT.name)
        self.assertIn("ExecStart=/usr/sbin/nft -f %s\n" % dest, HOST_UNIT.read_text())

    def test_the_passt_rule_is_applied_from_outside_the_initrd_copied_dirs(self):
        dest = self.installed_to("PASST_TMPFILES")
        # dracut copies /etc/tmpfiles.d into the initrd, which has no qemu account.
        self.assertFalse(dest.startswith("/etc/tmpfiles.d/"), dest)
        self.assertIn(
            "ExecStart=/usr/bin/systemd-tmpfiles --create %s\n" % dest,
            HOST_UNIT.read_text(),
        )

    def test_the_host_table_blocks_what_the_guest_table_blocks(self):
        """A guest that deletes its own table is still kept off the same ranges."""
        for family, extra in (("ip", set()), ("ip6", {"::1"})):
            with self.subTest(family=family):
                host = address_set(
                    HOST_NFT, r"^\s*%s daddr \{ ([^}]*) \} reject$" % family
                )
                guest = address_set(
                    EGRESS_NFT, r"^define private_%s = \{ ([^}]*) \}$" % family
                )
                self.assertEqual(host, guest | extra)

    def test_the_guest_table_lets_dns_reach_the_gateway_only(self):
        dns = r"^\s*ip daddr (\S+) (?:udp|tcp) dport 53 accept$"
        self.assertEqual(
            set(re.findall(dns, EGRESS_NFT.read_text(), re.M)), {FACTS["gateway"]}
        )


class TestNixAgreesWithFacts(unittest.TestCase):
    def test_every_fact_base_nix_writes_into_etc_lies_under_etc(self):
        # base.nix strips "/etc/", which leaves a path elsewhere whole.
        keys = re.findall(
            r'lib\.removePrefix "/etc/" facts\.(\w+)',
            (REPO / "nix" / "base.nix").read_text(),
        )
        self.assertTrue(keys)
        for key in keys:
            with self.subTest(key=key):
                self.assertTrue(FACTS[key].startswith("/etc/"), FACTS[key])

    def test_nix_gives_each_sshd_the_banner_word_yo_tells_it_apart_by(self):
        nix = "\n".join(uncommented(path) for path in tracked("*.nix"))
        marks = [key for key in FACTS if key.endswith("_ssh_banner_mark")]
        self.assertTrue(marks)
        for key in marks:
            with self.subTest(key=key):
                rendered = r"VersionAddendum(?: | = )\$?\{?facts\.%s\b" % key
                self.assertEqual(len(re.findall(rendered, nix)), 1)


class TestPackagersPatchLiteralsConfigHoldsOnce(unittest.TestCase):
    def test_every_text_nix_and_brew_rewrite_is_one_line_of_config(self):
        # brew's inreplace does not fail on a miss: a reformatted literal would
        # ship a brew yo that reports "dev".
        nix = (REPO / "nix" / "pkgs" / "yolobox.nix").read_text()
        brew = (REPO / "homebrew" / "yolobox.rb").read_text()
        patched = re.findall(r"--replace-fail '([^']+)' ['\"]", nix) + re.findall(
            r"inreplace [^,]+, '([^']+)'", brew
        )
        self.assertGreaterEqual(len(patched), 5, patched)
        lines = (PKG / "config.py").read_text().splitlines()
        for literal in patched:
            with self.subTest(literal=literal):
                self.assertEqual(lines.count(literal), 1)


class TestVerifyWorkflowCoversTheScripts(unittest.TestCase):
    def test_every_shell_script_of_the_repo_is_shellchecked(self):
        listed = found(
            r"^\s+run: shellcheck (.+)$", VERIFY_WORKFLOW.read_text(), "verify.yml"
        )
        self.assertEqual(
            sorted(listed.split()),
            sorted(str(path.relative_to(REPO)) for path in tracked("*.sh")),
        )

    def test_every_script_package_the_box_exposes_is_built_by_ci(self):
        exposed = set()
        for path in (REPO / "nix").glob("*.nix"):
            exposed.update(
                re.findall(r"system\.build\.(yolobox\w+) =", uncommented(path))
            )
        step = found(
            r"(?s)name: Build the shellchecked script packages\n(.*?)(?=\n      - name:|\n {6}#|\Z)",
            VERIFY_WORKFLOW.read_text(),
            "verify.yml",
        )
        self.assertTrue(exposed)
        self.assertEqual(set(re.findall(r"system\.build\.(yolobox\w+)", step)), exposed)


class TestFailClosedPieces(unittest.TestCase):
    """A table that stopping its unit could remove leaves the box open."""

    def test_the_guest_egress_unit_has_no_stop_hook_and_the_network_requires_it(self):
        egress = uncommented(REPO / "nix" / "egress.nix")
        self.assertNotIn("ExecStop", egress)
        self.assertRegex(
            egress,
            r"systemd\.services\.dhcpcd = \{[^}]*requires = \[ unit \]",
        )
        self.assertRegex(
            egress, r"systemd\.services\.dhcpcd = \{[^}]*after = \[ unit \]"
        )
        self.assertRegex(egress, r'before = \[ "network-pre\.target"')

    def test_a_release_checks_the_token_and_the_commit_before_the_tag_moves(self):
        workflow = uncommented(VERIFY_WORKFLOW.with_name("release.yml"))
        steps = (
            "git push --dry-run",
            'stamp_of "$main_sha" "$built"',
            'stamp_of "$main_sha" "$tag_sha"',
            "git push origin HEAD:main",
            'git push --force origin "refs/tags/${TAG}"',
            "gh release upload",
        )
        places = [workflow.index(step) for step in steps]
        self.assertEqual(places, sorted(places))

    def test_the_host_table_unit_has_no_stop_hook_and_libvirt_requires_it(self):
        unit = uncommented(HOST_UNIT)
        self.assertNotIn("ExecStop", unit)
        self.assertRegex(unit, r"(?m)^RequiredBy=virtqemud\.service$")


class TestPinnedActionsNameTheirFullTag(unittest.TestCase):
    def test_every_action_is_a_sha_with_its_full_tag(self):
        # A bare major (`# v7`) names a tag its owner moves, so nobody can tell
        # which release the SHA is.
        uses = [
            (path.name, action, rest)
            for path in sorted((REPO / ".github" / "workflows").glob("*.yml"))
            for action, rest in re.findall(
                r"^\s*(?:- )?uses: (\S+)(.*)$", path.read_text(), re.M
            )
            if not action.startswith("./")
        ]
        self.assertTrue(uses)
        for workflow, action, rest in uses:
            with self.subTest(workflow=workflow, action=action):
                self.assertRegex(action, r"^[^@\s]+@[0-9a-f]{40}$")
                self.assertRegex(rest, r"^ # v\d+\.\d+\.\d+$")


def tracked(*patterns):
    """The tracked files (with the untracked ones git does not ignore) that
    match `patterns`, as paths."""
    require_tool("git")
    listing = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--cached", "--others"]
        + ["--exclude-standard", *patterns],
        capture_output=True,
        text=True,
    )
    # A tree unpacked from `git archive` (a box's copy) has no index to list.
    require_tool(
        "git",
        have=listing.returncode == 0,
        why="needs a git checkout (git ls-files: %s)" % listing.stderr.strip(),
    )
    return [REPO / name for name in listing.stdout.split()]


def logical_lines(path):
    """(number, line) per line of the file, a line that ends in `|` or `\\`
    joined with the next, so a pipe split across lines reads as one."""
    joined, start, lines = "", None, []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        start = start or number
        stripped = line.rstrip()
        if stripped.endswith("\\") or stripped.endswith("|"):
            joined += stripped.rstrip("\\") + " "
            continue
        lines.append((start, joined + line))
        joined, start = "", None
    return lines


def shell_code(line):
    """The line without a trailing `# comment` (a `#` after a blank)."""
    return re.split(r"(?:^|\s)#", line, maxsplit=1)[0]


class TestScriptsKeepTheirResultsHonest(unittest.TestCase):
    """Shell idioms that turn a failure into a wrong answer."""

    def offenders(self, pattern):
        return [
            "%s:%d: %s" % (path.relative_to(REPO), number, line.strip())
            # Nix strings and the workflows' run blocks are shell too.
            for path in tracked("*.sh", "*.nix", ".github/workflows/*.yml")
            for number, line in logical_lines(path)
            if re.search(pattern, shell_code(line))
        ]

    def test_no_script_pipes_into_grep_q(self):
        # grep -q exits at its first match, the producer dies of SIGPIPE, and
        # under pipefail a present thing reads as missing.
        self.assertEqual(self.offenders(r"\|\s*grep\s(?:[^|;&]*\s)?-[A-Za-z]*q"), [])

    def test_no_mktemp_result_is_assigned_inside_another_command(self):
        # Nested in another $( ), or after local/export, its failure is lost
        # and the variable holds an empty path that a later rm deletes from.
        nested = r"\$\([^)]*\$\(\s*mktemp\b"
        declared = r"\b(?:local|export|readonly|declare)\s+[^=\s]+=\"?\$\(\s*mktemp\b"
        self.assertEqual(self.offenders(nested), [])
        self.assertEqual(self.offenders(declared), [])


def calls(source):
    """(function, call) for every call in the module, by the name of the
    innermost def around it ("<module>" at the top level)."""
    seen = []

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, child.name)
            else:
                if isinstance(child, ast.Call):
                    seen.append((function, child))
                walk(child, function)

    walk(ast.parse(source), "<module>")
    return seen


def called_name(call):
    """`open`, `os.open`, `X.search`: the dotted name a call is made through.
    A receiver that is no name (`Path(p).open`) is left empty: `.open`."""
    parts, node = [], call.func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    parts.append(node.id if isinstance(node, ast.Name) else "")
    return ".".join(reversed(parts))


def call_arg(call, index, keyword):
    """The call's argument at `index`, or its `keyword` one; None for neither."""
    if len(call.args) > index:
        return call.args[index]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def writes_by_mode(mode):
    """Whether an open's mode writes: a literal with w, a, x or +, or any mode
    that is not a literal, which nothing here can read."""
    if mode is None:
        return False
    if not isinstance(mode, ast.Constant) or not isinstance(mode.value, str):
        return True
    return bool(set(mode.value) & set("wax+"))


# Each writes its target in place, never through a sibling and a rename.
COPIES = {
    "shutil.copy",
    "shutil.copy2",
    "shutil.copyfile",
    "shutil.copyfileobj",
    "shutil.copytree",
    "shutil.move",
}
OS_OPEN_WRITE_FLAGS = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"}


def opens_for_writing(call):
    name = called_name(call)
    if name in ("open", "io.open", "os.fdopen"):
        return writes_by_mode(call_arg(call, 1, "mode"))
    if name == "os.open":
        flags = call_arg(call, 1, "flags")
        named = {n.attr for n in ast.walk(flags) if isinstance(n, ast.Attribute)}
        literal = isinstance(flags, (ast.Attribute, ast.BinOp))
        return bool(named & OS_OPEN_WRITE_FLAGS) or not literal
    if name.endswith(".open"):
        # Path.open(mode): the mode comes first.
        return writes_by_mode(call_arg(call, 0, "mode"))
    return (
        name in COPIES
        or name.endswith((".write_text", ".write_bytes"))
        or name in ("tempfile.mkstemp", "tempfile.NamedTemporaryFile")
    )


class TestFilesAreWrittenWhole(unittest.TestCase):
    """Every file another process or a later run reads is written through
    proc.atomic_file, so no reader ever sees half of it."""

    ALLOWED = {
        # The chokepoint itself: its temporary file and the descriptor it
        # writes through.
        ("proc.py", "atomic_file"): 2,
        # A lock file: its content is never read, only its flock.
        ("common.py", "held_flock"): 1,
        # The broker's log, a stream the broker appends to while it runs.
        ("aws-broker", "reopen"): 1,
        # ssh's own log (-E) of the agent's login, which ssh appends to and yo
        # reads once ssh has exited.
        ("sshx.py", "broken_agent_login"): 1,
        # /dev/null, for the daemon's standard streams.
        ("aws-broker", "serve"): 1,
        # The broker's lock, held open for life and written through that descriptor.
        ("aws-broker", "main"): 1,
        # A download's file, written into the staging directory that no reader
        # sees: the staged tree lands by rename, whole, after the stream ends.
        ("cp.py", "write_file"): 3,
    }

    def test_no_file_is_opened_for_writing_outside_atomic_file(self):
        sources = {p.name: p.read_text() for p in sorted(PKG.glob("*.py"))}
        sources["aws-broker"] = (REPO / "aws-broker").read_text()
        writes = collections.Counter(
            (name, function)
            for name, text in sources.items()
            for function, call in calls(text)
            if opens_for_writing(call)
        )
        self.assertEqual(dict(writes), self.ALLOWED)

    def test_every_way_to_open_for_writing_is_seen(self):
        # The scanner above is only as good as the forms it recognises.
        for source, writing in (
            ("open(p, mode)", True),
            ("Path(p).open('w')", True),
            ("os.open(p, flags)", True),
            ("shutil.move(a, b)", True),
            ("Path(p).write_text(t)", True),
            ("tempfile.mkstemp()", True),
            ("open(p, 'rb')", False),
            ("os.open(p, os.O_RDONLY)", False),
        ):
            with self.subTest(source=source):
                call = ast.parse(source, mode="eval").body
                self.assertEqual(opens_for_writing(call), writing)


class TestTheHarnessKeepsTestsOffTheOperatorsBox(unittest.TestCase):
    """Every test runs under shell_harness's scratch $HOME, so none reaches the
    operator's real 1Password agent, ~/.ssh, ~/.lima or ~/.local/state."""

    REAL = Path(shell_harness.REAL_HOMES[0])

    @staticmethod
    def outcome(body):
        """The failures and errors of a one-test case that runs `body`."""

        class Case(unittest.TestCase):
            def test(self):
                body()

        result = unittest.TestResult()
        Case("test").run(result)
        return [text for _, text in result.failures + result.errors]

    def test_reaching_the_real_home_fails_the_test(self):
        sock = Path(lima.LIMA.op_sock()).relative_to(shell_harness.SCRATCH_HOME)
        for reach in (
            lambda: agent.luks_key(str(self.REAL / sock)),
            lambda: (self.REAL / ".ssh" / "config").read_text(),
        ):
            with self.assertRaises(shell_harness.RealHomeTouched):
                reach()

    def test_a_thread_that_reaches_the_real_home_fails_its_test(self):
        def body():
            thread = threading.Thread(
                target=lambda: (self.REAL / ".ssh" / "config").read_text()
            )
            # The thread's traceback is not the point; the test's verdict is.
            with mock.patch("sys.stderr"):
                thread.start()
                thread.join()

        (failure,) = self.outcome(body)
        self.assertIn("a thread reached the real home", failure)

    def test_neither_bash_nor_ssh_reaches_the_account_databases_home(self):
        case = shell_harness.ShellCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        script = case.tmp / "tilde.sh"
        script.write_text("echo ~\n")
        self.assertEqual(
            case.run_bash(script).stdout, shell_harness.SCRATCH_HOME + "\n"
        )
        # ssh takes ~ from the account database, so only -F keeps it off ~/.ssh.
        require_tool("ssh")
        refused = subprocess.run(["ssh", "-G", "x"], capture_output=True, text=True)
        self.assertEqual(refused.returncode, 97)
        self.assertIn("ssh without -F reads the real ~/.ssh", refused.stderr)

    def test_a_skip_whose_tool_is_on_path_fails_under_ci(self):
        def reason(forbid, tools, have=None):
            with mock.patch.object(shell_harness, "FORBID_SKIP", forbid):
                return shell_harness.missing_tool_reason(tools, have)

        with self.assertRaisesRegex(AssertionError, "the probe that judged it"):
            reason(True, "sh", have=False)
        self.assertEqual(reason(False, "sh", have=False), "needs sh")
        self.assertEqual(reason(True, "lizard-yo-test"), "needs lizard-yo-test")
        self.assertIsNone(reason(True, "sh"))

    def test_every_test_module_loads_the_harness(self):
        # A module that reaches no harness runs, alone, under the real $HOME.
        tests = REPO / "tests"
        imports = {
            path.stem: {
                node.module if isinstance(node, ast.ImportFrom) else alias.name
                for node in ast.walk(ast.parse(path.read_text()))
                if isinstance(node, (ast.Import, ast.ImportFrom))
                for alias in node.names
            }
            for path in tests.glob("*.py")
        }
        reach = {"shell_harness"}
        grew = True
        while grew:
            grew = False
            for name, modules in imports.items():
                if name not in reach and modules & reach:
                    reach.add(name)
                    grew = True
        unguarded = sorted(
            name for name in imports if name.startswith("test_") and name not in reach
        )
        self.assertEqual(unguarded, [])


if __name__ == "__main__":
    unittest.main()
