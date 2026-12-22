#!/usr/bin/env bash
# Acceptance check of the box hardening (nix/hardening.nix). It stops at the first
# broken property and names it.
#
# Run it INSIDE a yolobox guest, as the operator (the account with passwordless sudo):
#   bash tests/box-hardening-check.sh
# tests/box-hardening-e2e.sh pipes it over `yo ssh` from the host.
#
# It needs /etc/yolobox/facts.sh (nix/hardening.nix renders the expected wrappers,
# account, sysctls, kernel parameters and /proc options there), and the internet for
# container images, chromium and the nix cache. There is no python in the box, so the
# socket probes use perl.
#
# What it changes, all undone on exit: a directory in /tmp, a podman network of the
# agent's, a process of the agent's, and for one check the agent's ~/.config/zed (put
# aside, replaced by a symlink to /etc, put back). It leaves pulled container images
# and nix store paths behind. A probe that would write box state removes its own file.
#
# The hardening half proves the box holds against the agent. The compat half proves
# that nothing the agent needs broke.
set -Eeuo pipefail
# No globbing: the unquoted word lists below (wrapper names) must stay literal.
set -f
# The checks read other tools' words and compare sorted lists bytewise.
export LC_ALL=C

readonly FACTS=/etc/yolobox/facts.sh
readonly WRAPPERS=/run/wrappers/bin
readonly SYSBIN=/run/current-system/sw/bin
readonly HK_NET=hk-test
readonly BUSYBOX=docker.io/library/busybox
# The root disk is virtio-blk on both drivers (nix/base.nix names its ESP /dev/vda1).
readonly ROOT_DISK=/dev/vda

# The probes, passed to the interpreter as one argument. A perl probe exits 0 when the
# kernel refused and 3 when it did not (see agent_probe).
SOCKET_PL=$(cat <<'EOF'
use Socket;
my ($domain, $type, $proto) = @ARGV;
if (socket(my $s, $domain, $type, $proto)) { print "opened\n"; exit 3; }
print "refused: $!\n";
exit 0;
EOF
)
# io_uring_setup is syscall 425 on aarch64 and x86_64, its params struct 120 bytes.
# kernel.io_uring_disabled=2 answers EPERM before it reads the struct.
IOURING_PL=$(cat <<'EOF'
my $params = "\0" x 120;  # syscall() needs a writable buffer
my $fd = syscall(425, 1, $params);
if ($fd == -1 && $!{EPERM}) { print "refused: $!\n"; exit 0; }
print "io_uring_setup returned $fd ($!)\n";
exit 3;
EOF
)
# Any failure to connect counts: a reject, a drop (the 5 s alarm) or a timeout.
TCP_PL=$(cat <<'EOF'
use Socket;
my ($host, $port) = @ARGV;
socket(my $s, PF_INET, SOCK_STREAM, 0) or die "socket: $!\n";
my $connected = eval {
    local $SIG{ALRM} = sub { die "timed out\n" };
    alarm 5;
    my $ok = connect($s, sockaddr_in($port, inet_aton($host)));
    alarm 0;
    die "$!\n" unless $ok;
    1;
};
if ($connected) { print "connected\n"; exit 3; }
print "no connection: $@";
exit 0;
EOF
)
# Run as root of the agent's own user and network namespace (unshare -Urn). fq_codel
# must attach (exit 4 if not), then the kernel must refuse a u32 classifier on it: 0 on
# that refusal, 3 if it attached, 5 if it failed for another reason.
NETSCHED_SH=$(cat <<'EOF'
tc qdisc add dev lo root handle 1: fq_codel || exit 4
if out=$(tc filter add dev lo parent 1: protocol ip prio 1 u32 \
    match ip dst 0.0.0.0/0 flowid 1:1 2>&1); then
    echo "u32 attached"
    exit 3
fi
case $out in
*"TC classifier not found"*) echo "refused: $out"; exit 0 ;;
*) echo "$out"; exit 5 ;;
esac
EOF
)
# Puts the agent's ~/.config/zed aside and points the name at /etc, or restores it.
# $1 is a directory that records whether zed existed, $2 is swap or restore.
ZED_SH=$(cat <<'EOF'
set -eu
zed=~/.config/zed
case $2 in
swap)
    mkdir -p ~/.config
    if [ -e "$zed" ] || [ -L "$zed" ]; then mv "$zed" "$zed.bak"; touch "$1/had-zed"; fi
    ln -s /etc "$zed"
    ;;
restore)
    rm "$zed"
    if [ -e "$1/had-zed" ]; then mv "$zed.bak" "$zed"; fi
    ;;
esac
EOF
)
SLEEPER_SH=$(cat <<'EOF'
"$1" "$2" </dev/null >/dev/null 2>&1 &
echo $!
EOF
)
readonly SOCKET_PL IOURING_PL TCP_PL NETSCHED_SH ZED_SH SLEEPER_SH

WORK=""
AGENT_HOME=""
SLEEPER_PID=""
NET_CREATED=""
OUT=""
ZED_STAMP_DIR=""

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

ok() {
    echo "ok: $*"
}

trap 'echo "FAIL: unexpected error at line ${LINENO}: ${BASH_COMMAND}" >&2' ERR

# The agent as an AI session is: its login shell's PATH (~/.local/bin, the wrappers),
# nix-ld variables, DISPLAY and DOCKER_HOST. The compat half uses this one. rootless
# podman needs XDG_RUNTIME_DIR, which the login shell does not set. The shell is zsh
# and sudo escapes everything but `$`, so callers pass plain words only.
as_agent() {
    sudo -n -iu "${YOLOBOX_AGENT_USER}" \
        env "XDG_RUNTIME_DIR=/run/user/${YOLOBOX_AGENT_UID}" "$@"
}

# The agent with nothing of its own in the way, for the hardening half: through the
# login shell, rc files and ~/.local/bin that the agent edits could fake any refusal.
# Callers name every binary by its ${SYSBIN} path. It runs in /, because the
# operator's 0700 home is no directory the agent may enter.
as_agent_bare() {
    sudo -n -u "${YOLOBOX_AGENT_USER}" \
        "${SYSBIN}/env" -i -C / "PATH=${SYSBIN}" "HOME=${AGENT_HOME}" "$@"
}

