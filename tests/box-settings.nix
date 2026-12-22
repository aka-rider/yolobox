# The settings verify.yml holds to tests/expected-config.json, each a fact no build
# checks: applied to nixosConfigurations.yolobox by `nix eval --apply`.
box:
let
  inherit (box.pkgs) lib;
  inherit (box) config;
  has = lib.flip lib.hasInfix;
  withModule = module: (box.extendModules { modules = [ module ]; }).config;
  extended = size: withModule { yolobox.swapSizeMiB = size; };
  swapSizes = c: map (sw: sw.size) c.swapDevices;

  guestagent = config.systemd.services.lima-guestagent;
  binary = "/mnt/lima-cidata/lima-guestagent";
  ssh = config.services.openssh.settings;
  initrdSshd = config.boot.initrd.systemd.contents."/etc/ssh/sshd_config".text;
  containers = config.virtualisation.containers.containersConf.settings;
  sysctl = config.boot.kernel.sysctl;
  renderedSysctl = config.environment.etc."sysctl.d/60-nixos.conf".text;
  blocked = module: has config.boot.extraModprobeConfig "install ${module} ";
in
{
  # On exactly for the aarch64 guest: only vz has a rosetta share to mount. The one
  # value the two systems differ in, so the expected file holds both.
  rosetta = config.virtualisation.rosetta.enable;

  # The guest agent runs only where Lima's cidata ships its binary; the script check
  # catches a nixos-lima bump that moves the binary.
  guestagentEnable = guestagent.enable;
  guestagentCondition = guestagent.unitConfig.ConditionPathExists;
  guestagentRunsTheBinary = has guestagent.script "${binary} daemon";

  # yo tells stage 2's sshd from the initrd's by the banner word alone. The gateway
  # is exempt from per-source penalties: every host connection comes from it.
  sshBanner = ssh.VersionAddendum;
  sshPenaltyExempt = ssh.PerSourcePenaltyExemptList;
  initrdSshdPenaltiesOff = has initrdSshd "PerSourcePenalties no";
  # Against what stage 2 renders, which sshBanner above pins.
  initrdSshdCarriesStage2Banner = has initrdSshd ssh.VersionAddendum;

  # The operator only from the gateway, and that address dropped off the NIC.
  sshAllowUsers = ssh.AllowUsers;
  firewallDropsSpoofedGateway = has config.networking.firewall.extraCommands
    "iptables -I nixos-fw 1 ! -i enp0s1 -s 192.168.5.2 -j DROP";

  # Freeform toml: a misspelled key evaluates and sends container output to the journal.
  containerLogDriver = containers.containers.log_driver;
  containerEventsLogger = containers.engine.events_logger;

  # Without a terminfo entry every login from Ghostty prints an error.
  ghosttyTerminfo = lib.any
    (p: builtins.match "ghostty-[0-9.]+" p.name != null && p.outputName == "terminfo")
    config.environment.systemPackages;

  sysctlIoUringDisabled = sysctl."kernel.io_uring_disabled";
  sysctlLocalPortRange = sysctl."net.ipv4.ip_local_port_range";
  renderedPtraceScope = has renderedSysctl "kernel.yama.ptrace_scope";
  # The kernel has no such key, and a null value is how it is removed.
  renderedUnprivilegedUsernsClone = has renderedSysctl "unprivileged_userns_clone";

  blockedBluetooth = blocked "bluetooth";
  blockedClsU32 = blocked "cls_u32";
  blockedActGact = blocked "act_gact";
  blockedSchNetem = blocked "sch_netem";
  # The default qdisc.
  blockedSchFqCodel = blocked "sch_fq_codel";

  # A box's own local.nix calls the helpers of nix/lib/args.nix in this form.
  localNixHelpers = lib.filter (lib.hasInfix "/lizard")
    (withModule ({ yolobox, ... }: {
      systemd.tmpfiles.rules = yolobox.agentHomeTmpfiles { dirs = [ "lizard" "lizard${yolobox.display}" ]; };
    })).systemd.tmpfiles.rules;

  # yolobox.swapSizeMiB sizes the swapfile without mkForce; 0 removes the old file.
  swapDefaultApplies =
    swapSizes config == [ box.options.yolobox.swapSizeMiB.default ];
  swapAt4096 = swapSizes (extended 4096);
  swapAt0 = swapSizes (extended 0);
  swapGrowthGuard =
    config.systemd.services."mkswap-var-swapfile".serviceConfig ? ExecStartPre;
  swapRemovedAt0 = lib.elem "r /var/swapfile" (extended 0).systemd.tmpfiles.rules;
}
