"""The host tools yo runs, faked as one script.

World links each tool's name to a stub that imports this module from a cached
.pyc, and the tool is told by basename(argv[0]). The box's state is state.marshal
beside the stub, read and written under flock. Changes to the box are appended
to its `events`; steps.log names the calls that changed it, and argv.log keeps
every raw call for failure output.

Only the standard library is used, and the imports are kept small: each call is
a new interpreter, so `re` and `json` (which import it) are loaded only where a
tool prints JSON.
"""

import fcntl
import marshal
import os
import posixpath
import sys
import time

HERE = os.path.dirname(os.path.realpath(sys.argv[0]))
ARGV_LOG = os.path.join(HERE, "argv.log")
STEPS_LOG = os.path.join(HERE, "steps.log")

# Options of ssh(1) that take a value.
SSH_WITH_VALUE = tuple("-" + letter for letter in "BbcDEeFIiJLlmOoPpQRSWw")
STAGE_INITRD, STAGE_STAGE2, STAGE_SEED, STAGE_NONE = "initrd", "stage2", "seed", "none"
POWER_OFF, POWER_RUNNING, POWER_PAUSED, POWER_BROKEN = (
    "off",
    "running",
    "paused",
    "Broken",
)
# Each tool's word for a box's power, as the tool itself prints it.
LIMA_STATUS = {POWER_OFF: "Stopped", POWER_RUNNING: "Running", POWER_BROKEN: "Broken"}
VIRSH_STATE = {
    POWER_OFF: "shut off",
    POWER_RUNNING: "running",
    POWER_PAUSED: "paused",
    POWER_BROKEN: "crashed",
}
VM_LIBVIRT_URI = "qemu:///system"
VM_USER = "yolobox-vm"
VM_UID = 990
# What `ssh -O cancel` prints on stderr, with exit 0, for a forward its master lacks.
NOT_CARRIED = (
    "mux_client_forward: forwarding request failed: port not forwarded\n"
    "muxclient: master cancel forward request failed\n"
)
CHANGED = (
    "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
    "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
    "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
    "IT IS POSSIBLE THAT SOMEONE IS DOING SOMETHING NASTY!\n"
    "Host key verification failed.\n"
)
CHANGED_WARNING = CHANGED.split("Host key verification failed.")[0]
REFUSED = "ssh: connect to host %s port %d: Connection refused\n"
DENIED = "Permission denied (publickey).\n"
SSH_AGENT_LOGIN = "yolobox-agent-login"
OP_PROBE = "trap '' PIPE; exec ssh-add -l"
DF_SCRIPT = "df -h / && df -kP /"
FOREIGN_UID = 4321
FOREIGN_PID = 5555
# How often a waiting `limactl start` looks at the box, in real seconds.
POLL_SECONDS = 0.015
# The unlock helper's exit codes (facts.json unlock_exit_*).
EXIT_WRONG_KEY, EXIT_UNEXPECTED = 1, 6
GUEST_BUILT = "/nix/store/%s-system"
FAKE_REV = "a" * 40
FAKE_NARHASH = "sha256-" + "A" * 43 + "="

# The input of the ssh call being run, read by main() before the box lock is taken.
SESSION_INPUT = b""


class Exit(Exception):
    def __init__(self, code, out="", err=""):
        super().__init__(code)
        self.code = code
        self.out = out
        self.err = err


class Waiting:
    """A command that blocks. step(state) runs under the lock, again and again,
    until it returns an answer; in between the lock is free."""

    def __init__(self, step):
        self.step = step


def unknown(tool, argv):
    raise Exit(97, err="fake %s: no answer for %r\n" % (tool, argv))


def event(state, kind, **fields):
    state["events"].append(dict(fields, event=kind))


def split_options(argv, valued=(), stop_at_operand=False):
    """argv as ([(option, value)], operands). An option named in `valued` takes the
    rest of its word or the next word; any other option has the value True. Short
    options may share a word. With stop_at_operand, all after the first operand
    is operands, as ssh reads a remote command."""
    words, options, operands = list(argv), [], []
    while words:
        word = words.pop(0)
        if word == "--":
            return options, operands + words
        if word.startswith("--"):
            name, equals, value = word.partition("=")
            if not equals:
                value = words.pop(0) if name in valued else True
            options.append((name, value))
        elif word.startswith("-") and word != "-":
            for index in range(1, len(word)):
                name = "-" + word[index]
                if name in valued:
                    options.append((name, word[index + 1 :] or words.pop(0)))
                    break
                options.append((name, True))
        else:
            operands.append(word)
            if stop_at_operand:
                return options, operands + words
    return options, operands


def match_and_pop(state, key, tool, argv):
    """The first entry of state[key] for this call (tool, and a substring of its
    words), removed from the list, or None."""
    line = " ".join(argv)
    for index, entry in enumerate(state[key]):
        if entry["tool"] == tool and entry["match"] in line:
            return state[key].pop(index)
    return None


def owners_of_port(state):
    """Who listens on the box's port: the VM's own process, or a stranger."""
    if state["listener"] == "foreign":
        return FOREIGN_UID, FOREIGN_PID
    if state["power"] != POWER_RUNNING:
        return None
    return VM_UID, state["host_agent_pid"]