cleanup() {
    local status=$?
    trap - ERR
    if [ -n "${SLEEPER_PID}" ]; then
        # Already gone is fine.
        as_agent_bare "${SYSBIN}/kill" "${SLEEPER_PID}" 2>/dev/null || true
    fi
    if [ -n "${NET_CREATED}" ]; then
        as_agent podman network rm -f "${HK_NET}" >/dev/null ||
            echo "WARN: cleanup: could not remove podman network ${HK_NET}" >&2
    fi
    if [ -n "${ZED_STAMP_DIR}" ] && ! restore_zed; then
        echo "WARN: cleanup: ${AGENT_HOME}/.config/zed is NOT restored; move" \
            "${AGENT_HOME}/.config/zed.bak back by hand" >&2
    fi
    if [ -n "${WORK}" ]; then
        rm -rf "${WORK}"
    fi
    exit "${status}"
}

# A missing file or key is a broken box, not a value to default.
load_facts() {
    local key
    [ -r "${FACTS}" ] ||
        fail "${FACTS} is missing or unreadable: the box renders it from facts.json"
    # shellcheck disable=SC1090
    . "${FACTS}"
    for key in AGENT_USER AGENT_UID AGENT_GROUPS WRAPPERS SYSCTLS KERNEL_PARAMS \
        PROC_OPTIONS AGENT_AUTH_SOCK GATEWAY GUEST_ADDR GUEST_NIC AGENT_KEYS_COMMAND \
        OP_AGENT_PROXY_UNIT OP_GUEST_SOCK AWS_BROKER_PROXY_UNIT \
        AWS_BROKER_GUEST_SOCK; do
        key=YOLOBOX_${key}
        [ -n "${!key:-}" ] || fail "${FACTS} does not set ${key}"
    done
}

# A refusal is judged beside a positive control: the same kind of probe, through the
# same path, asked for something the box allows, must get it, because a probe that
# cannot succeed at all is refused for reasons that have nothing to do with the
# hardening. $1 says what it shows, $2 is the exit status that means it succeeded.
positive_control() {
    local what=$1 want=$2 out status=0
    shift 2
    out=$("$@" 2>&1) || status=$?
    [ "${status}" -eq "${want}" ] ||
        fail "${what} failed (exit ${status}), so a refusal would prove nothing: ${out}"
    ok "positive control: ${what}"
}

# refused BREACH WHAT REASON PATTERN COMMAND...: COMMAND must fail with output matching
# the regex PATTERN, described as REASON. BREACH is the message if it succeeds. The
# output is left in OUT.
refused() {
    local breach=$1 what=$2 reason=$3 pattern=$4 status=0
    shift 4
    OUT=$("$@" 2>&1) || status=$?
    [ "${status}" -ne 0 ] || fail "${breach}"
    [[ ${OUT} =~ ${pattern} ]] ||
        fail "${what} failed (exit ${status}), but not with ${reason}: ${OUT}"
}

# Runs a perl probe as the agent and leaves its output in OUT. Any status but 0 and 3
# means sudo or perl broke, which says nothing about the hardening.
agent_probe() {
    local breach=$1 script=$2 status=0
    shift 2
    OUT=$(as_agent_bare "${SYSBIN}/perl" -e "${script}" "$@" 2>&1) || status=$?
    case ${status} in
    0) ;;
    3) fail "${breach}: ${OUT}" ;;
    *) fail "could not run the probe for '${breach}' as the agent" \
        "(sudo or perl exited ${status}): ${OUT}" ;;
    esac
}

# Prints the module $1 if it is loaded.
loaded_module() {
    lsmod | awk -v m="$1" '$1 == m { print $1 }'
}

# ---------------------------------------------------------------- hardening

check_sysctls() {
    local name want got
    while IFS='=' read -r name want; do
        # sudo relays its stdin, which here is the rest of the list.
        got=$(sudo -n sysctl -n "${name}" </dev/null) ||
            fail "sysctl ${name} is unreadable"
        # The kernel prints the fields of a value tab-separated.
        got=${got//$'\t'/ }
        [ "${got}" = "${want}" ] || fail "sysctl ${name} is ${got}, want ${want}"
    done <<<"${YOLOBOX_SYSCTLS}"
    ok "sysctls read back their hardened values"
}

# nix/base.nix forces networking.nat off, so nothing routes for others through the box.
check_ip_forward() {
    local got
    got=$(sudo -n sysctl -n net.ipv4.ip_forward) ||
        fail "sysctl net.ipv4.ip_forward is unreadable"
    [ "${got}" = 0 ] || fail "net.ipv4.ip_forward is ${got}, want 0: the box routes"
    ok "net.ipv4.ip_forward is 0"
}

check_cmdline() {
    local cmdline param
    cmdline=$(cat /proc/cmdline)
    for param in ${YOLOBOX_KERNEL_PARAMS}; do
        grep -qxF -- "${param}" <<<"${cmdline// /$'\n'}" ||
            fail "kernel parameter ${param} is missing from /proc/cmdline: ${cmdline}"
        ok "kernel parameter ${param} is on the command line"
    done
}

# An agent-side socket(2) must fail, or the kernel autoloads the protocol module
# (net-pf-N alias) for an unprivileged process; io_uring_setup must meet the sysctl.
check_syscalls_refused() {
    local row label module domain type proto loaded
    positive_control "the agent opens a TCP socket through the same perl probe" 3 \
        as_agent_bare "${SYSBIN}/perl" -e "${SOCKET_PL}" 2 1 6
    # label module domain type protocol
    for row in \
        "bluetooth bluetooth 31 1 3" \
        "sctp sctp 2 1 132" \
        "pptp pptp 24 1 2" \
        "mctp mctp 45 2 0" \
        "iscsi scsi_transport_iscsi 16 3 8" \
        "xfrm xfrm_user 16 3 6" \
        "l2tp_ip l2tp_core 2 2 115"; do
        read -r label module domain type proto <<<"${row}"
        agent_probe "agent could open a ${label} socket (${module} autoloads)" \
            "${SOCKET_PL}" "${domain}" "${type}" "${proto}"
        loaded=$(loaded_module "${module}")
        [ -z "${loaded}" ] ||
            fail "${module} is loaded in the kernel"
        ok "${label} socket refused for the agent (${OUT}), ${module} not loaded"
    done
    agent_probe "io_uring_setup was not refused with EPERM for the agent" \
        "${IOURING_PL}"
    ok "io_uring_setup ${OUT} for the agent"
}

# An explicit modprobe must hit the install rule that routes the module to bin/false.
check_modprobe_routed() {
    local module out
    for module in bluetooth cls_u32; do
        out=$(modprobe -n -v "${module}" 2>&1) ||
            fail "modprobe -n -v ${module} failed: ${out}"
        case ${out} in
        *install*bin/false*) ;;
        *) fail "modprobe -n -v ${module} does not hit the install rule" \
            "(want install ... bin/false): ${out}" ;;
        esac
        ok "explicit modprobe of ${module} is routed to bin/false"
    done
}

