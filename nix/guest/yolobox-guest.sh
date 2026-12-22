#!/usr/bin/env bash
# The guest half of `yo`, one subcommand per ssh call; `rebuild` is the one a person runs.
# writeShellApplication adds errexit, nounset and pipefail.

# YOLOBOX_<KEY> lines nix renders from facts.json; YOLOBOX_FACTS is a test seam.
# shellcheck source=/dev/null
. "${YOLOBOX_FACTS:-/etc/yolobox/facts.sh}"

# yo and this script read the words of the tools.
export LC_ALL=C

die() {
    printf 'yolobox-guest: %s\n' "$2" >&2
    exit "$1"
}

# want_args COUNT USAGE ARGS...
want_args() {
    [ "$#" -eq "$(($1 + 2))" ] || die 2 "usage: $2"
}

# A find regex for any of the given directory names.
named() {
    local IFS='|' names
    names="$*"
    printf '.*/(%s)' "${names//./\\.}"
}

GC_FAILED=0
APPLY=0
DEEP=0
# "sudo" in the machine tier.
AS=()

# gc_options TIER ARGS...
gc_options() {
    local arg
    for arg in "${@:2}"; do
        case "$1 ${arg}" in
        'gc-machine --apply' | 'gc-user --apply') APPLY=1 ;;
        'gc-user --deep') DEEP=1 ;;
        *) die 2 "$1: unknown option '${arg}'" ;;
        esac
    done
}

fail() {
    GC_FAILED=1
    printf 'FAIL: %s\n' "$*" >&2
}

step() {
    if "$@"; then
        printf 'ok:   %s\n' "$*"
    else
        fail "$* (exit $?)"
    fi
}

# measure PATH [NOTE]. du prints what it could total, and its errors reach the operator. Its
# test runs under sudo too: an unprivileged -e under /root says "absent".
measure() {
    "${AS[@]}" test -e "$1" || return 0
    { "${AS[@]}" du -xsh -- "$1" || true; } | sed "s/^/  /; s/\$/${2:+  ($2)}/"
}

# Fails, saying why, unless git neither tracks nor sees anything in the directory. A .gitignore
# line does nothing for files git already tracks.
git_ignores() {
    local tracked seen
    if ! tracked=$(git -C "${1%/*}" ls-files -- "$1") ||
        ! seen=$(git -C "${1%/*}" ls-files --others --exclude-standard -- "$1"); then
        fail "kept $1: git could not list it"
    elif [ -n "${tracked}" ]; then
        fail "kept $1: git tracks files in it; if it is build output, \`git rm -r --cached\` it," \
            "add it to that repo's .gitignore and commit"
    elif [ -n "${seen}" ]; then
        fail "kept $1: git does not ignore it; if it is build output, add it to .gitignore"
    else
        return 0
    fi
    return 1
}

in_repo() {
    git -C "$1" rev-parse --is-inside-work-tree >/dev/null 2>&1
}

# chmod first: Go's module cache is read-only.
remove() {
    chmod -R u+w -- "$1" && rm -rf -- "$1"
}

# Deletes the directory with --apply, else says what it holds.
reclaim() {
    [ -e "$1" ] || return 0
    if [ "$(realpath -- "$1")" != "$(realpath -- "${HOME}")${1#"${HOME}"}" ]; then
        printf 'kept %s: reached through a symlink\n' "$1"
    elif [ "${APPLY}" = 1 ]; then
        step remove "$1"
    else
        measure "$1" remove
    fi
}

