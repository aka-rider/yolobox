"""nix/display/yolobox-xvfb.sh under bash, with a fake Xvfb that writes its
display number to -displayfd once ready, then waits on a fifo that a fake
systemd-notify releases. The test reads the order of events, not a delay.
"""

import os
import unittest

from shell_harness import REPO, ShellCase

SCRIPT = REPO / "nix" / "display" / "yolobox-xvfb.sh"
FAKE_XVFB = (
    '#!/bin/sh\necho "$*" > "$FAKE_XVFB_ARGS"\n'
    "fd=$(echo \"$*\" | sed 's/.*-displayfd \\([0-9]*\\).*/\\1/')\n"
    'echo "$FAKE_XVFB_NUMBER" >&"$fd"\nread -r _ < "$FAKE_XVFB_RELEASE"\n'
)
FAKE_NOTIFY = (
    '#!/bin/sh\necho "$*" >> "$FAKE_NOTIFY_LOG"\necho released > "$FAKE_XVFB_RELEASE"\n'
)


class TestXvfbAnnouncesReadiness(ShellCase):
    def setUp(self):
        super().setUp()
        self.release = self.tmp / "release"
        os.mkfifo(self.release)
        self.notify_log = self.tmp / "notify.log"
        self.args_log = self.tmp / "args"
        self.fake("Xvfb", FAKE_XVFB)
        self.fake("systemd-notify", FAKE_NOTIFY)
        self.env.update(
            YOLOBOX_XVFB_DISPLAY=":0",
            YOLOBOX_XVFB_XKBDIR="/xkb",
            FAKE_XVFB_RELEASE=str(self.release),
            FAKE_NOTIFY_LOG=str(self.notify_log),
            FAKE_XVFB_ARGS=str(self.args_log),
        )

    def run_xvfb(self, number):
        return self.run_bash(SCRIPT, env={"FAKE_XVFB_NUMBER": number})

    def test_systemd_is_told_ready_on_the_expected_display_only(self):
        result = self.run_xvfb("0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.notify_log.read_text().split(), ["--ready"])
        self.assertIn("-nolisten tcp", self.args_log.read_text())

    def test_a_display_other_than_the_expected_one_is_refused_and_never_ready(self):
        for number in ("1", "", "lizard"):
            with self.subTest(number=number):
                result = self.run_xvfb(number)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not :0", result.stderr)
                self.assertFalse(self.notify_log.exists())

    def test_a_setting_that_is_unset_or_empty_is_refused_by_name(self):
        for name in ("YOLOBOX_XVFB_DISPLAY", "YOLOBOX_XVFB_XKBDIR"):
            for value in (None, ""):
                with self.subTest(name=name, value=value):
                    saved = self.env.pop(name)
                    if value is not None:
                        self.env[name] = value
                    result = self.run_xvfb("0")
                    self.env[name] = saved
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stderr)


if __name__ == "__main__":
    unittest.main()