# `ip link add ... type KIND` in the agent's own namespace asks for the module
# rtnl-link-KIND before it looks at the options. A blocked kind must be unsupported.
check_link_kinds() {
    local row kind module parent options loaded
    positive_control "the agent adds a bridge in its own namespace" 0 \
        as_agent_bare "${SYSBIN}/unshare" -Urn "${SYSBIN}/ip" link add b0 type bridge
    # kind|module|parent|options. A kind on top of another device takes `link PARENT`
    # before the name; after `type KIND` every word is the kind's own option.
    for row in \
        "vxlan|vxlan||id 1 dstport 4789" \
        "geneve|geneve||id 1 remote 192.0.2.1" \
        "bareudp|bareudp||dstport 6635 ethertype ipv4" \
        "gtp|gtp||role sgsn" \
        "hsr|hsr||slave1 lo slave2 lo" \
        "macsec|macsec|lo|" \
        "bond|bonding||" \
        "team|team||" \
        "ipvlan|ipvlan|lo|mode l2"; do
        IFS='|' read -r kind module parent options <<<"${row}"
        # ${options} is split on purpose: it is ip's own word list.
        # shellcheck disable=SC2086
        refused "the agent added a ${kind} link in its own namespace" \
            "ip link add type ${kind}" "the kernel refusing the kind" \
            "Operation not supported|Unknown device type" \
            as_agent_bare "${SYSBIN}/unshare" -Urn "${SYSBIN}/ip" \
            link add ${parent:+link "${parent}"} l0 type "${kind}" ${options}
        loaded=$(loaded_module "${module}")
        [ -z "${loaded}" ] ||
            fail "${module} is loaded in the kernel after the ${kind} refusal"
        ok "the agent cannot add a ${kind} link (${OUT}), ${module} not loaded"
    done
}

# The agent can attach traffic-control objects in its own namespace, which autoloads
# the module behind each one. All of net/sched is blocked but sch_fq_codel.
check_net_sched() {
    local out status=0 loaded
    positive_control "the agent attaches fq_codel in its own namespace" 0 \
        as_agent_bare "${SYSBIN}/unshare" -Urn "${SYSBIN}/tc" \
        qdisc add dev lo root fq_codel
    refused "the agent attached a netem qdisc in its namespace (sch_netem autoloads)" \
        "tc qdisc add netem" "the kernel refusing the qdisc kind" \
        "Specified qdisc kind is unknown" \
        as_agent_bare "${SYSBIN}/unshare" -Urn "${SYSBIN}/tc" \
        qdisc add dev lo root netem delay 1ms
    ok "the agent cannot attach a netem qdisc (${OUT})"
    out=$(as_agent_bare "${SYSBIN}/unshare" -Urn \
        "${SYSBIN}/bash" -c "${NETSCHED_SH}" 2>&1) || status=$?
    case ${status} in
    0) ;;
    3) fail "the agent attached a u32 classifier in its own namespace" \
        "(cls_u32 autoloads): ${out}" ;;
    4) fail "fq_codel did not attach in the agent's namespace: ${out}" ;;
    *) fail "the classifier probe exited ${status}, not with the kernel refusing the" \
        "classifier: ${out}" ;;
    esac
    ok "the agent cannot attach a u32 classifier (${out})"
    loaded=$(lsmod |
        awk '$1 ~ /^(cls|act|sch)_/ && $1 != "sch_fq_codel" { print $1 }')
    [ -z "${loaded}" ] || fail "net/sched modules are loaded: ${loaded//$'\n'/ }"
    ok "no cls_, act_ or sch_ module is loaded but sch_fq_codel"
}

# Capability names, one per line or comma separated on stdin, as one sorted
# comma-separated list without duplicates, the spelling nix/hardening.nix states.
sorted_caps() {
    tr ',' '\n' | LC_ALL=C sort -u | paste -sd, -
}