# Build output is a directory git ignores with its manifest beside it, since a name alone proves
# nothing. find follows no symlink.
gc_deep() {
    local pairs list dir parent pair wanted beside
    read -ra pairs <<<"${YOLOBOX_BUILD_OUTPUT_MANIFESTS} node_modules:package.json"
    pairs+=(.venv:pyproject.toml .venv:requirements.txt)
    list=$(mktemp)
    find "${HOME}" -mindepth 1 -regextype posix-extended -regex "$(named "${pairs[@]%%:*}")" \
        -type d -prune -print0 -o -name '.*' -prune >"${list}" ||
        fail "find could not read every directory; nothing under those is measured or deleted"
    while IFS= read -r -d '' dir; do
        parent=${dir%/*} wanted='' beside=0
        for pair in "${pairs[@]}"; do
            [ "${pair%%:*}" = "${dir##*/}" ] || continue
            wanted+="${wanted:+ or }${pair#*:}"
            [ ! -f "${parent}/${pair#*:}" ] || beside=1
        done
        if ! in_repo "${parent}"; then
            printf 'kept %s: not inside a git repository\n' "${dir}"
        elif [ "${beside}" = 0 ]; then
            printf 'kept %s: no %s beside it\n' "${dir}" "${wanted}"
        elif git_ignores "${dir}"; then
            reclaim "${dir}"
        fi
    done <"${list}"
    rm -f "${list}"
}

# Every git repo under $HOME, NUL-separated.
cmd_projects() {
    want_args 0 projects "$@"
    local dirs
    read -ra dirs <<<"${YOLOBOX_GC_BUILD_DIRS}"
    find "${HOME}" -mindepth 1 -regextype posix-extended -regex "$(named "${dirs[@]}")" -prune -o \
        -name .git \( -type d -o -type f \) -printf '%h\0' -prune -o -name '.*' -prune
}

