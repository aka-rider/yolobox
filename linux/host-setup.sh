#!/usr/bin/env bash
# One-time, idempotent setup of a Fedora host for yolobox's libvirt path.
# Run as: sudo bash linux/host-setup.sh
set -Eeuo pipefail
# virsh's words are matched below.
export LC_ALL=C

MIN_LIBVIRT="12.2"
VM_USER="yolobox-vm"
RESOLV_CONF="/etc/resolv.conf"
# The only type of it passt_t may read.
RESOLV_CONF_TYPE="net_conf_t"
CONF_DIR="/etc/yolobox"
NFT_DEST="$CONF_DIR/yolobox-host.nft"
UNIT_DEST="/etc/systemd/system/yolobox-host.service"
POLKIT_RULE="/etc/polkit-1/rules.d/50-yolobox-libvirt.rules"
PASST_TMPFILES="$CONF_DIR/yolobox-passt.conf"
PASST_DIR="/run/libvirt/qemu/passt"
PASST_HOOK="/etc/libvirt/hooks/qemu.d/50-yolobox-passt"
VIRSH=(virsh -c qemu:///system)

STEP="start"
step() {
  STEP="$1"
  printf '==> %s\n' "$1"
}
trap 'printf "host-setup: failed during: %s\n" "$STEP" >&2' ERR

die() {
  printf 'host-setup: %s\n' "$*" >&2
  exit 1
}

# listed NAME VIRSH-ARGS...: whether that virsh list names it.
listed() {
  local names
  names="$("${VIRSH[@]}" "${@:2}" --name)" || die "virsh $2 failed"
  grep -Fxq -- "$1" <<<"$names"
}

[[ $EUID -eq 0 ]] || die "run as root: sudo bash $0"
[[ -n ${SUDO_USER:-} && $SUDO_USER != root && $SUDO_USER =~ ^[a-z_][a-z0-9_-]*$ ]] ||
  die "run through sudo from the operator's own plain account, not '${SUDO_USER:-}'"
id -u "$SUDO_USER" >/dev/null || die "no such account: $SUDO_USER"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for file in yolobox-host.nft yolobox-host.service yolobox-libvirt-hook.sh yolobox-virt-hook.cil; do
  [[ -f $HERE/$file ]] || die "missing $HERE/$file"
done

# Checked before anything changes. passt hands the guest the host's resolver, and DNS dies
# silently when it cannot read the file (an editor's rename relabels it). `?` is no SELinux.
step "host resolver"
resolver="$(awk '$1 == "nameserver" { print $2; exit }' "$RESOLV_CONF")"
[[ $resolver =~ ^127\.[0-9]+\.[0-9]+\.[0-9]+$ ]] ||
  die "the first nameserver in $RESOLV_CONF is '${resolver:-none}', not a loopback address." \
    "passt would hand the guest that resolver, which sits on the LAN. Point the host at a local" \
    "one (systemd-resolved's stub is 127.0.0.53) and run this again"
resolver_target="$(readlink -f "$RESOLV_CONF")"
resolver_label="$(stat -c %C "$resolver_target")"
[[ $resolver_label == '?' || $resolver_label =~ ^[^:]+:[^:]+:$RESOLV_CONF_TYPE(:|$) ]] ||
  die "$resolver_target is labelled '$resolver_label', not as type $RESOLV_CONF_TYPE, so passt" \
    "cannot read the host resolver and the guest would get no DNS. Run:" \
    "restorecon -F \"\$(readlink -f $RESOLV_CONF)\" and run this again"

step "libvirt repository and packages"
dnf copr enable -y @virtmaint-sig/virt-preview
dnf install -y libvirt-daemon-kvm libvirt-client edk2-ovmf passt passt-selinux xorriso nftables \
  acl policycoreutils

step "libvirt daemons"
# The host table and the passt hook hang on virtqemud; libvirtd would start domains past both,
# so it is refused rather than switched over under running domains.
for unit in libvirtd.service libvirtd.socket; do
  if systemctl is-enabled --quiet "$unit" || systemctl is-active --quiet "$unit"; then
    die "the monolithic $unit is enabled or active; yolobox gates its host table and passt hook" \
      "on virtqemud, which libvirtd would bypass. Switch the host to the modular daemons first" \
      "(stop every domain, then: systemctl disable --now libvirtd.service libvirtd.socket" \
      "libvirtd-ro.socket libvirtd-admin.socket) and run this again"
  fi
done
systemctl enable --now virtqemud.socket virtstoraged.socket virtnetworkd.socket

# The daemon starts passt, and one upgraded but not restarted still reports the old version.
step "libvirt version gate"
libvirt_version="$("${VIRSH[@]}" version --daemon |
  sed -nE 's/^Running against daemon:[[:space:]]*([0-9.]+)[[:space:]]*$/\1/p')"