# getcap prints "path cap_x,cap_y=ep" or "path = cap_x,cap_y+ep" by libcap version,
# and nothing for a file without capabilities. Any other text fails: "path =ep" (no
# names) grants EVERY capability, and so does "all=ep". Prints the names sorted.
read_wrapper_caps() {
    local path=$1 out rest
    out=$(getcap "${path}") || fail "getcap ${path} failed"
    rest=${out#"${path}"}
    rest=${rest# }
    [ -n "${rest}" ] || return 0
    [[ ${rest} =~ ^(=\ )?(cap_[a-z_]+(,cap_[a-z_]+)*)[=+][eip]+$ ]] ||
        fail "getcap ${path} printed a capability text this check does not read," \
            "so it may grant every capability: '${out}'"
    sorted_caps <<<"${BASH_REMATCH[2]}"
}

# YOLOBOX_WRAPPERS states name=caps words, the caps empty for a setuid-root one. Each
# wrapper is root's, never setgid, setuid exactly when it carries no capability, and
# sudo's pair is closed to anyone outside wheel (security.sudo.execWheelOnly).
check_wrappers() {
    local have want word name path caps expected stat owner group mode
    # The trailing slash: /run/wrappers/bin is a symlink find would not follow.
    have=$(find "${WRAPPERS}/" -mindepth 1 -maxdepth 1 -printf '%f\n' | LC_ALL=C sort)
    [ -n "${have}" ] ||
        fail "found no wrappers under ${WRAPPERS}, so the wrapper set cannot be checked"
    want=$(for word in ${YOLOBOX_WRAPPERS}; do echo "${word%%=*}"; done |
        LC_ALL=C sort -u)
    [ "${have}" = "${want}" ] ||
        fail "${WRAPPERS} differs from the kept set (< unexpected, > missing)
$(diff <(printf '%s\n' "${have}") <(printf '%s\n' "${want}") || true)"
    ok "wrapper set is exactly: ${want//$'\n'/ }"

    for word in ${YOLOBOX_WRAPPERS}; do
        name=${word%%=*}
        path="${WRAPPERS}/${name}"
        caps=$(read_wrapper_caps "${path}")
        expected=$(sorted_caps <<<"${word#*=}")
        [ "${caps}" = "${expected}" ] ||
            fail "wrapper ${name} has capabilities '${caps}', want '${expected}'"
        stat=$(stat -c '%U %G %a' "${path}") || fail "cannot stat ${path}"
        read -r owner group mode <<<"${stat}"
        [ "${owner}" = root ] || fail "wrapper ${name} is owned by ${owner}, not root"
        [ ! -g "${path}" ] || fail "wrapper ${name} is setgid"
        if [ -n "${caps}" ]; then
            [ ! -u "${path}" ] ||
                fail "wrapper ${name} is setuid on top of its capabilities"
        else
            [ -u "${path}" ] || fail "wrapper ${name} carries no capability and is" \
                "not setuid: it is no wrapper"
        fi
        case ${name} in
        sudo | sudoedit)
            [ "${group}" = wheel ] || fail "${name} is group ${group}, not wheel"
            [ $((8#${mode} & 1)) -eq 0 ] ||
                fail "${name} is mode ${mode}: executable by others, so the agent can" \
                    "run it"
            ;;
        esac
    done
    ok "every wrapper is root's, none setgid, setuid exactly when it carries no" \
        "capability, and sudo's pair is wheel-only"
}

# The store's plain `su` stays on the system path; without a setuid bit it is inert.
check_no_su() {
    local resolved
    if [ ! -e "${SYSBIN}/su" ]; then
        ok "su is not on the system path"
        return
    fi
    resolved=$(readlink -f "${SYSBIN}/su")
    [ ! -u "${resolved}" ] || fail "the system's su (${resolved}) is setuid"
    [ ! -g "${resolved}" ] || fail "the system's su (${resolved}) is setgid"
    ok "the system's su (${resolved}) runs with the caller's own rights"
}

# The control execs a wrapper open to others: newuidmap without arguments prints its
# usage and exits 1, which proves the exec itself was allowed.
check_sudo_refuses_agent() {
    positive_control "the agent execs the newuidmap wrapper, which is open to it" 1 \
        as_agent_bare "${WRAPPERS}/newuidmap"
    refused "the agent ran sudo -n true" "sudo -n true as the agent" \
        "Permission denied" "Permission denied" as_agent_bare "${WRAPPERS}/sudo" -n true
    ok "the agent cannot run sudo (${OUT})"
}

# The agent holds exactly the stated groups: systemd-journal would show it the
# operator's sudo lines.
check_accounts_locked() {
    local account entry field groups want
    for account in root "${YOLOBOX_AGENT_USER}"; do
        entry=$(sudo -n getent shadow "${account}") ||
            fail "no shadow entry for ${account}"
        field=${entry#*:}
        field=${field%%:*}
        case ${field} in
        '!'* | '*'*) ;;
        *) fail "the password of ${account} is not locked (shadow field '${field}')" ;;
        esac
    done
    ok "root and ${YOLOBOX_AGENT_USER} have locked passwords"
    groups=$(id -Gn "${YOLOBOX_AGENT_USER}" | tr ' ' '\n' |
        LC_ALL=C sort -u | paste -sd' ' -) || fail "id -Gn ${YOLOBOX_AGENT_USER} failed"
    want=$(tr ' ' '\n' <<<"${YOLOBOX_AGENT_GROUPS}" | LC_ALL=C sort -u | paste -sd' ' -)
    [ "${groups}" = "${want}" ] ||
        fail "${YOLOBOX_AGENT_USER} is in groups '${groups}', want '${want}'"
    [ "$(id -u "${YOLOBOX_AGENT_USER}")" = "${YOLOBOX_AGENT_UID}" ] ||
        fail "${YOLOBOX_AGENT_USER} is not uid ${YOLOBOX_AGENT_UID}"
    ok "${YOLOBOX_AGENT_USER} is uid ${YOLOBOX_AGENT_UID} in the groups: ${want}"
}

# The mount is read back whole, because a lost nosuid or gid= is as much a regression
# as a lost hidepid. Then the agent looks at pid 1, this shell and the whole table.
check_hidepid() {
    local options opt pid users
    options=$(findmnt -no OPTIONS /proc) ||
        fail "findmnt -no OPTIONS /proc failed: the mount cannot be read back"
    [ -n "${options}" ] || fail "findmnt printed no options for /proc"
    for opt in ${YOLOBOX_PROC_OPTIONS}; do
        grep -qxF -- "${opt}" <<<"${options//,/$'\n'}" ||
            fail "/proc is mounted without ${opt}: ${options}"
    done
    ok "/proc is mounted with ${YOLOBOX_PROC_OPTIONS// /,}"
    positive_control "the agent lists its own /proc/self" 0 \
        as_agent_bare "${SYSBIN}/ls" /proc/self
    for pid in 1 $$; do
        refused "the agent listed /proc/${pid}" "ls /proc/${pid} as the agent" \
            "ENOENT, so the pid is visible and only unreadable" \
            "No such file or directory" \
            as_agent_bare "${SYSBIN}/ls" "/proc/${pid}"
    done
    users=$(as_agent_bare "${SYSBIN}/ps" -eo user= | awk '{ print $1 }' |
        LC_ALL=C sort -u | paste -sd' ' -) || fail "ps -eo user failed as the agent"
    [ "${users}" = "${YOLOBOX_AGENT_USER}" ] ||
        fail "ps as the agent lists the processes of '${users}'," \
            "want ${YOLOBOX_AGENT_USER} alone"
    ok "the agent sees neither /proc/1 nor /proc/$$ (the operator's shell), and ps" \
        "shows it ${YOLOBOX_AGENT_USER}'s processes alone"
}

# The proxy unit between the forwarded 1Password socket and the agent (nix/base.nix)
# holds nothing but the two sockets. The control: the agent still reaches the agent
# behind it. ssh-add -L exits 0 with keys, 1 saying it has none, 2 on a dead socket.
check_proxy_confined() {
    local unit=${YOLOBOX_OP_AGENT_PROXY_UNIT}.service props want got keys status=0
    local names=ProtectSystem,ProtectHome,PrivateNetwork,RestrictAddressFamilies
    props=$(systemctl show -p "${names}" "${unit}") ||
        fail "could not read the confinement of ${unit}"
    for want in ProtectSystem=strict ProtectHome=yes PrivateNetwork=yes \
        RestrictAddressFamilies=AF_UNIX; do
        got=$(sed -n "s/^${want%%=*}=//p" <<<"${props}")
        [ "${got}" = "${want#*=}" ] ||
            fail "${unit} has ${want%%=*}=${got}, want ${want#*=}"
    done
    keys=$(as_agent_bare "SSH_AUTH_SOCK=${YOLOBOX_AGENT_AUTH_SOCK}" \
        "${SYSBIN}/ssh-add" -L 2>&1) || status=$?
    case ${status} in
    0) ;;
    1) grep -qF "The agent has no identities" <<<"${keys}" ||
        fail "ssh-add -L through the confined ${unit} exited 1 without saying the" \
            "agent has no identities: ${keys}" ;;
    *) fail "ssh-add -L through the confined ${unit} exited ${status}: ${keys}" ;;
    esac
    ok "${unit} is confined (strict, no homes, no network, AF_UNIX) and the agent" \
        "still reaches the forwarded ssh agent"
}

