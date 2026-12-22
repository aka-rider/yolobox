"""Behaviour of the three initrd scripts in nix/luks/, run for real under bash.

The fakes append their argv to a log file, so the tests read what the scripts
did to the disk and to systemd.

Skipped on a Mac: the unlock tests (the helper's `wait -n -p` needs bash 5.1)
and the keys tests that run lima's gawk program.
"""

import os
import select
import shutil
import signal
import subprocess
import unittest

from shell_harness import (
    BASH,
    FACTS,
    REPO,
    ShellCase,
    needs_tool,
    require_tool,
)

LUKS_DIR = REPO / "nix" / "luks"
ENCRYPT = LUKS_DIR / "yolobox-luks-encrypt.sh"
UNLOCK = LUKS_DIR / "yolobox-unlock.sh"
KEYS = LUKS_DIR / "yolobox-initrd-authorized-keys.sh"

MIB = 1024 * 1024
GIB = 1024 * MIB
# What the fakes report about the disk; the shrink target is min x 1.05 + 1.
FS_MIN_BLOCKS = 1000000
FS_BLOCKS = 2000000
FS_BLOCK_SIZE = 4096
FS_TARGET = FS_MIN_BLOCKS + FS_MIN_BLOCKS // 20 + 1
# Data offset of the LUKS mapping, in 512-byte sectors (16 MiB).
MAPPER_OFFSET_SECTORS = 32768
DEVICE_BYTES = 400 * GIB
# The shrunken filesystem plus 32 MiB of header room, rounded up to 4 MiB.
REGION = -(-(FS_TARGET * FS_BLOCK_SIZE + 32 * MIB) // (4 * MIB)) * (4 * MIB)
# Where the plaintext tail starts: the data offset plus the filesystem.
TAIL = MAPPER_OFFSET_SECTORS * 512 + FS_BLOCKS * FS_BLOCK_SIZE

DEVICE = "/dev/fake"
LABEL = "yolobox-luks"
# Not "root": a mapper name that leaked from the script would fail here.
MAPPER = "mapped"
# The private name the partition is opened under to grow the filesystem.
SCRATCH = MAPPER + "-finalize"
PASSPHRASE = "k" * 64
RECREATE = "yo destroy --yes && yo bootstrap"
# luksDump of a finished disk: the label is the last thing written.
DUMP_FINISHED = "LUKS header information\nLabel:          %s\n" % LABEL
# LUKS disks that are not finished: someone else's, and an unlabelled one.
DUMPS_NOT_OURS = (
    "LUKS header information\nLabel:          other\n",
    "LUKS header information\n",
)


def exit_code(name):
    """The exit code facts.json gives the unlock helper's verdict `name`."""
    return FACTS["unlock_exit_" + name]


FAKES = {
    "cryptsetup": """
echo "cryptsetup $*" >> "$FAKE_LOG"
case "$1" in
  isLuks) exit "${FAKE_ISLUKS_RC:-0}" ;;
  luksDump) cat "$FAKE_LUKSDUMP" ;;
  status) echo "${FAKE_STATUS_OFFSET-  offset:  32768 sectors}" ;;
  reencrypt) echo "stdin_bytes $(wc -c | tr -d ' ')" >> "$FAKE_LOG"; exit "${FAKE_REENCRYPT_RC:-0}" ;;
  open) echo "stdin_bytes $(wc -c | tr -d ' ')" >> "$FAKE_LOG" ;;
  close) exit "${FAKE_CLOSE_RC:-0}" ;;
esac
exit 0
""",
    "blkid": """
echo "blkid $*" >> "$FAKE_LOG"
[ -n "${FAKE_BLKID_TYPE:-}" ] || exit 2
echo "$FAKE_BLKID_TYPE"
""",
    "e2fsck": """
echo "e2fsck $*" >> "$FAKE_LOG"
case "$*" in */dev/mapper/*) exit "${FAKE_E2FSCK_MAPPER_RC:-1}" ;; esac
exit "${FAKE_E2FSCK_RC:-1}"
""",
    "resize2fs": """
echo "resize2fs $*" >> "$FAKE_LOG"
if [ "$1" = -P ]; then
  echo "resize2fs 1.47 (fake)" >&2
  echo "Estimated minimum size of the filesystem: ${FAKE_FS_MIN-1000000}"
  exit 0
fi
case "$*" in */dev/mapper/*) exit "${FAKE_RESIZE2FS_MAPPER_RC:-0}" ;; esac
exit "${FAKE_RESIZE2FS_RC:-0}"
""",
    "dumpe2fs": """
[ -z "${FAKE_DUMPE2FS_ERR:-}" ] || echo "$FAKE_DUMPE2FS_ERR" >&2
echo "Block count:              ${FAKE_BLOCK_COUNT:-2000000}"
[ "${FAKE_BLOCK_SIZE-4096}" = omit ] || echo "Block size:               ${FAKE_BLOCK_SIZE-4096}"
""",
    "blockdev": """
[ "${FAKE_DEVICE_BYTES}" = omit ] || echo "${FAKE_DEVICE_BYTES}"
""",
    "blkdiscard": """
echo "blkdiscard $*" >> "$FAKE_LOG"
exit "${FAKE_BLKDISCARD_RC:-0}"
""",
    "systemd-ask-password": """
echo "systemd-ask-password $*" >> "$FAKE_LOG"
[ -n "${FAKE_ASK_EMPTY:-}" ] || printf 'k%.0s' $(seq 64)
echo
""",
}


class EncryptScript(ShellCase):
    def setUp(self):
        super().setUp()
        for name, body in FAKES.items():
            self.fake(name, "#!/bin/sh" + body)
        self.log = self.tmp / "log"
        self.log.touch()
        self.luksdump = self.tmp / "luksdump"
        self.luksdump.write_text("LUKS header information\n")
        # /sys/class/block/<dev>/../queue, with the offload on unless a test says not.
        self.sysfs = self.tmp / "sysfs"
        (self.sysfs / "fake").mkdir(parents=True)
        (self.sysfs / "queue").mkdir()
        self.set_write_zeroes_max("33554432")
        self.env.update(
            FAKE_LOG=str(self.log),
            FAKE_LUKSDUMP=str(self.luksdump),
            FAKE_DEVICE_BYTES=str(DEVICE_BYTES),
            FAKE_ISLUKS_RC="1",
            FAKE_BLKID_TYPE="ext4",
            YOLOBOX_SYSFS_BLOCK=str(self.sysfs),
        )

    def run_encrypt(self, args=(DEVICE, LABEL, MAPPER), **env):
        return self.run_bash(ENCRYPT, *args, env=env)

    def set_write_zeroes_max(self, text):
        (self.sysfs / "queue" / "write_zeroes_max_bytes").write_text(text)

    def calls(self):
        return self.lines(self.log)

    def called(self, prefix):
        return [c for c in self.calls() if c.startswith(prefix)]

    def assertPrivateMapping(self):
        """The grow only ever names the scratch mapping: systemd mounts the real one
        the moment it exists."""
        for call in self.calls():
            if call.startswith(("cryptsetup open", "cryptsetup close")) or (
                "/dev/mapper/" in call
            ):
                self.assertIn(SCRATCH, call)


class TestEncrypt(EncryptScript):
    def test_a_plain_ext4_disk_is_encrypted_in_place_cleared_and_labelled_last(self):
        result = self.run_encrypt()
        self.assertExit(result, 0)
        self.assertEqual(
            self.calls()[-1], "cryptsetup config --label %s %s" % (LABEL, DEVICE)
        )
        self.assertPrivateMapping()
        (ask,) = self.called("systemd-ask-password")
        self.assertIn("--id=yolobox:luks-encrypt", ask)
        # Without a trailing newline: a key file is taken byte for byte.
        self.assertEqual(self.called("stdin_bytes"), ["stdin_bytes 64"] * 2)
        said = result.stdout + result.stderr + "\n".join(self.calls())
        self.assertNotIn(PASSPHRASE, said)
        (reencrypt,) = self.called("cryptsetup reencrypt")
        self.assertIn("--device-size %d " % REGION, reencrypt + " ")
        self.assertIn("--reduce-device-size 32M", reencrypt)
        # vda2's length is not a multiple of 4096: that sector size would fail
        # after the data was already rewritten.
        self.assertNotIn("--sector-size", reencrypt)
        # Discard is advisory (qemu's default ignores it), so the plaintext tail is
        # overwritten first; the discard after it gives the image its holes.
        extent = "--offset %d --length %d %s" % (TAIL, DEVICE_BYTES - TAIL, DEVICE)
        self.assertEqual(
            self.called("blkdiscard"),
            ["blkdiscard -z -f " + extent, "blkdiscard -f " + extent],
        )

    def test_without_a_write_zeroes_offload_the_tail_is_only_discarded_and_it_says_so(
        self,
    ):
        # Zeroing by hand would grow the image file by the whole tail.
        for value in ("0", "lizard", "", "-1", None):
            with self.subTest(write_zeroes_max_bytes=value):
                self.log.write_text("")
                if value is None:
                    (self.sysfs / "queue" / "write_zeroes_max_bytes").unlink()
                else:
                    self.set_write_zeroes_max(value)
                result = self.run_encrypt()
                self.assertExit(result, 0)
                (discard,) = self.called("blkdiscard")
                self.assertNotIn("-z", discard)
                self.assertIn("offloads no write-zeroes", result.stdout)

    def test_the_device_must_hold_the_region_and_its_headers(self):
        result = self.run_encrypt(FAKE_DEVICE_BYTES=str(REGION + 32 * MIB - 1))
        self.assertExit(result, 7)
        self.assertIn("%s is still plaintext" % DEVICE, result.stderr)
        self.assertIn(RECREATE, result.stderr)
        self.assertEqual(self.called("resize2fs " + DEVICE), [])
        self.assertEqual(self.called("cryptsetup reencrypt"), [])
        self.assertExit(self.run_encrypt(FAKE_DEVICE_BYTES=str(REGION + 32 * MIB)), 0)

    def test_e2fsck_exits_0_to_2_are_clean_and_3_or_more_stops_the_run(self):
        for rc, code in ((0, 0), (1, 0), (2, 0), (3, 4), (4, 4)):
            with self.subTest(e2fsck_exit=rc):
                self.log.write_text("")
                result = self.run_encrypt(FAKE_E2FSCK_RC=str(rc))
                self.assertExit(result, code)
                if code:
                    said = "e2fsck on %s failed with %d" % (DEVICE, rc)
                    self.assertIn(said, result.stderr)
                    self.assertIn(RECREATE, result.stderr)
                    self.assertEqual(self.called("resize2fs " + DEVICE), [])

    def test_an_empty_passphrase_is_refused_before_anything_is_changed(self):
        result = self.run_encrypt(FAKE_ASK_EMPTY="1")
        self.assertExit(result, 2)
        self.assertIn("no passphrase given", result.stderr)
        self.assertEqual(self.called("cryptsetup open"), [])
        self.assertEqual(self.called("resize2fs " + DEVICE), [])

    def test_a_failure_after_the_rewrite_starts_never_labels_the_disk(self):
        # The scratch mapping is closed, and the box must be recreated.
        for name, env, code, closed in (
            ("reencrypt", {"FAKE_REENCRYPT_RC": "1"}, 1, False),
            ("discard", {"FAKE_BLKDISCARD_RC": "1"}, 5, True),
            ("grow", {"FAKE_RESIZE2FS_MAPPER_RC": "1"}, 5, True),
            ("mapper fsck", {"FAKE_E2FSCK_MAPPER_RC": "8"}, 5, True),
            ("close", {"FAKE_CLOSE_RC": "1"}, 5, True),
        ):
            with self.subTest(failure=name):
                self.log.write_text("")
                result = self.run_encrypt(**env)
                self.assertExit(result, code)
                self.assertRegex(result.stderr, r"failed \(exit \d+\); .*" + RECREATE)
                self.assertEqual(self.called("cryptsetup config"), [])
                self.assertEqual(bool(self.called("cryptsetup close")), closed)
                self.assertPrivateMapping()

    def test_a_disk_that_is_not_plain_ext4_is_left_alone_or_refused_untouched(self):
        # A LUKS disk without the label is an interrupted encryption or someone
        # else's disk: touching it could destroy what it holds.
        for dump, fstype, rc, word in (
            (DUMP_FINISHED, "", 0, ""),
            (DUMPS_NOT_OURS[0], "", 3, "LUKS"),
            (DUMPS_NOT_OURS[1], "", 3, "LUKS"),
            (None, "", 3, "blank"),
            (None, "xfs", 3, "xfs"),
        ):
            with self.subTest(dump=dump, fstype=fstype):
                self.log.write_text("")
                self.luksdump.write_text(dump or "")
                result = self.run_encrypt(
                    FAKE_ISLUKS_RC="1" if dump is None else "0",
                    FAKE_BLKID_TYPE=fstype,
                )
                self.assertExit(result, rc)
                if rc:
                    self.assertIn(word, result.stderr)
                    self.assertIn(RECREATE, result.stderr)
                else:
                    self.assertEqual((result.stdout, result.stderr), ("", ""))
                reads = ("cryptsetup isLuks", "cryptsetup luksDump", "blkid")
                writes = [c for c in self.calls() if not c.startswith(reads)]
                self.assertEqual(writes, [])

    def test_an_unreadable_number_stops_before_it_can_shrink_or_discard(self):
        # bash reads "" as 0: it would collapse the region reencrypt is limited to,
        # or discard the whole device from byte 0. Exit 1 is before the shrink, 5 after.
        for name, env, code in (
            ("filesystem block size", {"FAKE_BLOCK_SIZE": "omit"}, 1),
            ("filesystem block size", {"FAKE_BLOCK_SIZE": "0"}, 1),
            ("filesystem block size", {"FAKE_BLOCK_SIZE": "x"}, 1),
            ("filesystem minimum size", {"FAKE_FS_MIN": ""}, 1),
            ("filesystem minimum size", {"FAKE_FS_MIN": "lizard"}, 1),
            ("filesystem minimum size", {"FAKE_FS_MIN": "0"}, 1),
            ("device size", {"FAKE_DEVICE_BYTES": "omit"}, 1),
            ("device size", {"FAKE_DEVICE_BYTES": "-1"}, 1),
            ("offset_sectors", {"FAKE_STATUS_OFFSET": ""}, 5),
            ("offset_sectors", {"FAKE_STATUS_OFFSET": "  offset:  x sectors"}, 5),
            ("offset_sectors", {"FAKE_STATUS_OFFSET": "  offset:  0 sectors"}, 5),
            ("filesystem block count", {"FAKE_BLOCK_COUNT": "0"}, 5),
            ("filesystem block count", {"FAKE_BLOCK_COUNT": "-5"}, 5),
        ):
            with self.subTest(env=env):
                self.log.write_text("")
                result = self.run_encrypt(**env)
                self.assertExit(result, code)
                said = r"%s is '[^']*', not a positive integer" % name
                self.assertRegex(result.stderr, said)
                self.assertEqual(self.called("blkdiscard"), [])
                self.assertEqual(self.called("cryptsetup config"), [])
                if code == 1:
                    self.assertIn("was not shrunk or encrypted", result.stderr)
                    self.assertEqual(self.called("resize2fs " + DEVICE), [])
                    self.assertEqual(self.called("cryptsetup open"), [])
                else:
                    self.assertIn("cryptsetup close " + SCRATCH, self.calls())


class UnlockScript(ShellCase):
    """yolobox-unlock against fake systemctl, journalctl, inotifywait and
    reply-password. Their streams are FIFOs the test writes into, so the test
    decides which inotify event, or which start verdict, the helper sees next.
    """

    ASK_ID = "cryptsetup:/dev/vda2"
    ENCRYPT_ASK_ID = "yolobox:luks-encrypt"
    UNIT = "systemd-cryptsetup@root.service"
    ENCRYPT_UNIT = FACTS["luks_encrypt_unit"] + ".service"
    UNLOCKED = FACTS["unlock_unlocked_line"]

    def setUp(self):
        probe = "(( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 501 ))"
        require_tool(
            "bash",
            have=subprocess.run(["bash", "-c", probe]).returncode == 0,
            why="the helper's `wait -n -p` needs bash 5.1",
        )
        super().setUp()
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.ask_dir = self.tmp / "ask"
        self.ask_dir.mkdir()
        self.journal_tail = self.tmp / "journal-tail"
        self.journal_tail.write_text("")
        self.fifos = {}
        for name in ("inotify", "ready", "start"):
            os.mkfifo(self.tmp / (name + ".fifo"))
            # Held read-write: no open() blocks, and closing it is the fake's EOF.
            self.fifos[name] = os.open(self.tmp / (name + ".fifo"), os.O_RDWR)
            self.addCleanup(self.close_fifo, name)
        # An active or failed unit answers a start at once; any other start
        # announces itself on the ready FIFO and waits for the test's exit code.
        self.fake(
            "systemctl",
            """#!/bin/sh
for unit; do :; done
state=$(cat "$FAKE_STATE/$unit" 2>/dev/null || echo "")
case "$1" in
  is-failed) [ "$state" = failed ] ;;
  is-active)
    case "$*" in *--quiet*) ;; *) echo "${state:-inactive}" ;; esac
    [ "$state" = active ]
    ;;
  reset-failed) echo "$*" >> "$FAKE_CHANGE_LOG"; rm -f "${FAKE_STATE:?}/${unit:?}" ;;
  start)
    shift
    echo "$*" >> "$FAKE_START_LOG"
    case "$*" in *--no-block*) exit 0 ;; esac
    case "$state" in active) exit 0 ;; failed) exit 1 ;; esac
    echo "start $*" > "$FAKE_READY_FIFO"
    read -r rc < "$FAKE_START_FIFO"
    exit "$rc"
    ;;
esac
""",
        )
        # A cursor for `-n 1 --show-cursor`; every other read is logged and
        # gets the journal the test wrote.
        self.fake(
            "journalctl",
            """#!/bin/sh
case "$*" in *--show-cursor*) echo "a line"; echo "-- cursor: s=fake"; exit 0 ;; esac
echo "$*" >> "$FAKE_JOURNAL_LOG"
cat "$FAKE_JOURNAL_TAIL"
""",
        )
        self.fake(
            "inotifywait",
            """#!/bin/sh
exec 3< "$FAKE_INOTIFY_FIFO"
if [ -n "${FAKE_INOTIFY_COULDNT_WATCH:-}" ]; then
  echo "Couldn't watch $FAKE_INOTIFY_COULDNT_WATCH: No such file or directory" >&2
  exit 1
fi
echo "Setting up watches." >&2
echo "Watches established." >&2
echo inotify-ready > "$FAKE_READY_FIFO"
while IFS= read -r path <&3; do
  echo "event"
done
""",
        )
        self.fake(
            "reply-password",
            """#!/bin/sh
if [ "$2" = "${FAKE_REPLY_FAILS:-}" ]; then
  [ -z "${FAKE_REPLY_WITHDRAWS:-}" ] || rm -f "$FAKE_REPLY_WITHDRAWS"
  exit 1
fi
body=$(cat; printf x)
body=${body%x}
printf 'reply %s %s [%s]\\n' "$1" "$2" "$body" >> "$FAKE_REPLY_LOG"
""",
        )
        self.env.update(
            {
                "YOLOBOX_" + key.upper(): str(code)
                for key, code in FACTS.items()
                if key.startswith("unlock_exit_")
            },
            YOLOBOX_UNLOCK_REPLY_PASSWORD=str(self.bin_dir / "reply-password"),
            YOLOBOX_UNLOCK_LUKS_DEVICE=DEVICE,
            YOLOBOX_UNLOCK_UNLOCKED_LINE=self.UNLOCKED,
            YOLOBOX_UNLOCK_UNIT=self.UNIT,
            YOLOBOX_UNLOCK_ENCRYPT_UNIT=self.ENCRYPT_UNIT,
            YOLOBOX_ASK_DIR=str(self.ask_dir),
            FAKE_STATE=str(self.state),
            FAKE_START_LOG=str(self.tmp / "start.log"),
            FAKE_CHANGE_LOG=str(self.tmp / "change.log"),
            FAKE_INOTIFY_FIFO=str(self.tmp / "inotify.fifo"),
            FAKE_READY_FIFO=str(self.tmp / "ready.fifo"),
            FAKE_START_FIFO=str(self.tmp / "start.fifo"),
            FAKE_JOURNAL_TAIL=str(self.journal_tail),
            FAKE_JOURNAL_LOG=str(self.tmp / "journal.log"),
            FAKE_REPLY_LOG=str(self.tmp / "reply.log"),
        )
        # The root mounts unless a test says otherwise.
        self.set_unit("sysroot.mount", "active")
        self.proc = None
        self.out = b""
        self.announced = []
        self.addCleanup(self.stop)

    def close_fifo(self, name):
        fd = self.fifos.pop(name, None)
        if fd is not None:
            os.close(fd)

    def start(self, stdin=PASSPHRASE + "\n", **env):
        self.stop()
        self.proc = subprocess.Popen(
            [*BASH, str(UNLOCK)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(self.env, **env),
            # The fakes are grandchildren: one group lets a failing test kill them.
            start_new_session=True,
        )
        self.out = b""
        try:
            self.proc.stdin.write(stdin.encode())
            self.proc.stdin.close()
        except BrokenPipeError:
            # A helper that refuses to start exits before reading its stdin.
            pass
        # communicate() flushes a non-None stdin, which is closed now.
        self.proc.stdin = None

    def stop(self):
        if self.proc is not None:
            # The whole group: a fake left behind must not leak into the next test.
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()
            self.proc.stdout.close()
            self.proc.stderr.close()

    def set_unit(self, unit, state):
        (self.state / unit).write_text(state)

    def send(self, fifo, line):
        os.write(self.fifos[fifo], (line + "\n").encode())

    def wait_for_announcement(self, wanted):
        """Block until a fake announces `wanted` on the ready FIFO, then consume it."""
        while wanted not in self.announced:
            ready, _, _ = select.select([self.fifos["ready"]], [], [], 20)
            self.assertTrue(ready, "timed out waiting for " + wanted)
            data = os.read(self.fifos["ready"], 4096)
            self.announced += data.decode().splitlines()
        self.announced.remove(wanted)

    def wait_for_start(self, unit=UNIT):
        self.wait_for_announcement("start " + unit)

    def wait_until_the_watch_is_up(self):
        self.wait_for_announcement("inotify-ready")

    def answered(self, ask_id=ASK_ID):
        """Block until the helper's stdout says it answered `ask_id`."""
        wanted = b"yolobox-unlock: answered id=" + ask_id.encode()
        while wanted not in self.out.split(b"\n")[:-1]:
            ready, _, _ = select.select([self.proc.stdout], [], [], 20)
            self.assertTrue(ready, "timed out waiting for " + wanted.decode())
            chunk = os.read(self.proc.stdout.fileno(), 4096)
            self.assertTrue(chunk, "helper closed stdout before " + wanted.decode())
            self.out += chunk

    def verdict(self, rc):
        """Let the blocking start end with exit code `rc`, then finish the helper."""
        self.wait_for_start()
        self.send("start", str(rc))
        return self.finish()

    def finish(self):
        out, err = self.proc.communicate(timeout=20)
        return self.proc.returncode, (self.out + out).decode(), err.decode()

    def write_ask(self, name, socket="/run/fake/reply.sock", ask_id=ASK_ID):
        path = self.ask_dir / name
        path.write_text(
            "[Ask]\nPID=1\nSocket=%s\nId=%s\nMessage=Enter passphrase\n"
            % (socket, ask_id)
        )
        return path

    def log_lines(self, name):
        return self.lines(self.tmp / name)

    def replies(self):
        return self.log_lines("reply.log")

    def run_to_end(self, **env):
        self.start(**env)
        return self.finish()

    def assert_verdict(self, finished, name, *says):
        """The helper ended with verdict `name`, saying `says`, unlocked nothing."""
        rc, out, err = finished
        self.assertEqual(rc, exit_code(name), err)
        for said in says:
            self.assertIn(said, err)
        self.assertNotIn("unlocked", out)

    def assert_unlocked(self, finished):
        rc, out, err = finished
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[-1], self.UNLOCKED)


class TestUnlockAnswersAsks(UnlockScript):
    def test_a_missing_setting_or_passphrase_is_refused_before_anything_starts(self):
        name = "YOLOBOX_UNLOCK_UNLOCKED_LINE"
        value = self.env.pop(name)
        rc, _, err = self.run_to_end()
        self.env[name] = value
        self.assertNotEqual(rc, 0)
        self.assertIn(name, err)
        self.assertEqual(self.log_lines("start.log"), [])
        for stdin in ("", "\n"):
            with self.subTest(stdin=stdin):
                self.assert_verdict(self.run_to_end(stdin=stdin), "unexpected")
                self.assertEqual(self.replies(), [])
                self.assertEqual(self.log_lines("start.log"), [])

    def test_every_ask_present_or_posted_later_is_answered_with_exactly_the_passphrase(
        self,
    ):
        # The seed's first boot: the encrypt unit, which the open requires, asks
        # first and runs for a long time; the open asks only once it is done.
        self.write_ask("ask.e", socket="/run/fake/e.sock", ask_id=self.ENCRYPT_ASK_ID)
        self.start()
        self.answered(self.ENCRYPT_ASK_ID)
        self.wait_for_start()
        self.assertIsNone(self.proc.poll(), "gave up while the encryption ran")
        self.write_ask("ask.o", socket="/run/fake/o.sock")
        self.send("inotify", str(self.ask_dir / "ask.o"))
        self.answered()
        self.send("start", "0")
        finished = self.finish()
        self.assert_unlocked(finished)
        self.assertEqual(
            self.replies(),
            [
                "reply 1 /run/fake/%s.sock [%s]" % (name, PASSPHRASE)
                for name in ("e", "o")
            ],
        )
        self.assertEqual(self.log_lines("start.log"), [self.UNIT, "sysroot.mount"])
        self.assertNotIn(PASSPHRASE, finished[1] + finished[2])

    def test_an_ask_that_cannot_be_read_or_was_withdrawn_is_skipped_and_the_next_answered(
        self,
    ):
        # systemd removes an ask the moment it is answered or withdrawn, so a file
        # can vanish between the glob and the read, or before the reply. BSD sed
        # shrugs at an unreadable file, so its failure is scripted.
        self.fake(
            "sed",
            "#!/bin/sh\nfor last; do :; done\n"
            'if [ "$last" = "$FAKE_UNREADABLE" ]; then\n'
            '  echo "sed: couldn\'t read $last" >&2\n'
            "  exit 4\n"
            "fi\n"
            'exec "$REAL_SED" "$@"\n',
        )
        self.write_ask("ask.a")
        withdrawn = self.write_ask("ask.b", "/run/fake/gone.sock", "other:id")
        self.write_ask("ask.c", socket="/run/fake/c.sock")
        self.start(
            FAKE_UNREADABLE=str(self.ask_dir / "ask.a"),
            REAL_SED=shutil.which("sed"),
            FAKE_REPLY_FAILS="/run/fake/gone.sock",
            FAKE_REPLY_WITHDRAWS=str(withdrawn),
        )
        self.answered()
        self.assertEqual(self.replies(), ["reply 1 /run/fake/c.sock [%s]" % PASSPHRASE])
        rc, out, err = self.verdict(0)
        self.assertEqual(rc, 0, err)
        self.assertIn("could not be read, skipped", err)
        self.assertIn("other:id was withdrawn before the reply, skipped", err)

    def test_a_reply_that_fails_is_unexpected_and_mounts_nothing(self):
        self.write_ask("ask.a")
        finished = self.run_to_end(FAKE_REPLY_FAILS="/run/fake/reply.sock")
        self.assert_verdict(finished, "unexpected", "reply to %s failed" % self.ASK_ID)
        self.assertNotIn("sysroot.mount", self.log_lines("start.log"))

    def test_an_answered_ask_posted_again_is_the_wrong_key_naming_the_passphrase(self):
        self.write_ask("ask.a")
        self.start()
        self.answered()
        self.wait_for_start()
        self.write_ask("ask.again")
        self.send("inotify", str(self.ask_dir / "ask.again"))
        self.assert_verdict(
            self.finish(), "wrong_key", "asked again after it was answered"
        )
        self.assertEqual(len(self.replies()), 1)


class TestUnlockOutcomes(UnlockScript):
    def test_an_already_open_disk_is_unlocked_without_an_answer(self):
        self.set_unit(self.UNIT, "active")
        self.assert_unlocked(self.run_to_end())
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.log_lines("start.log"), ["sysroot.mount"])

    def test_a_wrong_key_on_an_earlier_attempt_is_reset_and_asked_again(self):
        self.set_unit(self.UNIT, "failed")
        self.start()
        self.wait_until_the_watch_is_up()
        self.wait_for_start()
        self.assertEqual(
            (self.log_lines("change.log"), self.log_lines("start.log")),
            (["reset-failed " + self.UNIT], [self.UNIT]),
        )
        self.write_ask("ask.new")
        self.send("inotify", str(self.ask_dir / "ask.new"))
        self.answered()
        self.send("start", "0")
        self.assert_unlocked(self.finish())

    def test_a_start_that_fails_is_judged_by_what_systemd_says(self):
        # Only systemd-cryptsetup's own words blame the key. With nothing asked,
        # the helper judges at once and does not wait for an ask.
        incorrect = "Failed to activate with passphrase. (Passphrase incorrect?)"
        timed_out = "Timed out waiting for device /dev/vda2."
        too_full = "yolobox: /dev/vda2 is too full"
        for ask_id, journal, name, says in (
            (self.ASK_ID, incorrect, "wrong_key", "does not open /dev/fake"),
            (self.ASK_ID, timed_out, "unexpected", timed_out),
            (None, "", "unexpected", "unlock failed (exit 1)"),
            (
                self.ENCRYPT_ASK_ID,
                too_full,
                "encrypt_failed",
                "the in-place encryption of /dev/fake failed",
            ),
        ):
            with self.subTest(journal=journal):
                shutil.rmtree(self.ask_dir)
                if ask_id:
                    self.ask_dir.mkdir()
                    self.write_ask("ask.a", ask_id=ask_id)
                self.journal_tail.write_text(journal + "\n")
                (self.tmp / "journal.log").write_text("")
                self.start()
                if ask_id:
                    self.answered(ask_id)
                self.wait_for_start()
                self.assertTrue(self.ask_dir.is_dir())
                if name == "encrypt_failed":
                    self.set_unit(self.ENCRYPT_UNIT, "failed")
                self.send("start", "1")
                finished = self.finish()
                self.assert_verdict(finished, name, says)
                if name != "wrong_key":
                    # The journal is passed on, and the key is not blamed.
                    self.assertIn(journal, finished[2])
                    self.assertNotIn("does not open", finished[2])
                if name != "encrypt_failed":
                    # An earlier attempt's lines are not this one's verdict.
                    self.assertIn(
                        "--after-cursor=s=fake", (self.tmp / "journal.log").read_text()
                    )

    def test_an_encryption_that_already_failed_is_never_run_again(self):
        self.set_unit(self.ENCRYPT_UNIT, "failed")
        self.set_unit(self.UNIT, "failed")
        self.write_ask("ask.a")
        self.journal_tail.write_text("yolobox-luks-encrypt: failed (exit 3)\n")
        self.assert_verdict(
            self.run_to_end(),
            "encrypt_failed",
            "yolobox-luks-encrypt: failed (exit 3)",
        )
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.log_lines("change.log"), [])
        self.assertEqual(self.log_lines("start.log"), [])

    def test_a_watch_or_a_journal_it_cannot_use_is_unexpected(self):
        finished = self.run_to_end(FAKE_INOTIFY_COULDNT_WATCH="/run/fake/ask")
        self.assert_verdict(finished, "unexpected", "Couldn't watch /run/fake/ask")
        # Without the cursor the open's own journal lines cannot be told apart.
        self.fake(
            "journalctl", '#!/bin/sh\ncase "$*" in *--show-cursor*) exit 0 ;; esac\n'
        )
        (self.tmp / "start.log").write_text("")
        self.assert_verdict(
            self.run_to_end(), "unexpected", "the journal named no cursor"
        )
        self.assertEqual(self.log_lines("start.log"), [])

    def test_the_watch_ending_with_nothing_answered_ends_the_start_too(self):
        self.start()
        self.wait_until_the_watch_is_up()
        self.wait_for_start()
        self.close_fifo("inotify")
        # finish() returning proves the blocking start died with the helper: it
        # holds the helper's stdout and stderr, as it would the ssh session.
        self.assert_verdict(self.finish(), "unexpected", "watch ended")

    def test_a_root_mount_that_fails_or_succeeds_only_on_retry_is_a_mount_failure(
        self,
    ):
        self.set_unit(self.UNIT, "active")
        journal = "mount: /sysroot: Can't open blockdev"
        self.journal_tail.write_text(journal + "\n")
        for root, emergency, says in (
            ("failed", "inactive", "/dev/fake opened but sysroot.mount failed"),
            ("active", "active", "emergency mode"),
        ):
            with self.subTest(root=root):
                self.set_unit("sysroot.mount", root)
                self.set_unit("emergency.target", emergency)
                self.assert_verdict(self.run_to_end(), "unexpected", says, journal)
        # A command the script has no verdict for is named.
        self.fake("journalctl", "#!/bin/sh\nexit 9\n")
        self.assert_verdict(
            self.run_to_end(),
            "unexpected",
            "unexpected failure (exit 9) at line",
            ": journalctl -u",
        )