def boot(state):
    """The box comes up: a bootstrapped generation boots into its initrd, which
    asks for the disk's passphrase (the encryption, when the root is plain)."""
    state["power"] = POWER_RUNNING
    state["unit_failed"] = False
    state["booted"] = state["built"]
    if state["booted"] == "seed":
        state["stage"] = STAGE_SEED
        state["bootstrapped"] = False
        return
    state["bootstrapped"] = True
    state["stage"] = STAGE_INITRD
    state["ask_pending"] = not state["encrypting"]


def halt(state, kind):
    """Power the box off. A power-off while the root is being encrypted is recorded
    as such; the box keeps encrypting until its passphrase is given."""
    if state["encrypting"]:
        event(state, "power_cut_while_encrypting")
    state.update(power=POWER_OFF, stage=STAGE_NONE, ask_pending=False)
    state.update(master=False, forwards=[])
    event(state, kind)


def delete_box(state):
    state["exists"] = False
    if state["power"] != POWER_OFF:
        halt(state, "delete")
    else:
        event(state, "delete")


def start_box(state):
    boot(state)
    event(state, "start", stage=state["stage"])


def resize(state, memory, cpus):
    if (memory, cpus) != (state["memory"], state["cpus"]):
        state.update(memory=memory, cpus=cpus)
        event(state, "resize", memory=memory, cpus=cpus)


def grow_disk(state, size):
    """A volume takes a new size, recorded with the power the box had."""
    state["disk"] = size
    event(state, "disk_grow", gib=size >> 30, power=state["power"])


# ---------------------------------------------------------------- limactl


def lima_record(state):
    config = dict(state["lima_config"] or {})
    if isinstance(config.get("ssh"), dict):
        config["ssh"] = dict(config["ssh"], localPort=state["ssh_port"])
    record = {
        "name": state["name"],
        "status": state.get("lima_status", LIMA_STATUS[state["power"]]),
        "memory": state["memory"],
        "cpus": state["cpus"],
        "disk": state["disk"],
        "config": config,
    }
    if state["power"] != POWER_OFF:
        record["hostAgentPID"] = state["host_agent_pid"]
    if state.get("lima_errors"):
        record["errors"] = state["lima_errors"]
    for key in state.get("lima_omit", ()):
        del record[key]
    return record


def limactl(state, argv):
    valued = ("--timeout", "--memory", "--disk", "--cpus", "--set", "--format")
    options, operands = split_options(argv, valued)
    options, cmd = dict(options), operands[0]
    if cmd == "list":
        return limactl_list(state, options, operands[1:])
    if cmd == "start":
        start_box(state)
        return lima_start_check(state)
    if cmd == "stop":
        halt(state, "force_stop" if "--force" in options else "stop")
    elif cmd == "create":
        limactl_create(state, options)
    elif cmd == "edit":
        limactl_edit(state, options)
    elif cmd == "delete":
        delete_box(state)
    else:
        unknown("limactl", argv)
    return 0, "", ""


def limactl_list(state, options, names):
    """`list --json`, one JSON line for each instance (the box once it exists), and
    `list NAME`: its table row, or with --format {{.Disk}} its disk."""
    if names == [state["name"]] and "--json" not in options:
        if options.get("--format") == "{{.Disk}}":
            return 0, "%d\n" % state["disk"], ""
        row = state["name"], LIMA_STATUS[state["power"]]
        return 0, "NAME  STATUS\n%s  %s\n" % row, ""
    if names or "--json" not in options:
        unknown("limactl", ["list"] + names)
    import json

    listing = list(state.get("lima_neighbours", ()))
    if state["exists"]:
        listing.append(state.get("lima_listing", lima_record(state)))
    return 0, "".join(json.dumps(record) + "\n" for record in listing), ""


def lima_start_check(state):
    """`limactl start` returns once the box is in stage2 or the seed. It fails when
    the box is powered off or broken meanwhile, and it waits otherwise."""
    if state["power"] == POWER_OFF:
        return 1, "", "instance stopped while starting\n"
    if state["power"] == POWER_BROKEN:
        return 1, "", "instance is broken\n"
    if state["power"] == POWER_RUNNING and state["stage"] in (STAGE_STAGE2, STAGE_SEED):
        return 0, "", ""
    return Waiting(lima_start_check)


def limactl_create(state, options):
    if "--set" in options:
        setting, _, port = options["--set"].partition("=")
        if setting != ".ssh.localPort":
            unknown("limactl", ["create", "--set", options["--set"]])
        state["ssh_port"] = int(port)
    os.makedirs(os.path.join(os.environ["HOME"], ".lima", state["name"]), exist_ok=True)
    state.update(
        exists=True,
        power=POWER_OFF,
        stage=STAGE_NONE,
        memory=int(options.get("--memory", 4)) << 30,
        cpus=int(options.get("--cpus", 4)),
        disk=int(options.get("--disk", 40)) << 30,
    )
    event(state, "create")


def limactl_edit(state, options):
    if "--set" in options:
        # The one expression yo is tested to set: the mounts it refuses, cleared.
        if options["--set"] != ".mounts = []":
            unknown("limactl", ["edit", "--set", options["--set"]])
        state["lima_config"] = dict(state["lima_config"], mounts=[])
        event(state, "edit", expression=options["--set"])
    if "--disk" in options:
        grow_disk(state, int(options["--disk"]) << 30)
    if "--memory" in options or "--cpus" in options:
        memory = int(options.get("--memory", state["memory"] >> 30)) << 30
        resize(state, memory, int(options.get("--cpus", state["cpus"])))


# ---------------------------------------------------------------- virsh