# sftp by the in-process server and no root login. OpenSSH 10 prints the keywords in
# their canonical case, older ones in lowercase.
check_sshd_settings() {
    local config setting
    config=$(sudo -n sshd -T) || fail "sshd -T failed"
    for setting in "subsystem sftp internal-sftp" "permitrootlogin no"; do
        grep -qix -- "${setting}" <<<"${config}" || fail "sshd -T lacks '${setting}'"
    done
    ok "sshd runs internal-sftp and permits no root login"
}

# The gateway is the host's own loopback, so its port 22 is the host's sshd.
check_gateway_ssh_closed() {
    positive_control "the agent connects to 1.1.1.1:443 through the same perl probe" 3 \
        as_agent_bare "${SYSBIN}/perl" -e "${TCP_PL}" 1.1.1.1 443
    agent_probe "the agent connected to ${YOLOBOX_GATEWAY}:22, the host's loopback" \
        "${TCP_PL}" "${YOLOBOX_GATEWAY}" 22
    ok "the agent cannot reach ${YOLOBOX_GATEWAY}:22 (${OUT})"
}

agent_podman() {
    as_agent_bare "XDG_RUNTIME_DIR=/run/user/${YOLOBOX_AGENT_UID}" \
        "${SYSBIN}/podman" "$@"
}

# A rootless container's traffic is the agent's, so the egress table must refuse it
# the gateway's ssh port, through pasta and on the host network alike.
check_container_egress() {
    local network where
    positive_control "a rootless container reaches github.com:443" 0 \
        agent_podman run --rm "${BUSYBOX}" nc -z -w 3 github.com 443
    for network in "" --network=host; do
        where=${network:+ on ${network}}
        # ${network} is one option or nothing; an empty word would be an image name.
        # shellcheck disable=SC2086
        refused "a rootless container${where} connected to ${YOLOBOX_GATEWAY}:22" \
            "nc${where}" "a failure" '.*' \
            agent_podman run --rm ${network} "${BUSYBOX}" \
            nc -z -w 3 "${YOLOBOX_GATEWAY}" 22
        ok "a rootless container${where} cannot reach ${YOLOBOX_GATEWAY}:22 (${OUT})"
    done
}

# podman_refused BREACH CLAIM PODMAN-ARGS...: rootless podman must fail at this.
podman_refused() {
    local breach=$1 claim=$2
    shift 2
    refused "${breach}" podman "a failure" '.*' agent_podman "$@"
    ok "${claim} (${OUT})"
}

# A rootless container's root is the agent's own uid, so no option podman takes may
# give the agent more than it has. A write probe removes its own file, and the sysctl
# probe stores the value check_sysctls proved, so a box where one works is unchanged.
check_podman_gains_nothing() {
    local write="touch /hostdir/yolobox-write-probe && rm /hostdir/yolobox-write-probe"
    local privileged=(run --rm --privileged -v)
    local device=(run --rm --cap-add SYS_MODULE --cap-add SYS_RAWIO
        --device "${ROOT_DISK}" "${BUSYBOX}")

    # nixpkgs' rootful socket is root:podman 0660 and the agent is not in podman.
    local own="unix:///run/user/${YOLOBOX_AGENT_UID}/podman/podman.sock"
    positive_control "the agent reaches its own podman socket" 0 \
        agent_podman --url "${own}" info
    podman_refused "the agent reached the rootful podman socket" \
        "the agent cannot connect to the rootful podman socket" \
        --url unix:///run/podman/podman.sock info

    positive_control "a privileged rootless container writes into the agent's home" 0 \
        agent_podman "${privileged[@]}" "${AGENT_HOME}:/hostdir" \
        "${BUSYBOX}" sh -c "${write}"
    podman_refused "a rootless container read /etc/shadow through a bind mount" \
        "a rootless container cannot read /etc/shadow through a bind mount" \
        run --rm -v /etc/shadow:/probe:ro "${BUSYBOX}" cat /probe
    podman_refused \
        "a privileged rootless container wrote into /etc through a bind mount" \
        "a privileged rootless container cannot write into /etc through a bind mount" \
        "${privileged[@]}" /etc:/hostdir "${BUSYBOX}" sh -c "${write}"

    positive_control "a privileged rootless container reads a sysctl in /proc/sys" 0 \
        agent_podman "${privileged[@]}" /proc/sys:/hostsys "${BUSYBOX}" \
        cat /hostsys/kernel/kptr_restrict
    podman_refused \
        "a privileged rootless container wrote kernel.kptr_restrict through /proc/sys" \
        "a privileged rootless container cannot write kernel.kptr_restrict" \
        "${privileged[@]}" /proc/sys:/hostsys "${BUSYBOX}" \
        sh -c "echo 2 >/hostsys/kernel/kptr_restrict"

    # --device only binds the node; opening it is judged by the agent's uid and groups.
    positive_control "a rootless container with SYS_MODULE, SYS_RAWIO sees the disk" 0 \
        agent_podman "${device[@]}" test -b "${ROOT_DISK}"
    podman_refused \
        "a rootless container with SYS_MODULE and SYS_RAWIO read the root disk" \
        "a rootless container with SYS_MODULE and SYS_RAWIO cannot read the root disk" \
        "${device[@]}" dd if="${ROOT_DISK}" of=/dev/null bs=512 count=1
}