printf '%s\n' "$MIN_LIBVIRT" "$libvirt_version" | sort -CV ||
  die "the libvirt daemon reports version '$libvirt_version', not $MIN_LIBVIRT or newer, whose" \
    "interface route option passt needs. Check that the virt-preview repository is enabled and" \
    "its libvirt installed, then: systemctl restart virtqemud, and run this again"

step "libvirt's default network off"
if listed default net-list --all; then
  "${VIRSH[@]}" net-autostart --disable default
fi
if listed default net-list; then
  "${VIRSH[@]}" net-destroy default
fi

step "polkit rule for $SUDO_USER"
install -D -m0644 /dev/stdin "$POLKIT_RULE" <<RULE
polkit.addRule(function(action, subject) {
  if (action.id == "org.libvirt.unix.manage" && subject.user == "$SUDO_USER") {
    return polkit.Result.YES;
  }
});
RULE

step "system account $VM_USER"
systemd-sysusers --inline "u $VM_USER - 'yolobox virtual machines'"

# libvirt runs passt as yolobox-vm in a qemu-owned 0755 directory, so the ACL entry (with its
# mask, which limits it) lets it bind. /run is a tmpfs: yolobox-host.service re-applies the rule
# each boot, from $CONF_DIR, because dracut copies /etc/tmpfiles.d into an initrd with no qemu.
step "passt socket directory"
# A symlink there would send the ACL, and the hook's, to whatever it points at.
[[ ! -L $PASST_DIR ]] ||
  die "$PASST_DIR is a symlink, which libvirt never makes; remove it and run this again"
install -D -m0644 /dev/stdin "$PASST_TMPFILES" <<RULE
d $PASST_DIR 0755 qemu qemu -
a+ $PASST_DIR - - - - u:$VM_USER:rwx,m::rwx
RULE
systemd-tmpfiles --create "$PASST_TMPFILES"
setfacl -P -m "u:$VM_USER:rwx,m::rwx" "$PASST_DIR"

# The policy lets virtqemud execute a virt_hook_t hook only while virtqemud_t is permissive.
step "SELinux module that lets virtqemud run the hook"
semodule -i "$HERE/yolobox-virt-hook.cil"

# libvirt cuts the ACL mask whenever it starts another passt domain; a hook restores it.
# virtqemud reads hooks only at start, so one running since before the file was written is
# restarted (domains keep running). Read from timestamps (-C leaves an equal file alone), so a run
# that died in between is finished by the next.
step "libvirt hook that keeps the passt ACL"
install -C -D -m0755 "$HERE/yolobox-libvirt-hook.sh" "$PASST_HOOK"
restorecon -F "$PASST_HOOK"
# Empty: not active since boot.
qemud_started="$(systemctl show --timestamp=unix -p ActiveEnterTimestamp --value virtqemud.service)"
if [[ $qemud_started =~ ^@([0-9]+)$ ]]; then
  if ((BASH_REMATCH[1] <= $(stat -c %Y "$PASST_HOOK"))); then
    systemctl try-restart virtqemud.service
  fi
elif [[ -n $qemud_started ]]; then
  die "cannot read virtqemud's start time: 'systemctl show --timestamp=unix' printed" \
    "'$qemud_started', not @<seconds>. Restart virtqemud by hand (systemctl try-restart" \
    "virtqemud.service) so it loads $PASST_HOOK"
fi

step "host egress table"
/usr/sbin/nft -c -f "$HERE/yolobox-host.nft"
install -C -D -m0644 "$HERE/yolobox-host.nft" "$NFT_DEST"
install -C -D -m0644 "$HERE/yolobox-host.service" "$UNIT_DEST"
systemctl daemon-reload
# The reload is for a unit already active, whose loaded table may differ from the file. Not a
# restart, which would restart virtqemud with it.
systemctl enable --now yolobox-host.service
systemctl reload yolobox-host.service

step "storage pool default"
if ! listed default pool-list --all; then
  "${VIRSH[@]}" pool-define-as default dir --target /var/lib/libvirt/images
  "${VIRSH[@]}" pool-build default
fi
"${VIRSH[@]}" pool-autostart default
listed default pool-list || "${VIRSH[@]}" pool-start default

# The key lives in the operator's 1Password agent, so ask it as the operator.
step "operator key"
operator_home="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
[[ -n $operator_home ]] || die "no home directory for $SUDO_USER"
agent_sock="$operator_home/.1password/agent.sock"
agent_keys="$(sudo -u "$SUDO_USER" env SSH_AUTH_SOCK="$agent_sock" ssh-add -L 2>&1)" || true
printf '\nhost-setup done\n'
awk 'NF == 3 && $3 == "yolobox-operator" { found = 1 } END { exit !found }' <<<"$agent_keys" ||
  printf '%s\n' "Still yours to do: a 1Password SSH Key item (Ed25519) titled exactly" \
    "'yolobox-operator', in a vault that $agent_sock serves. That agent said: $agent_keys"
