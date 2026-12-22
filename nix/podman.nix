{ config, yolobox, ... }:
{
  virtualisation.podman.enable = true;
  virtualisation.podman.dockerCompat = true;

  # Healthchecks and container output would flood the journal; k8s-file keeps `podman logs`,
  # bounded. An existing container keeps its old driver until recreated.
  virtualisation.containers.containersConf.settings = {
    containers.log_driver = "k8s-file";
    containers.log_size_max = 10 * 1024 * 1024;
    engine.events_logger = "file";
  };

  # No dockerSocket or podman group: root-equivalent. The socket is the agent's alone.
  systemd.user.sockets.podman = yolobox.agentUnit { wantedBy = [ "sockets.target" ]; };

  # autoPrune runs as root and finds nothing on a rootless box. Volumes are kept.
  systemd.user.services.podman-prune = yolobox.agentUnit {
    description = "Prune stopped containers and unused rootless podman storage";
    startAt = "weekly";
    serviceConfig.Type = "oneshot";
    serviceConfig.ExecStart = "${config.virtualisation.podman.package}/bin/podman system prune -f";
  };
  systemd.user.timers.podman-prune = yolobox.agentUnit { timerConfig.Persistent = true; };
}