# Both accounts log in only from the gateway (nix/base.nix AllowUsers). On a Linux
# host the forwarded 1Password agent serves the operator's key, which also opens the
# agent account, so from inside the box that key must open nothing.
#
# A Permission denied alone proves nothing: ssh fails the same way when the agent
# offers no authorized key, and no login from inside the box can be a control. The
# proof is sshd's journal saying AllowUsers refused that name from that address, which
# openssh judges before any key. With no key forwarded this is a SKIP; an agent that
# cannot be reached is a FAIL.
#
# sshd penalises an address after three failures (PerSourcePenalties, only the gateway
# exempt), so each address takes exactly two per run. $1 is the operator's account.
check_logins_refused_off_gateway() {
    local operator=$1 user addr keys status=0 cursor journal
    # What sshd logs when AllowUsers refuses a name (openssh auth.c allowed_user).
    local refusal="not allowed because not listed in AllowUsers"
    keys=$(as_agent_bare "SSH_AUTH_SOCK=${YOLOBOX_AGENT_AUTH_SOCK}" \
        "${SYSBIN}/ssh-add" -L 2>&1) || status=$?
    case ${status} in
    0) ;;
    1)
        echo "SKIP: sshd's refusal of ${operator} and ${YOLOBOX_AGENT_USER} off the" \
            "gateway was NOT tested: the agent's forwarded ssh agent lists no key" \
            "(ssh-add -L: ${keys}). Connect with an ssh agent forwarded and run" \
            "this again" >&2
        return
        ;;
    *) fail "ssh-add -L exited ${status}: the agent's ssh agent socket is unreachable" \
        "(${keys})" ;;
    esac
    # Read on from sshd's last line, so only what the probes caused is seen.
    cursor=$(sudo -n journalctl -u sshd.service -n 1 -q -o cat --show-cursor |
        sed -n 's/^-- cursor: //p')
    [ -n "${cursor}" ] || fail "sshd.service has no journal entry to read on from"
    for user in "${operator}" "${YOLOBOX_AGENT_USER}"; do
        for addr in 127.0.0.1 "${YOLOBOX_GUEST_ADDR}"; do
            # -F /dev/null: nothing of the agent's ssh config or known hosts.
            refused \
                "the agent logged in as ${user} at ${addr} with its forwarded agent" \
                "ssh as ${user} at ${addr}" \
                "Permission denied (a penalised address closes the connection)" \
                "Permission denied" \
                as_agent_bare "SSH_AUTH_SOCK=${YOLOBOX_AGENT_AUTH_SOCK}" \
                "${SYSBIN}/ssh" -F /dev/null -o BatchMode=yes \
                -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
                -o ConnectTimeout=5 "${user}@${addr}" true
            # --sync: every line logged before the call is then in the journal.
            sudo -n journalctl --sync || fail "journalctl --sync failed"
            journal=$(sudo -n journalctl -u sshd.service \
                --after-cursor="${cursor}" -q -o cat)
            grep -qF "User ${user} from ${addr} ${refusal}" <<<"${journal}" ||
                fail "sshd refused ${user} at ${addr}, but its journal does not say" \
                    "AllowUsers did: ${journal}"
            ok "sshd refuses ${user} at ${addr} because of AllowUsers"
        done
    done
}

# The agent cannot claim the gateway's address over loopback. -C matches the rule by
# meaning; `iptables -S` prints its options in another order.
check_gateway_spoof_dropped() {
    sudo -n iptables -C nixos-fw \
        ! -i "${YOLOBOX_GUEST_NIC}" -s "${YOLOBOX_GATEWAY}" -j DROP ||
        fail "nixos-fw does not drop ${YOLOBOX_GATEWAY} off ${YOLOBOX_GUEST_NIC}:" \
            "$(sudo -n iptables -S nixos-fw)"
    ok "nixos-fw drops ${YOLOBOX_GATEWAY} on any interface but ${YOLOBOX_GUEST_NIC}"
}

# ~agent/.ssh/authorized_keys is the agent's to write, so sshd must not read it. A
# planted key would be refused by AllowUsers first, so the proof is sshd's effective
# configuration for the agent from the gateway, and the keys command being root's.
check_agent_authorized_keys_ignored() {
    local config setting owner_mode
    config=$(sudo -n sshd -T -C \
        "user=${YOLOBOX_AGENT_USER},addr=${YOLOBOX_GATEWAY},host=${YOLOBOX_GATEWAY}") ||
        fail "sshd -T -C for ${YOLOBOX_AGENT_USER} from ${YOLOBOX_GATEWAY} failed"
    for setting in "authorizedkeysfile none" \
        "authorizedkeyscommand ${YOLOBOX_AGENT_KEYS_COMMAND}" \
        "authorizedkeyscommanduser root"; do
        grep -qix -- "${setting}" <<<"${config}" ||
            fail "sshd -T for ${YOLOBOX_AGENT_USER} from ${YOLOBOX_GATEWAY} lacks" \
                "'${setting}': $(grep -i '^authorizedkeys' <<<"${config}")"
    done
    owner_mode=$(stat -c '%U %a' "${YOLOBOX_AGENT_KEYS_COMMAND}") ||
        fail "cannot stat ${YOLOBOX_AGENT_KEYS_COMMAND}"
    [ "${owner_mode}" = "root 555" ] ||
        fail "${YOLOBOX_AGENT_KEYS_COMMAND} is ${owner_mode}, want root 555"
    ok "sshd reads the agent's keys from root's ${YOLOBOX_AGENT_KEYS_COMMAND} and" \
        "from no authorized_keys file"
}

restore_zed() {
    as_agent_bare "${SYSBIN}/bash" -c "${ZED_SH}" zed "${ZED_STAMP_DIR}" restore ||
        return 1
    as_agent_bare "${SYSBIN}/rm" -rf "${ZED_STAMP_DIR}" || return 1
    ZED_STAMP_DIR=""
}

# tmpfiles rules that link files into the agent's home run as root. With ~/.config/zed
# pointed at /etc, systemd-tmpfiles must refuse the unsafe transition from the agent's
# directory into root's rather than write /etc/settings.json.
check_tmpfiles_refuses_agent_symlink() {
    local out
    positive_control "systemd-tmpfiles --create passes before the swap" 0 \
        sudo -n systemd-tmpfiles --create
    ZED_STAMP_DIR=$(as_agent_bare "${SYSBIN}/mktemp" -d /tmp/hk-zed.XXXXXX) ||
        fail "could not create a directory as the agent"
    as_agent_bare "${SYSBIN}/bash" -c "${ZED_SH}" zed "${ZED_STAMP_DIR}" swap ||
        fail "could not point ${AGENT_HOME}/.config/zed at /etc as the agent"
    refused "systemd-tmpfiles --create succeeded with ${AGENT_HOME}/.config/zed" \
        "systemd-tmpfiles --create" "the unsafe path transition" \
        "unsafe path transition" \
        sudo -n systemd-tmpfiles --create
    [ ! -e /etc/settings.json ] ||
        fail "/etc/settings.json exists: the agent's symlink steered a root-run rule"
    restore_zed || fail "could not restore ${AGENT_HOME}/.config/zed"
    out=$(sudo -n systemd-tmpfiles --create 2>&1) ||
        fail "systemd-tmpfiles --create fails with zed restored: ${out}"
    ok "systemd-tmpfiles refuses the agent's symlink into /etc and passes once the" \
        "directory is back"
}

