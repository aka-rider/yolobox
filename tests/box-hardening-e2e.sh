#!/usr/bin/env bash
# End-to-end acceptance test of the box hardening (nix/hardening.nix), run on the HOST.
#
#   tests/box-hardening-e2e.sh <instance>
#
# It needs a throwaway, already bootstrapped box: it reboots it, so never one you use.
# <instance> is as for `yo -m <instance>`; the default machine (`yolobox`) is refused
# unless FORCE=1 is set. YO is the yo to drive the box with, by default this checkout's,
# so the test never runs another install's. It changes a /tmp directory in the guest
# and one on the host, both removed, and what box-hardening-check.sh changes.
#
# Steps, in order; the first failure stops the run and names its step:
#   1. yo up
#   2. tests/box-hardening-check.sh inside the guest
#   3. yo status: exit 0 (it exits 1 on any warning)
#   4. yo cp round trip of a temp file
#   5. yo down, yo up: the LUKS unlock and a boot with the new kernel parameters.
#      1Password may ask for Touch ID. The kernel's boot_id must change.
#   6. the guest check again, now on the rebooted kernel
#
# bash 3.2 compatible: macOS /bin/bash is 3.2, so no associative arrays, no mapfile,
# no ${var,,}, and no array expansions that can be empty.
set -euo pipefail

die() {
    echo "$1" >&2
    exit "${2:-1}"
}

[ "$#" -eq 1 ] || die "usage: $0 <instance>" 64
inst=$1
here=$(cd "$(dirname "$0")" && pwd)
check_script="${here}/box-hardening-check.sh"
yo=${YO:-"${here}/../yo"}
[ -f "${check_script}" ] || die "FAIL: ${check_script} is missing"
[ -x "${yo}" ] || die "FAIL: ${yo} is not an executable yo"
# The default machine is never a throwaway (yolobox_cli/config.py DEFAULT_INSTANCE).
if [ "${inst}" = yolobox ] && [ "${FORCE:-}" != 1 ]; then
    die "FAIL: '${inst}' is the default machine, which this test reboots; use a\
 throwaway instance, or FORCE=1" 64
fi

step=""
scratch=""
guest_dir="/tmp/hk-e2e-$$"
guest_dir_used=""

# The agent owns the guest directory and /tmp is sticky, so the operator removes it.
cleanup() {
    local status=$?
    if [ -n "${guest_dir_used}" ]; then
        "${yo}" -m "${inst}" ssh "sudo rm -rf ${guest_dir}" </dev/null ||
            echo "WARN: could not remove ${guest_dir} on ${inst}" >&2
    fi
    if [ -n "${scratch}" ]; then
        rm -rf "${scratch}"
    fi
    if [ "${status}" -ne 0 ]; then
        echo "FAIL: step '${step}' (instance ${inst})" >&2
    fi
    exit "${status}"
}
trap cleanup EXIT

scratch=$(mktemp -d "${TMPDIR:-/tmp}/box-hardening-e2e.XXXXXX")
# Resolved, because `yo cp` refuses a path through a symlink (macOS's /tmp, /var).
tmp=$(cd "${scratch}" && pwd -P)

begin() {
    step=$1
    printf '\n=== %s\n' "${step}"
}

# The check script goes over stdin to `bash -s`, so it needs no copy in the guest.
guest_check() {
    "${yo}" -m "${inst}" ssh "bash -s" <"${check_script}"
}

# A new one per boot, so a `yo down; yo up` that left the box running shows.
boot_id() {
    local id
    id=$("${yo}" -m "${inst}" ssh cat /proc/sys/kernel/random/boot_id </dev/null)
    [ -n "${id}" ] || die "the guest printed no boot_id"
    echo "${id}"
}

begin "1. yo up"
"${yo}" -m "${inst}" up
boot_before=$(boot_id)

begin "2. guest hardening and compatibility checks"
guest_check

begin "3. yo status"
"${yo}" -m "${inst}" status || die "yo status exited $?: one of its lines above is a warning"

# `yo cp` copies as the agent over scp in sftp mode, which the hardening must not
# break, and takes a guest path under /tmp, so it needs no linked repo.
begin "4. yo cp round trip"
printf 'box-hardening %s %s\n' "$$" "$(date +%s)" >"${tmp}/payload"
mkdir "${tmp}/back"
guest_dir_used=1
"${yo}" -m "${inst}" cp "${tmp}/payload" ":${guest_dir}/payload"
"${yo}" -m "${inst}" cp ":${guest_dir}/payload" "${tmp}/back"
cmp "${tmp}/payload" "${tmp}/back/payload"

begin "5. yo down, yo up (reboot; 1Password may prompt for the disk key)"
"${yo}" -m "${inst}" down
"${yo}" -m "${inst}" up
boot_after=$(boot_id)
[ "${boot_after}" != "${boot_before}" ] ||
    die "the boot_id is still ${boot_before}: the box did not reboot"
echo "boot_id ${boot_before} -> ${boot_after}"

begin "6. guest checks again after the reboot"
guest_check

printf '\nbox-hardening-e2e: all steps passed on %s\n' "${inst}"
