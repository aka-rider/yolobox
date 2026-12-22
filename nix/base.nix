{ config, pkgs, modulesPath, username, lib, version, hostname, flakeRef, yolobox, facts, ... }:
let
  opProxy = { name, listen, target }: {
    systemd.sockets.${name} = {
      description = "Agent-owned socket proxied to the operator's ${name} forward";
      # Wanted by no target: accepting before its forward exists fails boot-time clients.
      socketConfig = {
        ListenStream = listen;
        SocketUser = facts.agent_user;
        SocketGroup = "users";
        SocketMode = "0600";
      };
    };
    # The socket stays up while a forward goes and comes back: the proxy connects per client.
    systemd.paths.${name} = {
      wantedBy = [ "paths.target" ];
      pathConfig = { PathExists = target; Unit = "${name}.socket"; };
    };
    systemd.services.${name} = {
      description = "Proxy the ${name} socket to its operator-owned forward";
      requires = [ "${name}.socket" ];
      after = [ "${name}.socket" ];
      serviceConfig = {
        User = username;
        NoNewPrivileges = true;
        PrivateTmp = true;
        # A bug in proxyd would run as the operator, so it gets only what copying between unix
        # sockets needs.
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateNetwork = true;
        RestrictAddressFamilies = "AF_UNIX";
        SystemCallFilter = "@system-service";
        CapabilityBoundingSet = "";
        ExecStart = "${config.systemd.package}/lib/systemd/systemd-socket-proxyd ${target}";
      };
    };
  };

  opProxies = [
    (opProxy {
      name = facts.op_agent_proxy_unit;
      listen = facts.agent_auth_sock;
      target = facts.op_guest_sock;
    })
    (opProxy {
      name = facts.aws_broker_proxy_unit;
      listen = facts.agent_aws_broker_sock;
      target = facts.aws_broker_guest_sock;
    })
  ];