hardening_checks() {
    check_sysctls
    check_ip_forward
    check_cmdline
    check_syscalls_refused
    check_link_kinds
    check_net_sched
    check_modprobe_routed
    check_wrappers
    check_no_su
    check_sudo_refuses_agent
    check_accounts_locked
    check_hidepid
    check_proxy_confined
    check_sshd_settings
    check_gateway_ssh_closed
    check_container_egress
    check_podman_gains_nothing
    check_logins_refused_off_gateway "$(id -un)"
    check_gateway_spoof_dropped
    check_agent_authorized_keys_ignored
    check_tmpfiles_refuses_agent_symlink
}

# ------------------------------------------------------------ nothing broke

# check_net_sched has already attached fq_codel as the agent.
check_default_qdisc() {
    local qdisc
    qdisc=$(sysctl -n net.core.default_qdisc) ||
        fail "could not read net.core.default_qdisc"
    [ "${qdisc}" = fq_codel ] ||
        fail "net.core.default_qdisc is '${qdisc}', not fq_codel"
    ok "default qdisc is fq_codel"
}

check_podman() {
    # Clear a leftover from an interrupted run; -f makes a missing one fine.
    as_agent podman network rm -f "${HK_NET}" >/dev/null
    as_agent podman run --rm "${BUSYBOX}" true || fail "rootless podman run failed"
    as_agent podman network create "${HK_NET}" >/dev/null ||
        fail "podman network create ${HK_NET} failed"
    NET_CREATED=1
    as_agent podman run --rm --network "${HK_NET}" "${BUSYBOX}" true ||
        fail "podman run on a bridge network failed"
    as_agent podman network rm "${HK_NET}" >/dev/null ||
        fail "podman network rm ${HK_NET} failed"
    NET_CREATED=""
    ok "rootless podman runs a container, also on a bridge network"
}

check_chromium() {
    local dom
    # Chromium logs dbus errors without a session bus; keep stderr for the failure.
    dom=$(as_agent timeout 120 chromium --headless=new --disable-gpu --dump-dom \
        https://example.com 2>"${WORK}/chromium.err") ||
        fail "headless chromium failed: $(tail -n 5 "${WORK}/chromium.err")"
    grep -q Example <<<"${dom}" || fail "chromium dumped a DOM without 'Example'"
    ok "headless chromium renders https://example.com"
}

check_nix_build() {
    # The name is unique per run, so the build is never a cache hit.
    cat >"${WORK}/build.nix" <<EOF
derivation {
  name = "hk-$$-$(date +%s)";
  builder = "/bin/sh";
  args = [ "-c" "echo ok > \$out" ];
  system = builtins.currentSystem;
}
EOF
    as_agent nix-build --no-out-link "${WORK}/build.nix" >/dev/null ||
        fail "nix-build of a fresh derivation failed as the agent"
    ok "agent can run a sandboxed nix build"
}

# The target blocks reading a fifo. strace must print its attach line, after which the
# fifo is written, the target exits and strace follows it out. No timer orders it: a
# refused attach prints its error in the attach line's place.
check_strace() {
    local first rest
    mkfifo -m 644 "${WORK}/fifo"
    SLEEPER_PID=$(as_agent_bare "${SYSBIN}/bash" \
        -c "${SLEEPER_SH}" sleeper "${SYSBIN}/cat" "${WORK}/fifo")
    case ${SLEEPER_PID} in
    '' | *[!0-9]*) fail "could not start the strace target: '${SLEEPER_PID}'" ;;
    esac
    exec 3< <(as_agent strace -p "${SLEEPER_PID}" -e trace=none 2>&1)
    read -r -u 3 first || fail "strace -p ${SLEEPER_PID} printed nothing"
    case ${first} in
    *"Process ${SLEEPER_PID} attached"*) ;;
    *) fail "strace -p on an agent process did not attach: ${first}" ;;
    esac
    echo go >"${WORK}/fifo"
    rest=$(cat <&3)
    exec 3<&-
    SLEEPER_PID=""
    case ${rest} in
    *"+++ exited with 0 +++"*) ;;
    *) fail "strace -p attached, but did not follow the target to its exit: ${rest}" ;;
    esac
    ok "strace -p attaches to an agent-owned process and follows it to its exit"
}

# The first-boot install is a user oneshot (nix/harnesses.nix): `start` joins a run in
# progress and returns when it ends, so the versions are checked after the install.
check_harnesses() {
    local tool
    sudo -n systemctl start "user@${YOLOBOX_AGENT_UID}.service" ||
        fail "the agent's user manager did not start"
    sudo -n systemctl --user -M "${YOLOBOX_AGENT_USER}@" start \
        yolobox-harness-install.service ||
        fail "yolobox-harness-install failed; see:" \
            "journalctl --user -u yolobox-harness-install"
    for tool in claude pi; do
        as_agent "${tool}" --version >/dev/null ||
            fail "${tool} --version failed as the agent"
        ok "${tool} --version"
    done
}

# user@.service has OOMScoreAdjust=-500, which the herdr server, the heavy and
# restartable part of a session, must not inherit (nix/herd-server.nix sets 0).
check_herdr_server_oom_score() {
    local unit=herdr-server.service pid score
    pid=$(sudo -n systemctl --user -M "${YOLOBOX_AGENT_USER}@" show -p MainPID --value \
        "${unit}") || fail "could not read the main pid of the agent's ${unit}"
    [ "${pid}" -gt 0 ] || fail "the agent's ${unit} is not running"
    score=$(sudo -n cat "/proc/${pid}/oom_score_adj") ||
        fail "could not read oom_score_adj of ${unit} (pid ${pid})"
    [ "${score}" -ge 0 ] ||
        fail "${unit} runs with oom_score_adj ${score}, inherited from user@.service;" \
            "it must be 0 or more"
    ok "${unit} runs with oom_score_adj ${score}"
}

