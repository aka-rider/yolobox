#!/usr/bin/env bash
# What release.yml's jobs share. Run from the root of a checkout.
#   tarball VERSION OUT       archive HEAD into OUT and print its sha256
#   formula URL SHA256 OUT    render homebrew/yolobox.rb into OUT
set -euo pipefail

case $1 in
tarball)
    git archive --format=tar.gz --prefix="yolobox-$2/" -o "$3" HEAD
    shasum -a 256 "$3" | cut -d' ' -f1
    ;;
formula)
    sed -e "s#@URL@#$2#" -e "s#@SHA256@#$3#" homebrew/yolobox.rb >"$4"
    if grep '@[A-Z0-9_]*@' "$4"; then
        echo "::error::$4 still contains an unreplaced @HOLE@" >&2
        exit 1
    fi
    ;;
*) exit 64 ;;
esac