class InitrdKeysScript(ShellCase):
    def setUp(self):
        super().setUp()
        # The mountpoint is the last argument; the "ISO" is one user-data file.
        # Like libmount, the fake creates its run directory under the umask.
        self.fake(
            "mount",
            '#!/bin/sh\nmkdir -p "$FAKE_RUN_MOUNT"\n'
            'for last; do :; done\ncp "$FAKE_USER_DATA" "$last/user-data"\n',
        )
        self.fake("umount", '#!/bin/sh\nrm -f "$1/user-data"\n')
        self.user_data = self.tmp / "user-data"
        self.out = self.tmp / "keys"
        self.run_mount = self.tmp / "run-mount"
        self.env.update(
            FAKE_RUN_MOUNT=str(self.run_mount), FAKE_USER_DATA=str(self.user_data)
        )

    def run_keys(self):
        # The initrd's own umask: what mount must see.
        return self.run_bash(KEYS, str(self.out), preexec_fn=lambda: os.umask(0o022))

    @needs_tool("gawk", why="lima's key program needs gawk")
    def test_the_keys_are_written_unquoted_0600_and_the_run_directory_stays_readable(
        self,
    ):
        # /run/mount outlives switch-root; 0700 denies user managers their watch.
        self.user_data.write_text(
            "#cloud-config\nusers:\n  - name: user\n    ssh-authorized-keys:\n"
            '      - "ssh-ed25519 AAAA1 lima"\n'
            '      - "ssh-ed25519 AAAA2 other"\n'
            "    shell: /bin/bash\n"
        )
        result = self.run_keys()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.out.read_text(), "ssh-ed25519 AAAA1 lima\nssh-ed25519 AAAA2 other\n"
        )
        self.assertEqual(oct(self.out.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(self.run_mount.stat().st_mode & 0o777), "0o755")

    @needs_tool("gawk", why="lima's key program needs gawk")
    def test_user_data_without_a_key_fails_instead_of_authorizing_nobody(self):
        self.user_data.write_text("#cloud-config\nusers:\n  - name: user\n")
        result = self.run_keys()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("no ssh-authorized-keys", result.stderr)


if __name__ == "__main__":
    unittest.main()
