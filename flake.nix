{
  description = "yolobox: NixOS VM devbox for AI agents";

  inputs = {
    nixpkgs.url = "git+https://github.com/NixOS/nixpkgs.git?ref=nixos-26.11";
    nixos-lima = {
      url = "git+https://github.com/nixos-lima/nixos-lima.git";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.nixpkgs-unstable.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, nixos-lima }:
    let
      inherit (nixpkgs) lib;
      # The release workflow writes .version from the tag.
      version = lib.fileContents ./.version;
      facts = lib.importJSON ./facts.json;
      # A box runs its host's CPU. nixpkgs dropped x86_64-darwin, so an Intel Mac gets yo from brew.
      linuxSystems = [ "aarch64-linux" "x86_64-linux" ];
      # What nix cannot learn purely: yo passes it in, with --impure.
      env = name: fits: want:
        let value = builtins.getEnv name;
        in if fits value then value else throw
          "${name} is \"${value}\", not ${want} (nix sees no variable without --impure)";
      is = re: value: builtins.match re value != null;
      # The operator mirrors the host user. Judged here, not in a module assertion: a name that
      # collides with another account's makes users.users throw first.
      username = env facts.nix_env_username
        (u: is facts.operator_account_re u && !lib.elem u [ "root" facts.agent_user ])
        "a plain lowercase unix name other than root and ${facts.agent_user}";
      # Optional. It reaches the kernel, DHCP and any mesh VPN.
      hostname = env facts.nix_env_hostname (n: n == "" || is facts.hostname_label_re n)
        "one DNS label of lowercase letters, digits and '-'";
      # Stamped into the box for `yolobox-guest rebuild`, so required: unset would delete the stamp.
      flakeRef = env facts.nix_env_flake_ref (r: r != "") "the flake ref you build from";
      system = builtins.currentSystem;
      guestSystem = if lib.elem system linuxSystems then system else
        throw "the box is no ${system}: pass --eval-system aarch64-linux or x86_64-linux";
    in {
      packages = lib.genAttrs ([ "aarch64-darwin" ] ++ linuxSystems) (system: rec {
        default = yolobox;
        yolobox = nixpkgs.legacyPackages.${system}.callPackage ./nix/pkgs/yolobox.nix {
          src = self;
          inherit version;
          # A dirty tree has no rev: yo then builds its release tag, like a brew yo.
          sourceRev = self.rev or "dev";
        };
      });

      # seq, so an invalid variable fails at once, not when some module happens to read it.
      nixosConfigurations.yolobox = builtins.seq (username + hostname + flakeRef) (lib.nixosSystem {
        system = guestSystem;
        specialArgs = {
          inherit username version flakeRef facts;
          hostname = if hostname == "" then facts.default_instance else hostname;
        };
        modules = [ nixos-lima.nixosModules.lima ] ++ map (m: ./nix + "/${m}.nix")
          [ "lib/args" "base" "swap" "luks" "podman" "harnesses" "herd-server" "display" "lsp"
            "guest" "egress" "hardening" ];
      });
    };
}