# The deepest existing ancestor of PATH, `/` when none: never the home by mistake.
cmd_landing_dir() {
    want_args 1 'landing-dir PATH' "$@"
    local d=$1
    [[ ${d} == /* ]] || die 2 "landing-dir: path must be absolute: ${d}"
    while [ -n "${d}" ] && [ ! -d "${d}" ]; do d=${d%/*}; done
    printf '%s\n' "${d:-/}"
}

cmd_gc_machine() {
    gc_options gc-machine "$@"
    # A sudo that cannot run must stop here, or measure reads every path as absent.
    sudo -n true || die 1 'gc-machine: sudo -n true failed; the machine tier needs sudo'
    AS=(sudo)
    local path profile booted
    # Root's download cache, and the operator's, which `nixos-rebuild --flake` fills.
    local nix_caches=(/root/.cache/nix "${HOME}/.cache/nix")
    df -h /
    if [ "${APPLY}" = 0 ]; then
        printf '\nyo gc: report only, nothing is deleted. Add --yes to act.\n\nmachine tier:\n'
        for path in /var/log/journal /nix/store /var/lib/systemd/coredump "${nix_caches[@]}"; do
            measure "${path}"
        done
        return
    fi

    # Root-only steps come first: on a full disk only root's reserve is left. Rotate, because
    # vacuuming only unlinks archived journals.
    step sudo journalctl --rotate --vacuum-size=50M
    # -d keeps only the profile's generation: after a half-failed switch that is not the booted one.
    profile=$(readlink -f /nix/var/nix/profiles/system) || true
    booted=$(readlink -f /run/current-system) || true
    if [ -n "${booted}" ] && [ "${booted}" = "${profile}" ]; then
        step sudo nix-collect-garbage -d
        step sudo nix-store --optimise
    else
        fail "skipped nix-collect-garbage -d: the booted generation is '${booted}', the profile's" \
            "'${profile}'. A nixos-rebuild switch half-failed (check df /boot). Re-run the switch" \
            "until both agree, then ./yo gc --yes again."
    fi
    # Tied to no generation, so safe even then, which is when the space is needed most.
    step sudo rm -rf "${nix_caches[@]}"
    step sudo find /var/lib/systemd/coredump -mindepth 1 -delete
    return "${GC_FAILED}"
}

cmd_gc_user() {
    gc_options gc-user "$@"
    local path modules="${HOME}/go/pkg/mod"
    if [ "${APPLY}" = 1 ]; then
        step npm cache clean --force
        # No tier prunes volumes. Tagged but unused images need a registry pull back.
        step podman system prune -f
        [ "${DEEP}" = 0 ] || step podman system prune -af
    else
        printf 'user tier (--yes reclaims it; --deep adds unused podman images and build output):\n'
        measure "${HOME}/.npm"
        # `du` cannot read the files podman keeps under subuids.
        podman system df || fail 'podman system df'
    fi
    # Only caches a tool rebuilds or refetches by itself: never model weights or app data.
    for path in "${HOME}"/.cache/{go-build,gopls,goimports,golangci-lint,staticcheck} \
        "${HOME}"/.cache/{uv,pip,pip-tools,pnpm,zig,cargo-zigbuild,opengrep,nix} \
        "${HOME}"/.cargo/{registry,git}; do
        reclaim "${path}"
    done
    if [ -d "${modules}/cache/download" ] &&
        { ! in_repo "${modules%/*}" || git_ignores "${modules}"; }; then
        reclaim "${modules}"
    fi
    [ "${DEEP}" = 0 ] || gc_deep
    # Live session output, reported so a full disk can be traced to it.
    measure "/tmp/claude-$(id -u)" 'never deleted; systemd ages it after 10 idle days'
    df -h /
    return "${GC_FAILED}"
}

cmd_aws_creds() {
    want_args 1 'aws-creds PROFILE' "$@"
    # Checked here too: the name goes into the URL built here.
    [[ $1 =~ ^${YOLOBOX_PROFILE_NAME_RE}$ ]] || die 2 "aws-creds: invalid profile name: $1"
    local response rc=0 sock=${YOLOBOX_AGENT_AWS_BROKER_SOCK}
    response=$(curl -sS -g --fail-with-body --unix-socket "${sock}" "http://broker/creds/$1") ||
        rc=$?
    case "${rc}" in
    0) printf '%s\n' "${response}" ;;
    # 7: no socket unit yet. 52, 56: systemd accepted and no broker answered behind it.
    7 | 52 | 56) die 1 "AWS broker socket ${sock} not answering; run \`yo up\` on the host" ;;
    *) die 1 "aws-creds: ${response:-no answer from the AWS broker (curl exited ${rc})}" ;;
    esac
}

cmd_aws_check() {
    want_args 0 aws-check "$@"
    local config=${AWS_CONFIG_FILE:-} failed=0 profile profiles arn
    [ -f "${config}" ] || die 1 "AWS_CONFIG_FILE is not set or does not exist: '${config}'"
    profiles=$(sed -nE 's/^\[profile ([^]]+)\].*/\1/p; s/^\[(default)\].*/\1/p' "${config}")
    [ -n "${profiles}" ] || die 1 "no profile sections in ${config}"
    while IFS= read -r profile; do
        if arn=$(AWS_PROFILE=${profile} aws sts get-caller-identity --query Arn --output text \
            2>&1 </dev/null); then
            printf 'OK %s %s\n' "${profile}" "${arn}"
        else
            printf 'FAIL %s %s\n' "${profile}" "${arn%%$'\n'*}"
            failed=1
        fi
    done <<<"${profiles}"
    return "${failed}"
}

# An address, not a name: a probe by name would read a dead resolver as dead egress.
probe_egress() {
    local out rc=0
    out=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 https://1.1.1.1 2>&1) || rc=$?
    case "${rc}:${out}" in
    0:[1-5][0-9][0-9]) echo ok ;;
    7:* | 28:*) echo dead ;;
    *) echo "unknown: curl exited ${rc}: ${out//$'\n'/ }" ;;
    esac
}

# Asks the box's own resolver. Only a resolved address is ok: Lima's gateway answers some
# questions itself. dig's exit code says nothing (bind9 #3235, #3615), and its errors are `;;`
# lines whose case differs across versions.
probe_dns() {
    local reply rc=0 errors='timed out|no servers could be reached|connection refused|unreachable'
    reply=$(dig +short +time=2 +tries=1 github.com A 2>&1) || rc=$?
    if grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' <<<"${reply}"; then
        echo ok
    elif grep -Eqiv "^(([a-z0-9-]+\.)+|;;.*(${errors}).*)?\$" <<<"${reply}"; then
        echo "unknown: dig exited ${rc}: ${reply//$'\n'/ }"
    else
        echo dead
    fi
}

