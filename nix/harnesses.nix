{ config, lib, pkgs, yolobox, facts, ... }:
let
  launcher = "/etc/yolobox/bin/claude";
  versionsDir = "${facts.agent_home}/.local/share/claude/versions";
  # Each script starts with the one definition of an installed version.
  script = file: args: lib.recursiveUpdate {
    src = [ ./harnesses/yolobox-claude-versions.sh file ];
    runtimeEnv.CLAUDE_VERSIONS_DIR = versionsDir;
    runtimeEnv.CLAUDE_VERSIONS_PATH = lib.makeBinPath [ pkgs.coreutils pkgs.findutils ];
  } args;
  inherit (config.yolobox) scripts;
in
{
  yolobox.scripts = {
    # No runtimeInputs: it execs claude, whose children must keep the project shell's PATH.
    claude = script ./harnesses/claude.sh {
      runtimeEnv.YOLOBOX_AGENT_USER = facts.agent_user;
    };
    yolobox-claude-launcher-keep = script ./harnesses/yolobox-claude-launcher-keep.sh {
      runtimeInputs = [ pkgs.coreutils pkgs.findutils ];
      runtimeEnv.CLAUDE_LAUNCHER = launcher;
      runtimeEnv.CLAUDE_LAUNCHER_LINK = "${facts.agent_home}/.local/bin/claude";
    };
    yolobox-harness-install = script ./harnesses/yolobox-harness-install.sh { };
  };

  # pi shells out to npm to install the packages listed in its settings.
  environment.systemPackages = [ pkgs.nodejs yolobox.herdrPkg ];

  # A copy, so the link in the agent's home has one constant target across rebuilds.
  environment.etc."yolobox/bin/claude" = {
    source = lib.getExe scripts.claude;
    mode = "0555";
  };
  systemd.tmpfiles.rules = yolobox.agentHomeTmpfiles {
    dirs = [ ".local" ".local/bin" ];
    links = [
      { path = ".local/bin/claude"; argument = launcher; }
      { path = ".local/bin/pi"; argument = "${facts.agent_home}/.pi/agent/bin/pi"; }
    ];
  };

  # PathChanged: one download is thousands of writes, past PathModified's trigger limit.
  systemd.user.paths.yolobox-claude-launcher = yolobox.agentUnit {
    wantedBy = [ "paths.target" ];
    pathConfig.PathChanged = [ "%h/.local/bin" "%h/.local/share/claude/versions" ];
  };
  systemd.user.services.yolobox-claude-launcher = yolobox.agentUnit {
    description = "Re-assert the box's claude launcher and prune old versions";
    # A version too fresh to prune becomes prunable with nothing left to change.
    startAt = "hourly";
    # A burst of file events, its own included, must not hit the start limit and fail the path.
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig.Type = "oneshot";
    serviceConfig.ExecStart = lib.getExe scripts.yolobox-claude-launcher-keep;
  };

  # Starts when the user manager does, from a timer and not default.target, which would wait
  # for the whole install. Before the network is up it fails and Restart retries.
  systemd.user.timers.yolobox-harness-install = yolobox.agentUnit {
    wantedBy = [ "timers.target" ];
    timerConfig = { OnStartupSec = 0; AccuracySec = "1s"; };
  };
  systemd.user.services.yolobox-harness-install = yolobox.agentUnit {
    description = "Install claude and pi from their vendors";
    # A vendor outage must be retried past the default burst limit.
    unitConfig.StartLimitIntervalSec = 0;
    after = [ "yolobox-claude-launcher.path" ];
    # ~/.local first, so `claude` is the launcher and pi resolves once it lands.
    path = [ "${facts.agent_home}/.local" ]
      ++ (with pkgs; [ bash coreutils curl gnutar gzip zstd git nodejs findutils gawk gnugrep ])
      ++ [ yolobox.herdrPkg scripts.yolobox-claude-launcher-keep ];
    # Spelled out: the downloaded binaries need them, and PAM may not have set them here.
    environment = {
      NPM_CONFIG_PREFIX = "${facts.agent_home}/.local";
      NIX_LD = "/run/current-system/sw/share/nix-ld/lib/ld.so";
      NIX_LD_LIBRARY_PATH = "/run/current-system/sw/share/nix-ld/lib";
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Restart = "on-failure";
      RestartSec = 20;
      TimeoutStartSec = "20min";
      ExecStart = lib.getExe scripts.yolobox-harness-install;
    };
  };
}