def virsh(state, argv):
    options, operands = split_options(argv, ("-c", "--pool", "--format"))
    options = dict(options)
    if options.get("-c", VM_LIBVIRT_URI) != VM_LIBVIRT_URI:
        unknown("virsh", argv)
    cmd, args = operands[0], operands[1:]
    if cmd == "uri":
        return 0, VM_LIBVIRT_URI + "\n", ""
    if cmd == "version":
        return 0, virsh_version(state), ""
    others = state.get("others", {})
    if cmd == "list":
        every = "--all" in options
        names = []
        if state["exists"] and (every or state["power"] != POWER_OFF):
            names.append(state["domain"])
        names += [
            n for n in sorted(others) if every or others[n]["state"] != "shut off"
        ]
        return 0, "".join(name + "\n" for name in names), ""
    if cmd in ("dominfo", "dumpxml", "domstate"):
        return domain_query(state, others, cmd, args[-1])
    if cmd == "define":
        virsh_define(state, args[0])
    elif cmd == "undefine":
        delete_box(state)
    elif cmd == "start":
        start_box(state)
    elif cmd == "shutdown":
        if state["stage"] != STAGE_INITRD:
            halt(state, "stop")
    elif cmd == "destroy":
        halt(state, "force_stop")
    elif cmd.startswith("vol-"):
        return volumes(state, cmd, args)
    else:
        unknown("virsh", argv)
    return 0, "", ""


def virsh_version(state):
    return (
        "Using library: libvirt %s\n"
        "Running hypervisor: QEMU 9.0.0\n"
        "Running against daemon: %s\n"
        % (
            state.get("library_version", "12.2.0"),
            state.get("daemon_version", "12.2.0"),
        )
    )


def domain_query(state, others, cmd, name):
    """dominfo, dumpxml and domstate of the box's domain, or of one in
    state["others"]: its state word, its XML and its max memory in KiB, or the
    whole dominfo text when a test sets it."""
    if name in others:
        other = others[name]
        word, xml, info, kib = (
            other["state"],
            other.get("xml"),
            other.get("info"),
            other.get("kib"),
        )
    elif state["exists"] and name == state["domain"]:
        word = VIRSH_STATE.get(state["power"], state["power"])
        xml, info, kib = state["xml"], None, state["memory"] // 1024
    else:
        raise Exit(1, err="error: failed to get domain '%s'\n" % name)
    if cmd == "dumpxml":
        return 0, xml, ""
    if cmd == "domstate":
        return 0, word + "\n", ""
    return 0, info or "Name:           %s\nMax memory:     %d KiB\n" % (name, kib), ""


