# LUKS2 root: `yo up` feeds the passphrase to an sshd in the initrd, and the seed image's first
# boot encrypts the plain root in place.
{ config, pkgs, lib, utils, facts, ... }:
let
  device = facts.luks_device;
  mapper = facts.luks_mapper;
  cryptsetupUnit = "systemd-cryptsetup@${mapper}.service";
  cidataUnit = "${utils.escapeSystemdPath "/dev/disk/by-label/cidata"}.device";
  deviceUnit = "${utils.escapeSystemdPath device}.device";
  systemd = config.systemd.package;
  # The initrd follows ELF dependencies only, so the scripts' tools are listed here and every bin
  # directory is copied. systemd is the initrd's own.
  inputs = with pkgs;
    [ coreutils gawk gnused gnugrep util-linux cryptsetup e2fsprogs inotify-tools ];
  script = name: config.yolobox.scripts.${name};
  helper = facts.initrd_unlock_helper;
  replyPassword = "${systemd}/lib/systemd/systemd-reply-password";
in
{
  yolobox.scripts = lib.mapAttrs (name: runtimeEnv: {
    inherit runtimeEnv;
    src = ./luks + "/${name}.sh";
    runtimeInputs = inputs ++ [ systemd ];
  }) {
    yolobox-initrd-authorized-keys = { };
    yolobox-luks-encrypt = { };
    ${helper} = {
      YOLOBOX_UNLOCK_REPLY_PASSWORD = replyPassword;
      YOLOBOX_UNLOCK_LUKS_DEVICE = device;
      YOLOBOX_UNLOCK_UNLOCKED_LINE = facts.unlock_unlocked_line;
      YOLOBOX_ASK_DIR = facts.ask_password_dir;
      YOLOBOX_UNLOCK_UNIT = cryptsetupUnit;
      YOLOBOX_UNLOCK_ENCRYPT_UNIT = "${facts.luks_encrypt_unit}.service";
      YOLOBOX_UNLOCK_EXIT_WRONG_KEY = toString facts.unlock_exit_wrong_key;
      YOLOBOX_UNLOCK_EXIT_ENCRYPT_FAILED = toString facts.unlock_exit_encrypt_failed;
      YOLOBOX_UNLOCK_EXIT_UNEXPECTED = toString facts.unlock_exit_unexpected;
    };
  };

  # To read lima's key off the cidata ISO.
  boot.initrd.kernelModules = [ "isofs" ];

  # tries=1: a wrong passphrase fails the unit at once, which is how yolobox-unlock learns it.
  boot.initrd.luks.devices.${mapper} = {
    inherit device;
    allowDiscards = true;
    crypttabExtraOpts = [ "tries=1" ];
  };

  # The only way to deliver the passphrase: the vz serial console is output only.
  boot.initrd.network.enable = true;
  # The initrd resolves no names, and resolved's LLMNR multicast floods a Linux host's log.
  boot.initrd.services.resolved.enable = false;
  boot.initrd.network.ssh = {
    enable = true;
    # The host key is generated per boot, so no private key sits on the unencrypted ESP.
    ignoreEmptyHostKeys = true;
    # The module wants a non-empty list; the real key is read from cidata at boot.
    authorizedKeys = [ "# lima's key is read from cidata at boot" ];
    # Lima's readiness loop fails logins from yo's own address, which penalties would block. Global
    # keywords must precede `Match`.
    extraConfig = ''
      PerSourcePenalties no
      VersionAddendum ${facts.initrd_ssh_banner_mark}
      Match User root
        AuthorizedKeysFile /etc/ssh/yolobox_authorized_keys
    '';
  };

  boot.initrd.systemd.extraBin = {
    cryptsetup = "${pkgs.cryptsetup}/bin/cryptsetup";
    ssh-keygen = "${pkgs.openssh}/bin/ssh-keygen";
    ${helper} = lib.getExe (script helper);
  };
  boot.initrd.systemd.storePaths = [ replyPassword ] ++ map (p: "${p}/bin") inputs
    ++ map script [ "yolobox-initrd-authorized-keys" "yolobox-luks-encrypt" helper ];

  boot.initrd.systemd.services.sshd = {
    wants = [ cidataUnit ];
    after = [ cidataUnit ];
    preStart = ''
      ${lib.getExe (script "yolobox-initrd-authorized-keys")} /etc/ssh/yolobox_authorized_keys
      key=/etc/ssh/ssh_host_ed25519_key
      [ -f $key ] || ssh-keygen -q -t ed25519 -N "" -f $key
    '';
  };

  boot.initrd.systemd.services.${facts.luks_encrypt_unit} = {
    description = "Encrypt ${device} in place before it is opened";
    # requiredBy: a failed encryption fails the open as a dependency, never as a wrong passphrase.
    requiredBy = [ cryptsetupUnit ];
    wants = [ "cryptsetup-pre.target" ];
    requires = [ deviceUnit ];
    after = [ deviceUnit ];
    before = [ cryptsetupUnit "cryptsetup-pre.target" "shutdown.target" ];
    conflicts = [ "shutdown.target" ];
    unitConfig.DefaultDependencies = false;
    # Else switch-root stops this unit and, through Requires=, detaches the root mapping.
    unitConfig.IgnoreOnIsolate = true;
    serviceConfig.Type = "oneshot";
    serviceConfig.RemainAfterExit = true;
    # It waits for the passphrase, then encrypts for hours.
    serviceConfig.TimeoutStartSec = "infinity";
    script = "exec ${lib.getExe (script "yolobox-luks-encrypt")} ${device} yolobox-luks ${mapper}";
  };

  # For resize and luksDump in stage 2.
  environment.systemPackages = [ pkgs.cryptsetup ];

  # Upstream derives the partition from the root device, now /dev/dm-0.
  systemd.services.growpart.script = lib.mkForce ''"${pkgs.cloud-utils.guest}/bin/growpart" ${
    lib.escapeShellArgs (builtins.match "(.*[^0-9])([0-9]+)" device)}'';
}
