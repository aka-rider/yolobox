{ config, lib, pkgs, facts, ... }:
let
  # Each is a socket() (or netns netlink) call away from the agent's autoload, and most
  # network-protocol kernel CVEs arrive that way. vsock, virtiofs, binfmt_misc, overlay, fuse,
  # tun, bridge, veth, nf_*/xt_*, dm_crypt, af_alg, sch_fq_codel and the filesystems must load.
  blockedModules = [
    "cfg80211" "mac80211" "bluetooth" "btusb" # no wireless or bluetooth hardware; AF_BLUETOOTH has a long CVE history
    "sctp" "rds" "tipc" # rare transports nothing on the box speaks
    "x25" "psnap" "llc2" "atm" # legacy link and network layers
    "can" "ieee802154" "phonet" "nfc" # fieldbus, radio and modem families; a VM has no such hardware
    "af_key" # IPsec key socket, unused
    "mctp" "rxrpc" "kcm" "smc" "qrtr" # BMC bus, AFS, message framing, IBM SMC and Qualcomm modems
    "pppoe" "l2tp_ppp" "pptp" "l2tp_core" # no PPP or L2TP links (CVE-2023-4206); pptp parses every GRE packet
    "scsi_transport_iscsi" # its netlink parser gave root (CVE-2021-27365); the disk is virtio-blk
    "xfrm_user" # the IPsec policy socket (CVE-2024-27404)
    # Link kinds the agent can create in its own netns; podman needs bridge and veth, a VPN tun.
    "vxlan" "geneve" "bareudp" "gtp" "hsr" "macsec" "bonding" "team" "ipvlan"
    # net/sched, attachable inside a user namespace; nothing shapes traffic (CVE-2022-2588 gave root).
    "cls_basic" "cls_bpf" "cls_cgroup" "cls_flow" "cls_flower" "cls_fw" "cls_matchall" "cls_route" "cls_u32"
    "act_bpf" "act_connmark" "act_csum" "act_ct" "act_ctinfo" "act_gact" "act_gate" "act_ife"
    "act_meta_mark" "act_meta_skbprio" "act_meta_skbtcindex" "act_mirred" "act_mpls" "act_nat"
    "act_pedit" "act_police" "act_sample" "act_simple" "act_skbedit" "act_skbmod" "act_tunnel_key" "act_vlan"
    # every qdisc but the default sch_fq_codel (CVE-2023-3611, CVE-2023-4623)
    "sch_cake" "sch_cbs" "sch_choke" "sch_codel" "sch_drr" "sch_dualpi2" "sch_etf" "sch_ets" "sch_fq"
    "sch_fq_pie" "sch_gred" "sch_hfsc" "sch_hhf" "sch_htb" "sch_ingress" "sch_mqprio" "sch_multiq"
    "sch_netem" "sch_pie" "sch_plug" "sch_prio" "sch_qfq" "sch_red" "sch_sfb" "sch_sfq" "sch_skbprio"
    "sch_taprio" "sch_tbf" "sch_teql"
  ];

  # The one list of wrappers: null is disabled; the rest stay, exactly as stated here.
  setuidRoot = source: { inherit source; setuid = true; owner = "root"; group = "root"; };
  wheelOnly = { group = "wheel"; permissions = "u+rx,g+x"; };
  capRoot = source: cap:
    { inherit source; capabilities = "${cap}+ep"; owner = "root"; group = "root"; };
  sudoBin = "${config.security.sudo.package.out}/bin";
  shadowBin = "${config.security.loginDefs.package.out}/bin";
  wrappers = {
    # They switch identity by password (no account has one), edit accounts, or are a classic
    # fstab escalation: only privilege-escalation paths here.
    su = null; sg = null; newgrp = null; chsh = null; passwd = null; mount = null; umount = null;
    sudo = setuidRoot "${sudoBin}/sudo" // wheelOnly; # the operator's way to root
    sudoedit = setuidRoot "${sudoBin}/sudoedit" // wheelOnly;
    # PAM's password helper.
    unix_chkpwd = setuidRoot "${config.security.pam.package}/bin/unix_chkpwd";
    newuidmap = capRoot "${shadowBin}/newuidmap" "cap_setuid"; # rootless podman's subuid maps,
    newgidmap = capRoot "${shadowBin}/newgidmap" "cap_setgid"; # file capabilities, not setuid
  };
  # What getcap prints, by name: NixOS adds cap_setpcap, and a setuid wrapper has none.
  keptCaps = lib.mapAttrs (_: w: lib.optionalString (w ? capabilities) (lib.concatStringsSep ","
    (lib.naturalSort [ "cap_setpcap" (lib.removeSuffix "+ep" w.capabilities) ])))
    (lib.filterAttrs (_: w: w != null) wrappers);

  # No wheel, no journal group (the operator's sudo lines), no podman (root-equivalent).
  agentGroups = [ "users" ];
  have = {
    wrappers = lib.attrNames (lib.filterAttrs (_: w: w.enable) config.security.wrappers);
    groups = lib.unique ([ config.users.users.${facts.agent_user}.group ] ++ lib.attrNames
      (lib.filterAttrs (_: g: lib.elem facts.agent_user g.members) config.users.groups));
  };
  want = { wrappers = lib.attrNames keptCaps; groups = agentGroups; };

  sysctls = {
    "kernel.kptr_restrict" = 2;
    "kernel.unprivileged_bpf_disabled" = 1;
    "net.core.bpf_jit_harden" = 2;
    "kernel.io_uring_disabled" = 2;
    "dev.tty.ldisc_autoload" = 0;
    "dev.tty.legacy_tiocsti" = 0;
    "fs.protected_fifos" = 2;
    "fs.protected_regular" = 2;
    "fs.suid_dumpable" = 0;
    # protectKernelImage sets it too; stated here so the box's facts carry it
    "kernel.kexec_load_disabled" = 1;
    # strace -p on the agent's own processes must keep working
    "kernel.yama.ptrace_scope" = 0;
    # nixos-lima sets 0, which lets the agent bind port 22 whenever sshd is not holding it
    "net.ipv4.ip_unprivileged_port_start" = 1024;
    # passt reuses the guest's UDP source port on the host, whose own daemons hold ports in
    # 32768-60999, so the guest stays below that range.
    "net.ipv4.ip_local_port_range" = "10240 32767";
  } // lib.genAttrs (lib.concatMap (scope: [
    "net.ipv4.conf.${scope}.accept_redirects" "net.ipv4.conf.${scope}.secure_redirects"
    "net.ipv4.conf.${scope}.send_redirects" "net.ipv4.conf.${scope}.accept_source_route"
    "net.ipv6.conf.${scope}.accept_redirects" "net.ipv6.conf.${scope}.accept_source_route"
  ]) [ "all" "default" ]) (_: 0);

