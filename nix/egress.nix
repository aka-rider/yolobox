{ pkgs, facts, ... }:
let
  unit = "${facts.egress_unit}.service";
  load = "${pkgs.nftables}/bin/nft --file ${./egress/yolobox-egress.nft}";
in
{
  # A table of its own: networking.nftables would switch the firewall backend. No ExecStop:
  # stopping the unit must never open the box.
  systemd.services.${facts.egress_unit} = {
    description = "Reject guest traffic to the host and private networks";
    wantedBy = [ "sysinit.target" ];
    before = [ "network-pre.target" "sysinit.target" ];
    unitConfig.DefaultDependencies = false;
    # A restart would restart every unit requiring this one; a reload swaps the table atomically.
    reloadIfChanged = true;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = load;
      ExecReload = load;
    };
  };

  # Fail closed: without the table there is no address.
  systemd.services.dhcpcd = { requires = [ unit ]; after = [ unit ]; };

  # The table rejects the multicast DHCPv6 uses, and dhcpcd would log every try; SLAAC suffices.
  networking.dhcpcd.extraConfig = "nodhcp6";

  environment.systemPackages = [ pkgs.nftables ];
}
