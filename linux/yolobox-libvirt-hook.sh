#!/usr/bin/env bash
# libvirt qemu hook (/etc/libvirt/hooks/qemu.d/50-yolobox-passt): keeps yolobox-vm's ACL entry
# on the passt directory, whose mask libvirt cuts when it starts another passt domain.
#
# `HOOK <domain> <operation> <sub-operation> <extra>`, XML on stdin. No XML value reaches a
# command, nothing goes to stdout (libvirt reads it as XML), and no virsh: it would deadlock.
set -Eeuo pipefail

# Test seams; libvirt passes no PATH.
PATH="${YOLOBOX_HOOK_PATH:-/usr/sbin:/usr/bin:/sbin:/bin}"
readonly PASST_DIR="${YOLOBOX_HOOK_PASST_DIR:-/run/libvirt/qemu/passt}"
readonly VM_USER="yolobox-vm"
readonly DOMAIN_NS="https://github.com/aka-rider/yolobox"

# Root on a qemu-owned path: a symlink or another owner was not made by libvirt, and rwx on its
# target would hand yolobox-vm a host path.
fix_acl() {
    # Not made yet on a new host.
    [ -e "${PASST_DIR}" ] || [ -L "${PASST_DIR}" ] || return 0
    if [ -L "${PASST_DIR}" ] || [ ! -d "${PASST_DIR}" ] ||
        [ "$(stat -c %U "${PASST_DIR}")" != qemu ]; then
        printf 'yolobox passt hook: %s is not a directory qemu owns, not touching it\n' \
            "${PASST_DIR}" >&2
        return 1
    fi
    setfacl -P -m "u:${VM_USER}:rwx,m::rwx" "${PASST_DIR}" && return
    printf 'yolobox passt hook: setfacl on %s failed\n' "${PASST_DIR}" >&2
    return 1
}

# Read it all, so libvirt never writes into a closed pipe.
xml=$(cat)
case "${2:-} ${3:-}" in
# Our domain could not bind without it.
"prepare begin") [[ ${xml} != *"${DOMAIN_NS}"* ]] || fix_acl ;;
# Any domain: a leftover hook must never stop every VM on the host from starting.
"started begin" | "release end") fix_acl || true ;;
esac