in
{
  # For the acceptance check inside the box.
  yolobox.facts = {
    YOLOBOX_AGENT_GROUPS = toString agentGroups;
    YOLOBOX_WRAPPERS = toString (lib.mapAttrsToList (name: caps: "${name}=${caps}") keptCaps);
    # One name=value a line: a value may hold several fields.
    YOLOBOX_SYSCTLS = lib.concatStringsSep "\n"
      (lib.mapAttrsToList (key: value: "${key}=${toString value}") sysctls);
    YOLOBOX_KERNEL_PARAMS = toString config.boot.kernelParams;
    YOLOBOX_PROC_OPTIONS = toString config.boot.specialFileSystems."/proc".options;
  };

  # blacklist stops alias autoload, install-false an explicit modprobe.
  boot.blacklistedKernelModules = blockedModules;
  boot.extraModprobeConfig = lib.concatMapStringsSep "\n"
    (m: "install ${m} ${pkgs.coreutils}/bin/false") blockedModules;

  # Forced whole, so each wraps exactly this binary with exactly this privilege.
  security.wrappers = lib.mapAttrs
    (_: w: if w == null then { enable = false; } else lib.mkForce w) wrappers;
  # The agent cannot even exec the setuid sudo wrapper.
  security.sudo.execWheelOnly = lib.mkForce true;
  assertions = [ {
    assertion = have == want;
    message = "The box keeps exactly these setuid and capability wrappers, and the agent holds "
      + "exactly these groups: have ${builtins.toJSON have}, want ${builtins.toJSON want}";
  } ];

  # The agent sees only its own pids, so no cmdline or environ of root's; wheel sees all.
  boot.specialFileSystems."/proc".options =
    [ "hidepid=invisible" "gid=${toString config.users.groups.wheel.gid}" ];
  # logind reads every session's /proc and lacks CAP_SYS_PTRACE, which would exempt it.
  systemd.services.systemd-logind.serviceConfig.SupplementaryGroups = [ "wheel" ];

  # nixpkgs and nixos-lima set some of these lower.
  boot.kernel.sysctl = lib.mapAttrs (_: lib.mkForce) sysctls;
  security.protectKernelImage = true;
  boot.kernelParams = [ "slab_nomerge" "page_alloc.shuffle=1" "debugfs=off" ];
}