in
{
  # local.nix customizes a running box without a checkout. The skip variable makes an evaluation
  # match CI's.
  imports = [ (modulesPath + "/profiles/qemu-guest.nix") ] ++ opProxies ++ lib.optional
    (builtins.getEnv "YOLOBOX_SKIP_LOCAL_NIX" != "1" && builtins.pathExists /etc/yolobox/local.nix)
    /etc/yolobox/local.nix;

  # The 249 MiB ESP holds one retained kernel generation beside the incoming one, no more.
  boot.loader.grub = {
    device = "nodev";
    efiSupport = true;
    efiInstallAsRemovable = true;
    configurationLimit = 1;
  };
  fileSystems."/boot" = { device = "/dev/vda1"; fsType = "vfat"; };
  fileSystems."/" = {
    device = "/dev/mapper/${facts.luks_mapper}";
    fsType = "ext4";
    options = [ "noatime" "nodiratime" "discard" ];
  };
  # growpart grows vda2 at boot; `yo disk-grow` grows LUKS and ext4, which need the passphrase.
  boot.growPartition = true;
  boot.kernelPackages = pkgs.linuxPackages_latest;
  # nixos-lima sets this knob of the removed -hardened kernels; mainline warns about it.
  boot.kernel.sysctl."kernel.unprivileged_userns_clone" = lib.mkForce null;

  # Unbounded, coredumps and the journal fill a box disk.
  systemd.coredump.settings.Coredump.MaxUse = "1G";
  services.journald.settings.Journal.SystemMaxUse = "512M";

  services.lima.enable = true;
  # A switch must not restart these: Lima's forwards break. A libvirt box's cidata ships no
  # guestagent; gate on the binary, never the host OS.
  systemd.services.lima-init.restartIfChanged = lib.mkForce false;
  systemd.services.lima-guestagent.restartIfChanged = false;
  systemd.services.lima-guestagent.unitConfig.ConditionPathExists =
    "/mnt/lima-cidata/lima-guestagent";
  # nixos-lima links it into the root-only cidata mount, which every user manager fails to read.
  environment.etc.environment.enable = false;

  # Upstream makes the user manager a preferred OOM victim, and with it every rootless container.
  systemd.services."user@" = {
    overrideStrategy = "asDropin";
    serviceConfig.OOMScoreAdjust = -500;
  };

  networking.hostName = hostname;
  # nixos-lima enables NAT and with it forwarding; the box routes for nobody.
  networking.nat.enable = lib.mkForce false;
  users.mutableUsers = true;
  system.stateVersion = "25.11";

  # The operator: the account lima's cidata created, named after the host user. isSystemUser,
  # because NixOS refuses a normal user below uid 1000 and the uid is 501.
  users.users.${username} = {
    isSystemUser = true;
    group = "users";
    uid = facts.operator_uid;
    home = "/home/${username}${facts.operator_home_suffix}";
    extraGroups = [ "wheel" ];
    shell = pkgs.zsh;
  };

  # Never uid 501 and never lima's cidata account (lima-init adds that to wheel on every boot).
  # No supplementary group: systemd-journal would read the operator's sudo lines.
  users.users.${facts.agent_user} = {
    isNormalUser = true;
    uid = facts.agent_uid;
    group = "users";
    home = facts.agent_home;
    shell = pkgs.zsh;
    autoSubUidGidRange = true;
    hashedPassword = "!";
    # The user manager runs from boot, not first login: it installs the harnesses.
    linger = true;
  };

  users.users.root.hashedPassword = "!";

  # With mutableUsers hashedPassword applies only at account creation, so lock on every activation.
  system.activationScripts.lockRootAndAgent = {
    deps = [ "users" ];
    text = ''
      for account in root ${facts.agent_user}; do
        ${pkgs.shadow}/bin/passwd -q -l "$account"
      done
    '';
  };

  # github.com's published host keys, so the first clone needs no trust-on-first-use prompt.
  programs.ssh.knownHosts = lib.mapAttrs
    (_: publicKey: { hostNames = [ "github.com" ]; inherit publicKey; }) {
      github-ed25519 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl";
      github-ecdsa = "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=";
      github-rsa = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=";
    };

  services.openssh.enable = true;
  # Only the key types yo pins: it refuses any other, and nixpkgs' default grows with OpenSSH.
  services.openssh.hostKeys = map (type: {
    inherit type;
    path = "/etc/ssh/ssh_host_${type}_key";
  } // lib.optionalAttrs (type == "rsa") { bits = 4096; }) facts.ssh_host_key_types;
  # Port 22 opens on Lima's NAT NIC alone.
  services.openssh.openFirewall = false;
  networking.firewall.interfaces.${facts.guest_nic}.allowedTCPPorts = [ facts.guest_ssh_port ];
  services.openssh.settings = {
    PasswordAuthentication = false;
    KbdInteractiveAuthentication = false;
    PermitRootLogin = "no";
    # A socket left by a dead master must not refuse the next reverse forward.
    StreamLocalBindUnlink = true;
    # Only from the gateway, where yo arrives: the agent holds a 1Password agent that serves the
    # operator's key, so loopback or a mesh VPN must be no way in.
    AllowUsers = map (user: "${user}@${facts.gateway}") [ username facts.agent_user ];
    # A penalty on the gateway locks the host out. yo reads the banner mark before it offers root.
    PerSourcePenaltyExemptList = facts.gateway;
    VersionAddendum = facts.stage2_ssh_banner_mark;
  };
  # An external sftp-server runs through the login shell, which sources the agent's ~/.zshenv.
  services.openssh.sftpServerExecutable = "internal-sftp";
  # A firewall start flushes the chain, so this needs no stop command.
  networking.firewall.extraCommands = ''
    iptables -I nixos-fw 1 ! -i ${facts.guest_nic} -s ${facts.gateway} -j DROP
  '';
  # The agent's keys are root's file, never agent-writable. sshd runs the command as root, and
  # refuses a path in the group-writable /nix/store, so the file is copied into /etc (mode set).
  environment.etc.${lib.removePrefix "/etc/" facts.agent_keys_command} = {
    mode = "0555";
    text = ''
      #!${pkgs.runtimeShell}
      exec ${pkgs.coreutils}/bin/cat ${lib.escapeShellArg "/etc/ssh/authorized_keys.d/${username}"}
    '';
  };
  # `Match all`, or later extraConfig lines would apply to the agent only.
  services.openssh.extraConfig = ''
    Match User ${facts.agent_user}
      AuthorizedKeysFile none
      AuthorizedKeysCommand ${facts.agent_keys_command}
      AuthorizedKeysCommandUser root
    Match all
  '';

  systemd.tmpfiles.rules =
    [ "d ${builtins.dirOf facts.op_guest_sock} 0700 ${username} users -" ];

  environment.localBinInPath = true;

  # Without it every login from Ghostty, kitty and others warns about a missing terminal definition.
  environment.enableAllTerminfo = true;

  # Never replaces an inherited value: a herdr pane's SSH_AUTH_SOCK follows the registered agent.
  environment.extraInit = ''
    if [ "$(id -un)" = ${facts.agent_user} ]; then
      ${lib.concatStringsSep "\n  " (lib.mapAttrsToList
        (name: value: "export ${name}=\"\${${name}:-${value}}\"") yolobox.agentEnv)}
    fi
  '';

  security.sudo.wheelNeedsPassword = false;
  programs.zsh.enable = true;

  # Downloaded .NET language servers abort without ICU and crash-loop into coredumps.
  programs.nix-ld.enable = true;
  programs.nix-ld.libraries = with pkgs; [ stdenv.cc.cc.lib zlib openssl icu ];

  programs.git.enable = true;
  # Writes the filter.lfs entries too; without them an LFS clone checks out pointer files.
  programs.git.lfs.enable = true;
  # Lets a push into a checked-out branch update the worktree.
  programs.git.config.receive.denyCurrentBranch = "updateInstead";
  programs.git.config.init.defaultBranch = "main";

  # Its telemetry db would live under ~/.aws, where nothing may be written.
  environment.variables.AWS_CLI_SESSION_ID_DISABLED = "true";
  # Caps dev/test DWARF for every project.
  environment.variables.CARGO_PROFILE_DEV_DEBUG = "line-tables-only";

  # Only an aarch64 guest runs under vz with the rosetta share; `nofail` would race systemd-binfmt.
  virtualisation.rosetta = lib.mkIf pkgs.stdenv.hostPlatform.isAarch64 {
    enable = true;
    mountTag = "vz-rosetta";
  };

  environment.systemPackages = with pkgs; [
    helix ripgrep fd bat jq yq-go tmux fzf zoxide eza btop traceroute delta gh shellcheck shfmt
    cloc sqlite curl wget dnsutils unzip devbox awscli2 xclip
  ];

  environment.etc.${lib.removePrefix "/etc/" facts.version_stamp}.text = version + "\n";
  environment.etc.${lib.removePrefix "/etc/" facts.flake_ref_stamp}.text = flakeRef + "\n";
  # The one place yolobox.facts is rendered, for `. /etc/yolobox/facts.sh`.
  environment.etc."yolobox/facts.sh".text = lib.concatStrings
    (lib.mapAttrsToList (key: value: "${key}=${lib.escapeShellArg value}\n") config.yolobox.facts);

  # A bare `nixos-rebuild` knows none of the three variables, so say what to run instead.
  nix.nixPath = [
    "nixpkgs=flake:nixpkgs"
    "nixos-config=${pkgs.writeText "nixos-config.nix" ''
      throw "built from a flake ref: run `yolobox-guest rebuild switch` (or `boot`) instead"
    ''}"
  ];

  nix.settings.experimental-features = [ "nix-command" "flakes" "fetch-closure" "ca-derivations" ];
  nix.settings.auto-optimise-store = true;
}
