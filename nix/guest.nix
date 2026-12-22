# The guest half of `yo`. Both accounts run it.
{ config, lib, pkgs, ... }:
{
  yolobox.scripts.yolobox-guest = {
    src = ./guest/yolobox-guest.sh;
    # No nodejs or podman: runtimeInputs prefix PATH and would shadow the agent's npm and the
    # rootless podman wrapper.
    runtimeInputs = with pkgs; [ coreutils findutils gawk gnugrep gnused git curl dnsutils ];
  };
  environment.systemPackages = [ config.yolobox.scripts.yolobox-guest ];

  # Every script of the box, so CI builds them all: shellcheck runs only in a build.
  system.build.yoloboxScripts =
    pkgs.linkFarmFromDrvs "yolobox-scripts" (lib.attrValues config.yolobox.scripts);
}
