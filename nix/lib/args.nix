# What every module shares: `yolobox`, the box's scripts, and facts.json rendered for them.
{ lib, pkgs, facts, ... }:
let display = ":0"; in
{
  options.yolobox.facts = lib.mkOption {
    type = lib.types.attrsOf lib.types.str;
    description = "Facts of the box, shell-quoted into /etc/yolobox/facts.sh.";
  };
  options.yolobox.scripts = lib.mkOption {
    type = lib.types.attrsOf lib.types.raw;
    description = "Scripts by name: `src`, one file or several, and writeShellApplication's arguments.";
    apply = lib.mapAttrs (name: script: pkgs.writeShellApplication ({
      inherit name;
      text = lib.concatMapStrings builtins.readFile (lib.toList script.src);
    } // removeAttrs script [ "src" ]));
  };

  # A box's own /etc/yolobox/local.nix may use these too, so a changed name or argument breaks
  # that box's next rebuild.
  config._module.args.yolobox = {
    inherit display;

    # Set for every agent process: most start without a login shell.
    agentEnv = {
      DISPLAY = display;
      SSH_AUTH_SOCK = facts.agent_auth_sock;
      AWS_CONFIG_FILE = "${facts.agent_home}/.config/yolobox/aws-config";
      DOCKER_HOST = "unix:///run/user/${toString facts.agent_uid}/podman/podman.sock";
      # pi emits OSC 52 only when told to here: panes have no SSH_* and do have DISPLAY.
      PI_CLIPBOARD_OSC52 = "1";
    };

    # Without ConditionUser the operator's user manager would run it too.
    agentUnit = lib.recursiveUpdate { unitConfig.ConditionUser = facts.agent_user; };

    # The "d" rules own each parent as the agent, else tmpfiles creates them as root and refuses
    # the link as an unsafe path transition. A "-" owner would make the link root's.
    agentHomeTmpfiles = { dirs, links ? [ ] }:
      map (d: "d ${facts.agent_home}/${d} 0755 ${facts.agent_user} users -") dirs
      ++ map (l: "L+ ${facts.agent_home}/${l.path} - ${facts.agent_user} users - ${l.argument}") links;

    herdrPkg = pkgs.callPackage ../pkgs/herdr-bin.nix { };
  };

  # A string or integer as itself, a list as its words, a map of strings as key:value words.
  config.yolobox.facts = lib.mapAttrs' (key: value: {
    name = "YOLOBOX_" + lib.toUpper key;
    value = toString
      (if lib.isAttrs value then lib.mapAttrsToList (k: v: "${k}:${v}") value else value);
  }) facts;
}