def virsh_define(state, path):
    """Define the domain from its XML, as libvirt keeps it: memory in KiB. Over an
    existing domain the uuid stays and the sizes are the new ones; the domain's
    power is not touched."""
    import xml.etree.ElementTree as ET

    with open(path) as handle:
        root = ET.fromstring(handle.read())
    element = root.find("memory")
    unit = {"KiB": 1, "MiB": 1024, "GiB": 1 << 20}[element.get("unit", "KiB")]
    memory = int(element.text) * unit * 1024
    cpus = int(root.findtext("vcpu"))
    element.set("unit", "KiB")
    element.text = str(memory // 1024)
    if state["exists"]:
        resize(state, memory, cpus)
        return
    state.update(
        xml=ET.tostring(root).decode(),
        domain=root.findtext("name"),
        exists=True,
        power=POWER_OFF,
        stage=STAGE_NONE,
        memory=memory,
        cpus=cpus,
    )
    event(state, "create")


def to_bytes(text):
    units = {"G": 1 << 30, "M": 1 << 20, "K": 1 << 10}
    if text[-1:] in units:
        return int(text[:-1]) * units[text[-1:]]
    return int(text)


def volumes(state, cmd, args):
    """The vol- commands. `args` start with the pool for vol-create-as and with the
    volume for the others."""
    store = state["volumes"]
    if cmd == "vol-list":
        rows = ["Name   Path", "----------"]
        rows += ["%s   /var/lib/libvirt/images/%s" % (name, name) for name in store]
        return 0, "\n".join(rows) + "\n", ""
    if cmd == "vol-create-as":
        volume, size = args[1], to_bytes(args[2])
        store[volume] = {"capacity": size, "allocation": 0}
        if volume.endswith(".qcow2"):
            state["disk"] = size
        return 0, "Vol %s created\n" % volume, ""
    name = args[0]
    if cmd == "vol-upload":
        store[name]["allocation"] = os.path.getsize(args[1])
    elif cmd == "vol-delete":
        del store[name]
    elif cmd == "vol-resize":
        grow_disk(state, to_bytes(args[1]))
        store[name]["capacity"] = state["disk"]
    elif cmd == "vol-info":
        info = (
            "Name:           %s\nCapacity:       %d bytes\nAllocation:     %d bytes\n"
        )
        sizes = store[name]["capacity"], store[name]["allocation"]
        return 0, info % ((name,) + sizes), ""
    else:
        unknown("virsh", [cmd] + args)
    return 0, "", ""


# ---------------------------------------------------------------- listeners


def lsof(state, argv):
    owner = owners_of_port(state)
    if owner is None:
        raise Exit(1)
    return 0, "p%d\n" % owner[1], ""


def ss(state, argv):
    owner = owners_of_port(state)
    if owner is None:
        return 0, "", ""
    line = "LISTEN 0 128 127.0.0.1:%d 0.0.0.0:* uid:%d ino:1234 sk:1\n"
    return 0, line % (state["ssh_port"], owner[0]), ""


def getfacl(state, argv):
    """The passt directory, granting the VM account write through the ACL mask, unless
    a test sets the listing."""
    if state.get("acl") is not None:
        return 0, state["acl"], ""
    return (
        0,
        "\n".join(
            [
                "# file: run/libvirt/qemu/passt",
                "# owner: qemu",
                "# group: qemu",
                "user::rwx",
                "user:%s:rwx\t#effective:rwx" % VM_USER,
                "group::r-x",
                "mask::rwx",
                "other::r-x",
                "",
            ]
        ),
        "",
    )


def systemctl(state, argv):
    if argv[:1] == ["is-active"]:
        return 0, "active\n", ""
    unknown("systemctl", argv)


def sysctl(state, argv):
    if argv[-1:] == ["hw.memsize"]:
        return 0, "%d\n" % (16 << 30), ""
    unknown("sysctl", argv)


def xorriso(state, argv):
    target = argv[argv.index("-o") + 1]
    with open(target, "wb") as handle:
        handle.write(b"fake-iso")
    return 0, "", ""


# ---------------------------------------------------------------- ssh


def parse_ssh(argv):
    """An ssh command line: `flags` (every option but -o), `o` (the -o pairs, keys
    lower-cased, the first value winning as ssh has it), the host and the remote
    command."""
    options, operands = split_options(argv, SSH_WITH_VALUE, stop_at_operand=True)
    if not operands:
        raise Exit(255, err="ssh: no host given\n")
    flags, o = {}, {}
    for name, value in options:
        if name == "-o":
            key, _, val = value.partition("=")
            o.setdefault(key.lower(), val)
        else:
            flags[name] = value
    user, at, host = operands[0].rpartition("@")
    if at:
        o.setdefault("user", user)
    return {"flags": flags, "o": o, "host": host, "remote": " ".join(operands[1:])}


def split_directive(line):
    """`Key value`, `Key=value` or `Key "quoted value"`, as ssh_config reads them:
    the key lower-cased, the value without its quotes."""
    cut = min((i for i, ch in enumerate(line) if ch in " =\t"), default=len(line))
    key, value = line[:cut].lower(), line[cut:].lstrip(" =\t")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return key, value


def config_for(p):
    """The options this login gets: the -F file's Host blocks, with the first value
    of each option winning, then the command line's -o pairs over all of them."""
    options = {}
    path = p["flags"].get("-F")
    if path and path != "/dev/null" and os.path.exists(path):
        with open(path) as handle:
            applies = False
            for raw in handle.read().splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                key, value = split_directive(line)
                if key == "host":
                    applies = any(
                        pattern in ("*", p["host"]) for pattern in value.split()
                    )
                elif applies:
                    options.setdefault(key, value)
    options.update(p["o"])
    return options


def remote_of(state, host):
    """The remote box's record when the login goes to its host, else None."""
    remote = state.get("remote")
    return remote if remote and host == remote["host"] else None


def reachable(state, host):
    """A stranger on the port answers any login; the VM answers once its sshd is up.
    A remote box answers by its own record."""
    remote = remote_of(state, host)
    if remote:
        return remote["reachable"]
    if state["listener"] == "foreign":
        return True
    return state["power"] == POWER_RUNNING and state["stage"] != STAGE_NONE


def presented_keys(state, host):
    """The (type, base64) host keys the port's sshd presents: the box's, a remote
    box's, or a stranger's while a foreign listener holds the port."""
    remote = remote_of(state, host)
    if remote:
        lines = remote["host_key_lines"]
    elif state["listener"] == "foreign":
        return [("ssh-ed25519", state["foreign_host_key"])]
    else:
        lines = state["host_key_lines"]
    keys = []
    for line in lines.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            keys.append((fields[0], fields[1]))
    return keys


def known_hosts_path(options):
    path = options.get("userknownhostsfile", "~/.ssh/known_hosts").split()[0]
    return os.path.join(os.environ["HOME"], path[2:]) if path.startswith("~/") else path


def host_key_gate(state, options, host):
    """OpenSSH's check of the presented key against the known_hosts file. A changed
    key is always refused; an unknown one is refused unless accept-new or no, which
    pin it (the file is appended, as ssh does; /dev/null pins nothing). Returns the
    warning ssh prints on stderr, which goes on with the login."""
    path = known_hosts_path(options)
    alias = options.get("hostkeyalias", host)
    strict = options.get("stricthostkeychecking", "ask")
    entries = {}
    if path != "/dev/null" and os.path.exists(path):
        with open(path) as handle:
            for line in handle.read().splitlines():
                fields = line.split()
                if len(fields) >= 3 and fields[0] == alias:
                    entries[fields[1]] = fields[2]
    presented = presented_keys(state, host)
    if any(kind in entries and entries[kind] != key for kind, key in presented):
        # StrictHostKeyChecking=no lets a changed key through, with a warning.
        if strict == "no":
            return CHANGED_WARNING
        raise Exit(255, err=CHANGED)
    if all(kind in entries for kind, _ in presented):
        return ""
    if strict not in ("no", "accept-new"):
        raise Exit(255, err="Host key verification failed.\n")
    if path == "/dev/null":
        return ""
    if not os.path.isdir(os.path.dirname(path)):
        return "Failed to add the host to the list of known hosts (%s).\n" % path
    with open(path, "a") as handle:
        for kind, key in presented:
            handle.write("%s %s %s\n" % (alias, kind, key))
    if strict == "no":
        return "Warning: Permanently added '%s' to the list of known hosts.\n" % alias
    return ""


def ssh(state, argv):
    p = parse_ssh(argv)
    if "-G" in p["flags"]:
        return real_ssh_config(argv)
    if "-O" in p["flags"]:
        return control(state, p)
    options = config_for(p)
    # The name ssh dials is the config's HostName for the alias typed, as ssh resolves it.
    p["host"] = options.get("hostname", p["host"])
    if not reachable(state, p["host"]):
        port = int(p["flags"].get("-p", 22))
        raise Exit(255, err=REFUSED % (p["host"], port))
    warning = host_key_gate(state, options, p["host"])
    code, out, err = login(state, p, options)
    return code, out, warning + err


def real_ssh_config(argv):
    """`ssh -G` (with or without -v), run as the real ssh: it reads the -F file and
    prints what it would use, and -v names each file read and each Match exec. Its
    shell is false, so a Match exec runs nothing and fails, as yo's hook does."""
    import subprocess

    env = dict(os.environ, SHELL=os.environ["YOLOBOX_TEST_FALSE"])
    run = subprocess.run(
        [os.environ["YOLOBOX_TEST_SSH"]] + argv,
        env=env,
        capture_output=True,
        text=True,
    )
    return run.returncode, run.stdout, run.stderr


def login(state, p, options):
    if "-A" in p["flags"] or options.get("forwardagent") == "yes":
        agent_forwarded(state)
    user = options.get("user")
    if user == "root":
        # No config of the user's, no prompt and no other key reaches a root login.
        isolated = (options.get("batchmode"), options.get("identitiesonly"))
        if p["flags"].get("-F") != "/dev/null" or isolated != ("yes", "yes"):
            unknown("ssh", ["a root login that is not isolated", p["remote"]])
        event(state, "root_login", stage=state["stage"], listener=state["listener"])
        if state["stage"] != STAGE_INITRD:
            raise Exit(255, err="root@%s: %s" % (p["host"], DENIED))
        return initrd_command(state, p["remote"])
    if state["stage"] == STAGE_INITRD:
        raise Exit(255, err=DENIED)
    refused = not state["op_keys"] or state.get("operator_refused")
    if refused and user != state["facts"]["agent_user"]:
        raise Exit(255, err=DENIED)
    return user_login(state, p, options, user)


def agent_forwarded(state):
    sock = os.environ.get("SSH_AUTH_SOCK")
    if sock:
        event(state, "agent_forwarded", sock=sock)


def control(state, p):
    action, flags = p["flags"]["-O"], p["flags"]
    if not state["master"]:
        raise Exit(
            255,
            err="Control socket connect(%s): No such file or directory\n"
            % p["o"].get("controlpath", ""),
        )
    if action == "check":
        return 0, "", "Master running (pid=4242)\n"
    if action == "forward":
        spec = flags.get("-R") or flags.get("-L")
        if spec not in state["forwards"]:
            state["forwards"].append(spec)
            event(state, "forward", name=spec.split(":", 1)[0].strip("[]"))
            sock = os.environ.get("SSH_AUTH_SOCK")
            if sock and sock in spec:
                agent_forwarded(state)
        return 0, "", ""
    if action == "cancel":
        if flags.get("-R") in state["forwards"]:
            state["forwards"].remove(flags["-R"])
            return 0, "", ""
        return 0, "", NOT_CARRIED
    if action == "exit":
        if not state.get("master_stuck"):
            state.update(master=False, forwards=[])
        return 0, "", "Exit request sent.\n"
    unknown("ssh", ["-O", action])


def initrd_command(state, remote):
    if remote == "true":
        return 0, "", ""
    if remote.startswith("for f in /run/systemd/ask-password/ask.*"):
        return 0, "ask=pending\n" if state["ask_pending"] else "ask=none\n", ""
    if remote == "yolobox-unlock":
        return unlock(state)
    unknown("ssh", ["root", remote])


def unlock(state):
    """The initrd's helper: given the passphrase, it opens the disk, or on a plain
    root it encrypts the disk under that passphrase, which becomes the key."""
    import hashlib

    digest = hashlib.sha256(SESSION_INPUT.rstrip(b"\n")).hexdigest()
    if state["unit_failed"]:
        # The helper resets the unit a wrong key left failed; the start posts its ask again.
        state.update(unit_failed=False, ask_pending=True)
    seen = dict(digest=digest, stage=state["stage"], listener=state["listener"])
    if not state["ask_pending"]:
        event(state, "passphrase", **seen)
        return EXIT_UNEXPECTED, "", "yolobox-unlock: no passphrase asked\n"
    if not state["encrypted"]:
        event(state, "encrypt", digest=digest)
        state.update(encrypted=True, encrypting=False, disk_key_digest=digest)
    else:
        event(state, "passphrase", **seen)
    if digest != state["disk_key_digest"]:
        # The unit fails and nothing asks again until the next helper run resets it.
        state.update(unit_failed=True, ask_pending=False)
        return EXIT_WRONG_KEY, "", "yolobox-unlock: wrong passphrase\n"
    state.update(stage=STAGE_STAGE2, ask_pending=False)
    return 0, "yolobox-unlock: unlocked\n", ""


def user_login(state, p, options, user):
    import shlex

    words = shlex.split(p["remote"])
    if words[:2] == ["env", "LC_ALL=C"]:
        words = words[2:]
    if user == state["facts"]["agent_user"]:
        event(state, "agent_login")
    else:
        event(state, "operator_login", stage=state["stage"])
        if options.get("controlpath") not in (None, "", "none"):
            state["master"] = True
    # The guest a login reaches: the box's own, or a remote box's record of its
    # stamp, agent login and host key.
    remote = remote_of(state, p["host"])
    if remote is None:
        return guest(state, words)
    keys = ("bootstrapped", "agent_login", "host_key_lines")
    view = dict(state, **{key: remote[key] for key in keys})
    return guest(view, words)


def guest(state, words):
    """The commands yo sends to the box, as the guest shell reads them. Leading
    sudo and VAR=value words are dropped first, since the commands that carry
    them only differ in privilege and environment."""
    if words and words[0] == "sudo":
        words = words[1:]
        while words and "=" in words[0] and not words[0].startswith("-"):
            words = words[1:]
    if not words:
        unknown("ssh", words)
    head = words[0]
    if words == ["true"]:
        return 0, "", ""
    if head == "sh":
        return guest_shell(state, words)
    if head == "rm" and words[1:2] == ["-f"]:
        state["guest_removed"].extend(words[2:])
        for path in words[2:]:
            state["guest_files"].pop(path, None)
        return 0, "", ""
    if words == ["echo", SSH_AGENT_LOGIN]:
        if state["agent_login"]:
            return 0, SSH_AGENT_LOGIN + "\n", ""
        return 255, "", DENIED
    if head == "lsblk":
        if words[-1:] != [state["facts"]["luks_device"]] or "FSTYPE" not in words:
            unknown("ssh", words)
        return 0, ("crypto_LUKS" if state["encrypted"] else "ext4") + "\n", ""
    if head == "flock":
        return guest_rebuild(state, words)
    if head == "resize2fs" or words[:2] == ["cryptsetup", "resize"]:
        if head == "resize2fs":
            state["root_fs"] = state["disk"]
        event(state, "root_grow", step=head)
        return 0, "", ""
    if words[:3] == ["nix", "flake", "metadata"]:
        return 0, flake_metadata(), ""
    if head == "curl":
        return broker_probe(state)
    if head == "tar":
        return guest_tar(state, words)
    if head == "find":
        return guest_find(state, words)
    if head == "mkdir" and words[1:2] == ["-p"]:
        for path in words[2:]:
            os.makedirs(guest_path(state, path), exist_ok=True)
        return 0, "", ""
    if head == "yolobox-guest":
        return yolobox_guest(state, words[1:])
    unknown("ssh", words)


def guest_shell(state, words):
    """The `sh -c SCRIPT ...` commands, told apart by their script."""
    script = words[2]
    if len(words) == 5 and script.startswith("if [ -e"):
        path = words[4]
        present = state["bootstrapped"] and path == state["facts"]["version_stamp"]
        return 0, ("present\n" if present else "absent\n"), ""
    if script == OP_PROBE:
        return op_probe(state)
    if script.startswith("cat /etc/ssh/ssh_host_"):
        # A stranger on the port answers with its own key.
        if state["listener"] == "foreign":
            return 0, "ssh-ed25519 %s\n" % state["foreign_host_key"], ""
        return 0, state["host_key_lines"], ""
    if len(words) == 7 and script.startswith("mkdir -p"):
        # The AWS config push: the text lands at the path.
        state["guest_files"][words[5]] = words[6]
        return 0, "", ""
    if script == DF_SCRIPT:
        return guest_df(state)
    if "readlink" in script:
        paths = GUEST_BUILT % state["built"], GUEST_BUILT % state["booted"]
        return 0, "%s\n%s\n" % paths, ""
    unknown("ssh", words)


def guest_df(state):
    total = state["root_fs"] // 1024
    used = state["root_used"] // 1024
    table = (
        "Filesystem      Size  Used Avail Use%% Mounted on\n"
        "/dev/mapper/root  %dG  %dG  %dG  5%% /\n"
        "Filesystem     1K-blocks    Used Available Use%% Mounted on\n"
        "/dev/mapper/root %d %d %d 5%% /\n"
    )
    sizes = total, used, total - used
    return 0, table % (tuple(size >> 20 for size in sizes) + sizes), ""


def guest_rebuild(state, words):
    """flock -n -E 75 LOCK nixos-rebuild boot --impure --flake REF#yolobox: the
    rebuild sets the built generation, which the next boot runs."""
    if "nixos-rebuild" not in words:
        unknown("ssh", words)
    if state["rebuild_busy"]:
        return 75, "", ""
    state["built"] = "yolobox"
    event(state, "rebuild", ref=words[words.index("--flake") + 1])
    return 0, "building the system configuration\n", ""


def flake_metadata():
    import json

    return json.dumps({"locked": {"rev": FAKE_REV, "narHash": FAKE_NARHASH}}) + "\n"


def guest_find(state, words):
    """find DIR -mindepth 1 -type d (build dirs, pruned) -print0: the directories
    yo's download skips, named as the guest names them."""
    root_guest = words[1]
    root = guest_path(state, root_guest)
    if not os.path.exists(root):
        return 1, "", "find: '%s': No such file or directory\n" % root_guest
    # A build directory is one only beside the file that proves it.
    manifests = {"target": "Cargo.toml", ".next": "package.json"}
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in list(dirnames):
            if name in ("node_modules", ".venv") or manifests.get(name) in filenames:
                found.append(root_guest + os.path.join(dirpath, name)[len(root) :])
                dirnames.remove(name)
    return 0, "".join(path + "\0" for path in found), ""


def guest_tar(state, words):
    """tar -cf - -C DIR --add-file=NAME...: a tar of the names under DIR, read
    from the World's guest home (or a hostile tar the test supplied)."""
    if state["guest_tar"]:
        with open(state["guest_tar"], "rb") as handle:
            return 0, handle.read(), ""
    import io
    import tarfile

    options, _ = split_options(words[1:], ("-f", "-C"))
    base = guest_path(state, dict(options)["-C"])
    # --exclude names a path exactly, or a directory and all under it (anchored).
    excluded = [value for name, value in options if name == "--exclude"]

    def keep(info):
        if any((info.name + "/").startswith(name + "/") for name in excluded):
            return None
        return info

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for option, name in options:
            if option == "--add-file":
                archive.add(os.path.join(base, name), arcname=name, filter=keep)
    return 0, buffer.getvalue(), ""


def guest_path(state, path):
    """A path in the box, as the host's copy of it: /home/agent is the guest home."""
    home = state["guest_home"]
    if path.startswith(state["facts"]["agent_home"]):
        return home + path[len(state["facts"]["agent_home"]) :]
    return home + path


def guest_projects(state):
    """The git repos under the guest home, NUL-separated, as guest names them."""
    home = state["guest_home"]
    found = []
    for dirpath, dirnames, filenames in os.walk(home):
        if ".git" in dirnames or ".git" in filenames:
            found.append(state["facts"]["agent_home"] + dirpath[len(home) :])
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
    return "".join(path + "\0" for path in sorted(found))


def yolobox_guest(state, words):
    sub = words[0]
    if sub == "projects":
        return 0, guest_projects(state), ""
    if sub == "landing-dir":
        # The deepest ancestor of the path that exists in the guest, or "/".
        path = words[1]
        while not os.path.isdir(guest_path(state, path)) and path != "/":
            path = posixpath.dirname(path) or "/"
        return 0, path + "\n", ""
    if sub == "status":
        return 0, guest_status(state), ""
    if sub == "aws-check":
        return 0, "", ""
    if sub in ("gc-machine", "gc-user"):
        return 0, "nothing to remove\n", ""
    unknown("ssh", ["yolobox-guest"] + words)


def guest_status(state):
    stamped = state["bootstrapped"]
    fields = {
        "version": state.get("box_version", "dev") if stamped else "",
        "flake_ref": "github:aka-rider/yolobox/v1.2.3" if stamped else "",
        "egress": "active",
        "yolobox-op-agent.socket": state.get("op_socket", "active"),
        "yolobox-aws-broker.socket": state.get("broker_socket", "active"),
        "fstype": "crypto_LUKS" if state["encrypted"] else "ext4",
        "rootfs": "/dev/mapper/root  40G  2G  38G  5% /",
        "rootfs_full": "no",
        "rootdisk": "ok",
        "internet": state.get("internet", "ok"),
        "dns": state.get("dns", "ok"),
    }
    lines = "".join("%s=%s\n" % pair for pair in fields.items())
    return lines + state.get("guest_extra", "")


# ---------------------------------------------------------------- host tools


def herdr(state, argv):
    import json

    if argv[:3] == ["machine", "list", "--json"]:
        return 0, json.dumps(state["herdr_machines"]) + "\n", ""
    if argv[:2] == ["machine", "add"]:
        name = argv[2]
        state["herdr_machines"].append(
            {"id": "m%d" % len(state["herdr_machines"]), "target": name}
        )
        return 0, "", ""
    if argv[:2] == ["machine", "remove"]:
        state["herdr_machines"] = [
            m for m in state["herdr_machines"] if m["id"] != argv[2]
        ]
        return 0, "", ""
    unknown("herdr", argv)


def aws(state, argv):
    import json

    if argv[:2] != ["configure", "export-credentials"]:
        unknown("aws", argv)
    credentials = {
        "Version": 1,
        "AccessKeyId": "AKIAFAKE",
        "SecretAccessKey": "fake-secret",
        "SessionToken": "fake-token",
        "Expiration": "2030-01-01T00:00:00Z",
    }
    return 0, json.dumps(credentials) + "\n", ""


def scp(state, argv):
    """Copies real files into the World's guest home (uploads)."""
    _, (*sources, target) = split_options(argv, ("-F", "-o"))
    dest = guest_path(state, target.split(":", 1)[1])
    import shutil

    for source in sources:
        name = (
            os.path.join(dest, os.path.basename(source))
            if os.path.isdir(dest)
            else dest
        )
        if os.path.isdir(source):
            shutil.copytree(source, name, dirs_exist_ok=True)
        else:
            shutil.copy2(source, name)
    return 0, "", ""


def fzf(state, argv):
    """The picker, run with --read0 --print0 --query=Q: the items are the NUL-
    separated stdin lines that contain Q. No item exits 1; one item is picked
    (--select-1); several are picked by state["fzf"], a word the first item must
    contain, and "cancel" exits 130 as ^C does."""
    if state.get("fzf") == "cancel":
        return 130, "", ""
    query = dict(split_options(argv)[0]).get("--query", "")
    items = [item for item in sys.stdin.read().split("\0") if item and query in item]
    choice = state.get("fzf") or ""
    picked = [item for item in items if choice in item]
    if not picked:
        return 1, "", ""
    return 0, picked[0] + "\0", ""


def presence_only(state, argv):
    return 0, "", ""


def broker_probe(state):
    """The guest's /health probe of the AWS broker: it answers once the broker's
    forward is declared."""
    if any("/run/yolobox-op/aws-broker.sock" in spec for spec in state["forwards"]):
        return 0, "", ""
    return 7, "", "curl: (7) Failed to connect to broker port\n"


def op_probe(state):
    if not any("/run/yolobox-op/agent.sock" in spec for spec in state["forwards"]):
        return 2, "", "Could not open a connection to your authentication agent.\n"
    return 0, state["op_key_line"] + "\n", ""


# ---------------------------------------------------------------- driver


TOOLS = {
    "limactl": limactl,
    "virsh": virsh,
    "lsof": lsof,
    "ss": ss,
    "sysctl": sysctl,
    "systemctl": systemctl,
    "getfacl": getfacl,
    "xorriso": xorriso,
    "ssh": ssh,
    "scp": scp,
    "herdr": herdr,
    "aws": aws,
    "fzf": fzf,
    "code": presence_only,
    "zed": presence_only,
}


def with_state(directory, change):
    """change(state) on the box's state under its lock, saved if it changed: the
    one way to the state, for the tools here and for the World."""
    path = os.path.join(directory, "state.marshal")
    with open(os.path.join(directory, "state.lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state, before = {}, b""
        if os.path.exists(path):
            with open(path, "rb") as handle:
                before = handle.read()
            state = marshal.loads(before)
        answer = change(state)
        after = marshal.dumps(state)
        if after != before:
            # By a rename: a test that interrupts yo can cut this write.
            with open(path + ".tmp", "wb") as handle:
                handle.write(after)
            os.replace(path + ".tmp", path)
    return answer


def facts_of(state):
    """The state without its event log: what a step changed."""
    return marshal.dumps(
        {key: value for key, value in state.items() if key != "events"}
    )


def box_lock_free(state):
    """Whether the box's lock file is free now: a yo holding it blocks this probe."""
    path = os.path.join(
        os.environ["HOME"], ".local", "state", "yolobox", state["name"] + ".box.lock"
    )
    if not os.path.exists(path):
        return True
    with open(path, "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def dispatch(tool, argv, state):
    """One call's answer: (code, out, err), or Waiting for a command that blocks."""
    for probe in state.get("lock_probes", []):
        if probe["tool"] == tool and probe["match"] in " ".join(argv):
            event(state, "lock_probe", tool=tool, free=box_lock_free(state))
    try:
        fault = match_and_pop(state, "faults", tool, argv)
        if fault:
            return fault["code"], fault["out"], fault["err"]
        if match_and_pop(state, "hangs", tool, argv) is not None:
            return Waiting(hang_forever)
        handler = TOOLS.get(tool)
        if handler is None:
            unknown(tool, argv)
        answer = handler(state, argv)
        hook = match_and_pop(state, "afters", tool, argv)
        if hook is not None:
            state.update(hook["fields"])
        if match_and_pop(state, "drops", tool, argv) is not None:
            if not isinstance(answer, Waiting):
                return 255, "", "Connection to the box closed by remote host.\n"
        return answer
    except Exit as stop:
        return stop.code, stop.out, stop.err


def hang_forever(state):
    """A command that never ends: yo must end it at its own timeout."""
    return Waiting(hang_forever)


def transact(tool, argv, change):
    """change(state), and return its answer and whether an interrupt was armed for
    this call. A call that changed the box is logged as a step."""

    def logged(state):
        before = facts_of(state)
        answer = change(state)
        interrupt = match_and_pop(state, "interrupts", tool, argv) is not None
        if facts_of(state) != before:
            with open(STEPS_LOG, "a") as log:
                log.write(repr([tool] + argv) + "\n")
        return answer, interrupt

    return with_state(HERE, logged)


def main():
    global SESSION_INPUT
    tool = os.path.basename(sys.argv[0])
    argv = sys.argv[1:]
    with open(ARGV_LOG, "a") as log:
        log.write(repr([tool] + argv) + "\n")
    parent = os.getppid()
    # The input is read before the box lock is taken: a call waiting for its input's
    # end must not hold the lock that the writer of that input needs to close it.
    SESSION_INPUT = sys.stdin.buffer.read() if tool == "ssh" else b""
    answer, interrupt = transact(tool, argv, lambda state: dispatch(tool, argv, state))
    while isinstance(answer, Waiting):
        if os.getppid() != parent:
            answer = (1, "", "%s: its caller went away\n" % tool)
            break
        time.sleep(POLL_SECONDS)
        answer, _ = transact(tool, argv, answer.step)
    code, out, err = answer
    if tool == "ssh" and "-E" in argv and code == 255:
        # With -E, ssh writes its own failures (exit 255) to the log file; the guest's
        # stderr, under any other exit code, still reaches stderr.
        with open(argv[argv.index("-E") + 1], "a") as log:
            log.write(err)
        err = ""
    if isinstance(out, bytes):
        sys.stdout.flush()
        sys.stdout.buffer.write(out)
    else:
        sys.stdout.write(out)
    sys.stderr.write(err)
    sys.stdout.flush()
    sys.stderr.flush()
    if interrupt:
        import signal  # slow to import (it loads enum): only for an armed interrupt

        os.kill(parent, signal.SIGINT)
    sys.exit(code)


if __name__ == "__main__":
    main()
