# shellcheck shell=bash
# Initrd: copies lima's operator key from the cidata ISO into the file sshd reads for root.
die() {
  echo "yolobox-initrd-authorized-keys: $2" >&2
  exit "$1"
}
[ "$#" -eq 1 ] || die 2 "usage: yolobox-initrd-authorized-keys <output file>"

mnt=$(mktemp -d /tmp/yolobox-cidata.XXXXXX)
trap 'umount "$mnt" 2>/dev/null || true; rmdir "$mnt" 2>/dev/null || true' EXIT
mount -t iso9660 -o ro /dev/disk/by-label/cidata "$mnt"

# Only after the mount: mount makes /run/mount, which outlives switch-root, and 0700 there denies
# user managers their mount watch.
umask 077
# nixos-lima's own program for this (3-argument match is gawk's).
gawk '
  match($0, /^([[:space:]]*)ssh-authorized-keys:/, m) {
    ident = "^" m[1] "[[:space:]]+-[[:space:]]+"; flag = 1; next
  }
  flag && !sub(ident, "") { flag = 0 }
  flag { gsub("\"", ""); print }
' "$mnt/user-data" > "$1.tmp"
[ -s "$1.tmp" ] || die 1 "no ssh-authorized-keys in lima's cidata user-data"
mv "$1.tmp" "$1"
