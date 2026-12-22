{ stdenvNoCC, fetchurl }:

# Static upstream binaries. A saved SSH machine needs the same protocol generation as the Mac
# client, so bump version and hashes with it (the manifest is https://herdr.dev/latest.json).
let
  version = "0.9.5";
  hashes = {
    aarch64-linux = "sha256-F9dTby2lCFlSNoDvJ53/ysjkojX05G/o2mwuxEFBiXw=";
    x86_64-linux = "sha256-FNnovItKngEY13wyJm921GHwm0A0LrI3UpYL2J9Zkp0=";
  };
  platform = stdenvNoCC.hostPlatform;
in
stdenvNoCC.mkDerivation {
  pname = "herdr";
  inherit version;
  src = fetchurl {
    url = "https://github.com/herdrdev/herdr/releases/download/v${version}/herdr-linux-${platform.parsed.cpu.name}";
    hash = hashes.${platform.system};
  };
  dontUnpack = true;
  installPhase = ''install -Dm755 "$src" "$out/bin/herdr"'';
  meta.mainProgram = "herdr";
  meta.platforms = builtins.attrNames hashes;
}
