{ config, lib, pkgs, ... }:
let
  cfg = config.yolobox.swapSizeMiB;
  size = toString cfg;
  # mkswap recreates the file on every boot its size differs, so an oversize value is refused
  # first. The old file is truncated, so only the difference must fit. A full root disk breaks
  # name resolution (dhcpcd cannot write resolv.conf), hence the reserve of 1024 MiB.
  hasRoom = pkgs.writeShellScript "swapfile-has-room" ''
    set -eu
    PATH=${pkgs.coreutils}/bin
    current=$(( $(stat -c %s /var/swapfile 2>/dev/null || echo 0) / 1024 / 1024 ))
    avail=$(df --output=avail --block-size=1M /var | tail -n 1)
    need=$(( ${size} - current + 1024 ))
    if [ "$current" -ne ${size} ] && [ "$avail" -lt "$need" ]; then
      echo "refusing to grow /var/swapfile to ${size} MiB: that needs $need MiB free on /var," \
        "which has $avail; lower yolobox.swapSizeMiB in /etc/yolobox/local.nix" >&2
      exit 1
    fi
  '';
in
{
  options.yolobox.swapSizeMiB = lib.mkOption {
    type = lib.types.ints.unsigned;
    # So that reclaim has somewhere to go before the OOM killer takes a user manager and every
    # rootless container with it.
    default = 16384;
    description = "Size of /var/swapfile in MiB, allocated in full on the root disk; 0 is none.";
  };

  config = {
    swapDevices = lib.optional (cfg > 0) { device = "/var/swapfile"; size = cfg; };
    systemd.services.mkswap-var-swapfile = lib.mkIf (cfg > 0) {
      serviceConfig.ExecStartPre = "${hasRoom}";
    };
    # With 0 the unit is gone and the old file would stay.
    systemd.tmpfiles.rules = lib.mkIf (cfg == 0) [ "r /var/swapfile" ];
  };
}
