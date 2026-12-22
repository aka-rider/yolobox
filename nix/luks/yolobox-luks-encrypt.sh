# shellcheck shell=bash
# Initrd, before the root opens: a plain ext4 root (the seed's first boot) is encrypted in place,
# a LUKS disk with the label is left alone, any other disk is refused.

# The tools' words are read below.
export LC_ALL=C

die() {
  echo "yolobox-luks-encrypt: ${*:2}" >&2
  exit "$1"
}
[ "$#" -eq 3 ] || die 2 "usage: yolobox-luks-encrypt <device> <label> <mapper>"
device=$1
label=$2
mapper=$3
mib=$((1024 * 1024))
# Room left for the LUKS2 header: the reencryption shortens the device by this much, and the
# encrypted region is padded by it.
header_room_mib=32
header_room=$((header_room_mib * mib))
align=$((4 * mib))

# The private mapping while it is open. Closed in every case, or systemd-cryptsetup cannot open
# the device.
scratch=
on_exit() {
  local rc=$?
  if [ -n "$scratch" ]; then
    rc=5
    cryptsetup close "$scratch" || echo "yolobox-luks-encrypt: ${scratch} still holds ${device}" >&2
  fi
  # An interrupted encryption is not resumed.
  [ "$rc" -eq 0 ] ||
    die "$rc" "failed (exit ${rc}); the box must be recreated: yo destroy --yes && yo bootstrap"
}
trap on_exit EXIT

# The number after "$1:" in the superblock of $2.
fs_field() {
  dumpe2fs -h "$2" | awk -F: -v name="$1" '$1 == name { gsub(/ /, "", $2); print $2 }'
}

# want_numbers OUTCOME (NAME VALUE)...: bash reads an empty or non-numeric string as 0, which
# would move the discard to the start of the device.
want_numbers() {
  local outcome=$1
  shift
  while [ "$#" -gt 0 ]; do
    [[ $2 =~ ^[1-9][0-9]*$ ]] || die 1 "$1 is '$2', not a positive integer; $outcome"
    shift 2
  done
}

# e2fsck exits 1 (fixed) and 2 (reboot advised) leave a consistent filesystem.
fsck_ok() {
  local rc=0
  e2fsck -f -y "$1" || rc=$?
  [ "$rc" -le 2 ] || die 4 "e2fsck on $1 failed with $rc"
}

# A LUKS disk without the label is half encrypted or someone else's: touching it destroys data.
if cryptsetup isLuks "$device"; then
  found=$(cryptsetup luksDump "$device" | sed -nE 's/^Label:[[:space:]]+//p')
  [ "$found" != "$label" ] || exit 0
  die 3 "${device} is LUKS labelled '${found}', not ${label}"
fi
type=$(blkid -o value -s TYPE "$device" || true)
[ "$type" = ext4 ] || die 3 "${device} is ${type:-blank}, not ext4 or LUKS"

echo "yolobox-luks-encrypt: encrypt ${device}"
# Plaintext has nothing to verify a passphrase against: the first answer is the key.
key=$(systemd-ask-password --no-tty --timeout=0 --id=yolobox:luks-encrypt \
  "yolobox: passphrase to encrypt ${device} in place")
[ -n "$key" ] || die 2 "no passphrase given"
fsck_ok "$device"
min=$(resize2fs -P "$device" | awk '{print $NF}')
bs=$(fs_field "Block size" "$device")
total=$(blockdev --getsize64 "$device")
want_numbers "${device} was not shrunk or encrypted" "filesystem minimum size" "$min" \
  "filesystem block size" "$bs" "device size" "$total"
# 5% over the minimum, then rounded up to the alignment. The sector size stays 512: the
# partition length is not a multiple of 4096.
target=$((min + min * 5 / 100 + 1))
region=$(((target * bs + header_room + align - 1) / align * align))
[ "$((region + header_room))" -le "$total" ] ||
  die 7 "${device} is too full: this needs $((region + header_room)) bytes of ${total};" \
    "${device} is still plaintext"
resize2fs "$device" "$target"
# A key file is taken byte for byte, so no newline.
printf '%s' "$key" | cryptsetup reencrypt --batch-mode --progress-frequency 30 \
  --encrypt --type luks2 --cipher aes-xts-plain64 --key-size 512 --pbkdf argon2id \
  --reduce-device-size "${header_room_mib}M" --device-size "$region" --key-file - "$device"

# A private name: systemd fscks and mounts the moment /dev/mapper/<mapper> exists.
printf '%s' "$key" |
  cryptsetup open --allow-discards --key-file - "$device" "${mapper}-finalize"
scratch=${mapper}-finalize
opened=/dev/mapper/${scratch}
offset_sectors=$(cryptsetup status "$scratch" | awk '/offset:/ {print $2}')
bs=$(fs_field "Block size" "$opened")
fs_blocks=$(fs_field "Block count" "$opened")
want_numbers "nothing was discarded on ${device}" offset_sectors "$offset_sectors" \
  "filesystem block size" "$bs" "filesystem block count" "$fs_blocks"
# The unshrunk tail and reencrypt's temporary copy still hold plaintext. cryptsetup counts
# sectors of 512 whatever the encryption sector size is.
tail=$((offset_sectors * 512 + fs_blocks * bs))
if [ "$tail" -lt "$total" ]; then
  extent=(--offset "$tail" --length $((total - tail)) "$device")
  # Without a write-zeroes offload only discard: zeroing would grow the image file by the tail.
  # A test points the directory elsewhere.
  partition=${YOLOBOX_SYSFS_BLOCK:-/sys/class/block}/${device##*/}
  max=$(cat "${partition}/../queue/write_zeroes_max_bytes" || true)
  if [[ $max =~ ^[1-9][0-9]*$ ]]; then
    blkdiscard -z -f "${extent[@]}"
  else
    echo "yolobox-luks-encrypt: ${device} offloads no write-zeroes (${max:-unknown}); the old" \
      "plaintext is only discarded, which a host that ignores discard keeps"
  fi
  blkdiscard -f "${extent[@]}"
fi
fsck_ok "$opened"
resize2fs "$opened"
cryptsetup close "$scratch"
scratch=
# The label is the last write: seeing it means the disk is done.
cryptsetup config --label "$label" "$device"
echo "yolobox-luks-encrypt: encrypt done"
