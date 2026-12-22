{ config, lib, yolobox, facts, pkgs, ... }:
{
  yolobox.scripts.herdr-agent-lease = {
    src = ./guest/herdr-agent-lease.sh;
    runtimeInputs = [ pkgs.socat ];
    runtimeEnv.HERDR_API_SOCK = "${facts.agent_home}/.config/herdr/herdr.sock";
    runtimeEnv.AGENT_AUTH_SOCK = facts.agent_auth_sock;
  };

  systemd.user.services.herdr-server = yolobox.agentUnit {
    description = "herdr server";
    wantedBy = [ "default.target" ];
    path = [ "/run/current-system/sw" ];
    environment = yolobox.agentEnv;
    # A switch must not stop the server: that kills the panes.
    restartIfChanged = false;
    serviceConfig = {
      Restart = "on-failure";
      RestartSec = 5;
      # Panes inherit this: a runaway build must not outrank system services.
      OOMScoreAdjust = 0;
      ExecStart = "${lib.getExe yolobox.herdrPkg} server";
    };
  };

  # The forwarded agent socket appears after the server starts, so the box holds its own
  # registration.
  systemd.user.paths.herdr-agent-lease = yolobox.agentUnit {
    wantedBy = [ "default.target" ];
    pathConfig.PathExists = facts.agent_auth_sock;
  };

  # A herdr restart ends the lease; keep coming back.
  systemd.user.services.herdr-agent-lease = yolobox.agentUnit {
    description = "Hold the box's SSH agent registration with the herdr server";
    requires = [ "herdr-server.service" ];
    after = [ "herdr-server.service" ];
    partOf = [ "herdr-server.service" ];
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig = {
      Restart = "always";
      RestartSec = 1;
      ExecStart = lib.getExe config.yolobox.scripts.herdr-agent-lease;
    };
  };
}