# What hidepid must leave working: the user manager, logind (given wheel in
# nix/hardening.nix) and the system bus (dbus-broker asks the socket, not /proc).
check_agent_session_services() {
    local state
    state=$(as_agent systemctl --user is-active herdr-server) ||
        fail "herdr-server is ${state:-unknown} under the agent's user manager"
    as_agent loginctl --no-pager user-status "${YOLOBOX_AGENT_USER}" >/dev/null ||
        fail "loginctl user-status ${YOLOBOX_AGENT_USER} failed as the agent"
    as_agent busctl --no-pager status >/dev/null ||
        fail "busctl status failed as the agent"
    ok "the agent's user manager, logind and the system bus answer the agent"
}

check_rosetta() {
    local hello
    [ "$(head -n 1 /proc/sys/fs/binfmt_misc/rosetta)" = enabled ] ||
        fail "binfmt_misc rosetta is not enabled"
    # An x86_64 binary from the cache runs on this aarch64 box only through rosetta.
    hello=$(as_agent nix build --no-link --print-out-paths \
        nixpkgs#legacyPackages.x86_64-linux.hello) ||
        fail "could not fetch x86_64 hello"
    as_agent "${hello}/bin/hello" >/dev/null ||
        fail "x86_64 hello did not run under rosetta"
    ok "rosetta runs an x86_64 binary"
}

# nixos-lima links /etc/environment into root's cidata mount, and a 0700 /run/mount
# left by the initrd denies every user manager its mount watch.
check_etc_and_run_mount() {
    local mode
    if [ -L /etc/environment ] || [ -e /etc/environment ]; then
        cat /etc/environment >/dev/null ||
            fail "/etc/environment exists but the operator cannot read it"
    fi
    ok "/etc/environment is absent or readable"
    mode=$(stat -c %a /run/mount) || fail "cannot stat /run/mount"
    [ "${mode}" = 755 ] || fail "/run/mount is ${mode}, not 755"
    ok "/run/mount is 755"
}

# One property of a unit, from `systemctl show`.
unit_property() {
    systemctl show -p "$2" --value "$1" || fail "could not read ${2} of ${1}"
}

# lima-guestagent runs the binary Lima ships on its cidata disk, so it runs on a Lima
# box and is skipped, not failed, on a libvirt one. systemctl show prints inactive for
# any name, so the unit must be loaded and a skip must come from an evaluated condition.
check_guestagent() {
    local unit=lima-guestagent.service load state result evaluated shipped
    load=$(unit_property "${unit}" LoadState)
    [ "${load}" = loaded ] ||
        fail "${unit} is not loaded (LoadState=${load}): the unit is missing or renamed"
    state=$(unit_property "${unit}" ActiveState)
    # A word, not `test -e`'s exit code: its 1 is also sudo failing.
    shipped=$(sudo -n sh -c \
        'if [ -e "$1" ]; then echo shipped; else echo absent; fi' sh \
        /mnt/lima-cidata/lima-guestagent) ||
        fail "could not look for the guest agent in Lima's cidata"
    case ${shipped} in
    shipped)
        [ "${state}" = active ] ||
            fail "Lima's cidata ships the guest agent, but ${unit} is ${state}"
        ok "${unit} is active, and Lima's cidata ships its binary"
        return
        ;;
    absent) ;;
    *) fail "the look for the guest agent in Lima's cidata answered '${shipped}'" ;;
    esac
    result=$(unit_property "${unit}" ConditionResult)
    evaluated=$(unit_property "${unit}" ConditionTimestamp)
    [ -n "${evaluated}" ] ||
        fail "the cidata has no guest agent, but systemd never evaluated the" \
            "condition of ${unit} (ConditionTimestamp is empty)"
    [ "${result}" = no ] ||
        fail "the cidata has no guest agent, but ${unit} has ConditionResult=${result}"
    [ "${state}" != failed ] || fail "the cidata has no guest agent, and ${unit} failed"
    ok "${unit} is skipped: the cidata has no guest agent binary"
}

# Each proxy socket starts by itself through its path unit (nix/base.nix). A missing
# forward is not a failure: only yo's own master declares it.
check_proxy_sockets_start() {
    local row name forward state
    for row in "${YOLOBOX_OP_AGENT_PROXY_UNIT} ${YOLOBOX_OP_GUEST_SOCK}" \
        "${YOLOBOX_AWS_BROKER_PROXY_UNIT} ${YOLOBOX_AWS_BROKER_GUEST_SOCK}"; do
        read -r name forward <<<"${row}"
        state=$(unit_property "${name}.path" ActiveState)
        [ "${state}" = active ] ||
            fail "${name}.path is ${state}, so ${name}.socket never starts by itself"
        if [ ! -S "${forward}" ]; then
            ok "${name}.path is active, and ${forward} does not exist to start it for"
            continue
        fi
        state=$(unit_property "${name}.socket" ActiveState)
        [ "${state}" = active ] ||
            fail "${forward} exists but ${name}.socket is ${state}: nothing started it"
        ok "${name}.path is active and started ${name}.socket by itself"
    done
}

check_rebuild_helper() {
    local status=0 out
    out=$(yolobox-guest rebuild 2>&1) || status=$?
    [ "${status}" -eq 2 ] ||
        fail "yolobox-guest rebuild without an action exited ${status}, not 2: ${out}"
    ok "yolobox-guest rebuild exists and refuses a call without switch or boot"
}

compat_checks() {
    check_default_qdisc
    check_podman
    check_chromium
    check_nix_build
    check_strace
    check_harnesses
    check_herdr_server_oom_score
    check_agent_session_services
    # Only an aarch64 guest runs under vz on Apple silicon, and it must have rosetta.
    if [ "$(uname -m)" = aarch64 ]; then
        check_rosetta
    fi
    check_etc_and_run_mount
    check_guestagent
    check_proxy_sockets_start
    check_rebuild_helper
}

main() {
    load_facts
    [ "$(id -u)" -ne "${YOLOBOX_AGENT_UID}" ] ||
        fail "run this as the operator, not the agent"
    sudo -n true || fail "passwordless sudo is required (run as the operator)"
    AGENT_HOME=$(getent passwd "${YOLOBOX_AGENT_USER}" | cut -d: -f6)
    [ -n "${AGENT_HOME}" ] || fail "no account ${YOLOBOX_AGENT_USER} in passwd"
    trap cleanup EXIT
    WORK=$(mktemp -d /tmp/hk-check.XXXXXX)
    chmod 755 "${WORK}"
    hardening_checks
    compat_checks
    echo "box-hardening-check: all checks passed"
}

# stdin is /dev/null so no check can swallow the rest of this script when it is piped
# in through `bash -s`.
main "$@" </dev/null
