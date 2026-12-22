{ lib, stdenvNoCC, makeWrapper, src, version, sourceRev, fzf, openssh, python3, lima, xorriso }:
let
  inherit (stdenvNoCC.hostPlatform) isDarwin;
in
stdenvNoCC.mkDerivation {
  pname = "yolobox";
  inherit version src;
  nativeBuildInputs = [ makeWrapper ];
  dontBuild = true;

  # A host ships only its own driver and the files that driver reads. The commit is patched in
  # too, so a yo built from main builds that tree. YO_LAUNCHER is the wrapper, so the ssh config's
  # hook runs a profile's bin/yo, which survives a garbage collection. The wrapper's PATH is what
  # yo and aws-broker run on the host; the rest runs in the guest.
  installPhase = ''
    lib=$out/libexec/yolobox
    mkdir -p "$lib"
    cp -r yo aws-broker facts.json yolobox_cli "$lib"
    cp -r ${if isDarwin then "lima" else "libvirt linux"} "$lib"
    rm "$lib"/yolobox_cli/${if isDarwin then "libvirt*.py" else "lima.py"}
    substituteInPlace "$lib/yolobox_cli/config.py" \
      --replace-fail 'YO_VERSION = "dev"' 'YO_VERSION = "${version}"' \
      --replace-fail 'YO_SOURCE_REV = "dev"' 'YO_SOURCE_REV = "${sourceRev}"' \
      --replace-fail 'YO_LAUNCHER = ""' "YO_LAUNCHER = \"$out/bin/yo\""
    patchShebangs "$lib/yo" "$lib/aws-broker"
    makeWrapper "$lib/yo" "$out/bin/yo" \
      --prefix PATH : ${lib.makeBinPath
        [ fzf openssh python3 (if isDarwin then lima else xorriso) ]}
  '';

  meta = {
    description = "yolobox — NixOS VM devbox for AI agents, run by Lima on a Mac";
    homepage = "https://github.com/aka-rider/yolobox";
    license = lib.licenses.mit;
    mainProgram = "yo";
    platforms = [ "aarch64-darwin" "aarch64-linux" "x86_64-linux" ];
  };
}
