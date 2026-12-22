# Each project's devbox provides its language servers (there is no direnv, and Zed's npm
# downloads do not run on NixOS), so every server is launched through `lspWrapper`.
{ pkgs, yolobox, ... }:
let
  # Runs the server under the nearest devbox.json, else from PATH. stdout is the protocol, so a
  # cold `devbox install` writes to stderr first.
  lspWrapper = pkgs.writeShellScript "yolobox-lsp" ''
    dir=$PWD
    while [ ! -f "$dir/devbox.json" ]; do
      [ "$dir" != / ] || exec "$@"
      dir=$(dirname "$dir")
    done
    devbox install -c "$dir" >&2
    exec devbox run -c "$dir" -q -- "$@"
  '';
in
{
  # A server-side setting: the Mac's Zed settings are never consulted for remote projects.
  environment.etc."yolobox/lsp/zed-settings.json".text = builtins.toJSON {
    load_direnv = "disabled";
    lsp.basedpyright.binary.path = "${lspWrapper}";
    lsp.basedpyright.binary.arguments = [ "basedpyright-langserver" "--stdio" ];
  };

  # No pi LSP extension here: a second one registers `lsp_diagnostics` twice and pi won't start.
  systemd.tmpfiles.rules = yolobox.agentHomeTmpfiles {
    dirs = [ ".config" ".config/zed" ];
    links = [ { path = ".config/zed/settings.json"; argument = "/etc/yolobox/lsp/zed-settings.json"; } ];
  };
}
