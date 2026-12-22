{ config, lib, pkgs, yolobox, ... }:
let
  DISPLAY = yolobox.display;
  systemd = config.systemd.package;
in
{
  yolobox.scripts.yolobox-xvfb = {
    src = ./display/yolobox-xvfb.sh;
    runtimeInputs = [ pkgs.xvfb systemd ];
    runtimeEnv.YOLOBOX_XVFB_DISPLAY = DISPLAY;
    # nixpkgs#3441, "cannot find xkbcomp".
    runtimeEnv.YOLOBOX_XVFB_XKBDIR = "${pkgs.xkeyboard_config}/etc/X11/xkb";
  };
  yolobox.scripts.yolobox-screen-record = {
    src = ./display/yolobox-screen-record.sh;
    # nixpkgs' default ffmpeg has no x11grab.
    runtimeInputs = [ pkgs.ffmpeg-full pkgs.coreutils systemd ];
  };

  # The agent's user units: a system unit logs to the system journal, which the agent must not read.
  systemd.user.services.xvfb = yolobox.agentUnit {
    description = "Virtual X display ${DISPLAY}";
    # The display comes back however often it dies.
    unitConfig.StartLimitIntervalSec = 0;
    wantedBy = [ "default.target" ];
    serviceConfig = {
      # openbox starts after Xvfb accepts connections. The ready signal comes from a child.
      Type = "notify";
      NotifyAccess = "all";
      Restart = "always";
      RestartSec = 2;
      ExecStart = lib.getExe config.yolobox.scripts.yolobox-xvfb;
    };
  };
  systemd.user.services.openbox = yolobox.agentUnit {
    description = "openbox on the virtual display";
    wantedBy = [ "default.target" ];
    after = [ "xvfb.service" ];
    requires = [ "xvfb.service" ];
    environment = { inherit DISPLAY; };
    serviceConfig.Restart = "always";
    serviceConfig.ExecStart = "${pkgs.openbox}/bin/openbox";
  };

  systemd.tmpfiles.rules = yolobox.agentHomeTmpfiles { dirs = [ "artifacts" ]; };

  # Playwright's browser downloads do not run on NixOS.
  environment.variables.PLAYWRIGHT_MCP_EXECUTABLE_PATH = lib.getExe pkgs.chromium;
  environment.variables.PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "true";

  fonts.packages = with pkgs; [ dejavu_fonts liberation_ttf noto-fonts noto-fonts-color-emoji ];
  environment.systemPackages = with pkgs; [ chromium xdotool maim ffmpeg-full ]
    ++ [ config.yolobox.scripts.yolobox-screen-record ];
}