# `full` below 64 MiB free for root, which dhcpcd writes resolv.conf as: %f counts the reserved
# blocks df leaves out.
probe_rootdisk() {
    stat -f -c '%f %S' / | awk '/^[0-9]+ [0-9]+$/ { print ($1 * $2 < 64 * 2 ^ 20) ? "full" : "ok" }'
}

# One KEY=value line, cut at the first newline so a value cannot forge a key.
field() {
    printf '%s=%s\n' "$1" "${2%%$'\n'*}"
}

# What `yo status` asks, in one round trip. A probe that fails leaves its value empty, which yo
# warns about, and never fails the block.
cmd_status() {
    want_args 0 status "$@"
    local unit
    field version "$(cat "${YOLOBOX_VERSION_STAMP}")"
    field flake_ref "$(cat "${YOLOBOX_FLAKE_REF_STAMP}")"
    field egress "$(systemctl show -p ActiveState --value "${YOLOBOX_EGRESS_UNIT}")"
    for unit in "${YOLOBOX_OP_AGENT_PROXY_UNIT}" "${YOLOBOX_AWS_BROKER_PROXY_UNIT}"; do
        field "${unit}.socket" "$(systemctl show -p ActiveState --value "${unit}.socket")"
    done
    field fstype "$(lsblk -dno FSTYPE "${YOLOBOX_LUKS_DEVICE}")"
    field rootfs "$(df -h / | sed -n 2p)"
    field rootfs_full "$(df -P / |
        awk 'NR == 2 && $5 ~ /^[0-9]+%$/ { print ($5 + 0 >= 90) ? "yes" : "no" }')"
    field rootdisk "$(probe_rootdisk)"
    field internet "$(probe_egress)"
    field dns "$(probe_dns)"
}

# Rebuilds the exact tree yo built, under the kernel's hostname, so it can neither switch trees
# nor rename a machine. The flags are those yo's rebuild passes.
cmd_rebuild() {
    case "$*" in switch | boot) ;; *) die 2 'usage: rebuild switch|boot' ;; esac
    local ref rc=0 stamp=${YOLOBOX_FLAKE_REF_STAMP}
    [ "$(id -u)" = "${YOLOBOX_OPERATOR_UID}" ] ||
        die 2 "rebuild: run as the operator (uid ${YOLOBOX_OPERATOR_UID})"
    ref=$(cat "${stamp}")
    [[ ${ref} =~ ^github:[^[:space:]]+$ ]] ||
        die 1 "rebuild: ${stamp} holds '${ref}', not a github: flake ref"
    sudo env "${YOLOBOX_NIX_ENV_USERNAME}=$(id -un)" "${YOLOBOX_NIX_ENV_HOSTNAME}=$(uname -n)" \
        "${YOLOBOX_NIX_ENV_FLAKE_REF}=${ref}" \
        flock -n -E "${YOLOBOX_REBUILD_BUSY_EXIT}" "${YOLOBOX_REBUILD_LOCK}" \
        nixos-rebuild "$1" --impure --flake "${ref}#yolobox" || rc=$?
    [ "${rc}" != "${YOLOBOX_REBUILD_BUSY_EXIT}" ] ||
        die "${rc}" "rebuild: another rebuild is running (it holds ${YOLOBOX_REBUILD_LOCK})"
    return "${rc}"
}

main() {
    local sub=${1:-}
    [ "$#" = 0 ] || shift
    case "${sub}" in
    projects) cmd_projects "$@" ;;
    landing-dir) cmd_landing_dir "$@" ;;
    gc-machine) cmd_gc_machine "$@" ;;
    gc-user) cmd_gc_user "$@" ;;
    aws-creds) cmd_aws_creds "$@" ;;
    aws-check) cmd_aws_check "$@" ;;
    status) cmd_status "$@" ;;
    rebuild) cmd_rebuild "$@" ;;
    *) die "${YOLOBOX_USAGE_EXIT}" "unknown subcommand '${sub}'" ;;
    esac
}

main "$@"
