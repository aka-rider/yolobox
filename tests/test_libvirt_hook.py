"""linux/yolobox-libvirt-hook.sh, run as libvirt runs it: the domain XML on stdin,
and a fake setfacl (records its argv) and stat first on PATH.
"""

import unittest

from shell_harness import FACTS, REPO, ShellCase

HOOK = REPO / "linux" / "yolobox-libvirt-hook.sh"
TEMPLATE = REPO / "libvirt" / "domain.xml"
FAKE_SETFACL = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_SETFACL_CALLS"
exit "$FAKE_SETFACL_RC"
"""
FAKE_STAT = '#!/bin/sh\necho "$FAKE_DIR_OWNER"\n'
FOREIGN_XML = "<domain type='kvm'><name>other</name><devices/></domain>"


class TestPasstAclHook(ShellCase):
    def setUp(self):
        super().setUp()
        self.fake("setfacl", FAKE_SETFACL)
        self.fake("stat", FAKE_STAT)
        self.passt_dir = self.tmp / "passt"
        self.passt_dir.mkdir()
        self.calls = self.tmp / "calls"
        self.calls.touch()
        # libvirt passes no PATH: the hook sets its own, with this seam.
        self.env.update(
            YOLOBOX_HOOK_PATH=self.env["PATH"], FAKE_SETFACL_CALLS=str(self.calls)
        )
        self.yolobox_xml = TEMPLATE.read_text().replace("$name", "box")

    def hook(self, operation, sub, xml, passt=None, rc="0", owner="qemu"):
        env = dict(FAKE_SETFACL_RC=rc, FAKE_DIR_OWNER=owner)
        env["YOLOBOX_HOOK_PASST_DIR"] = str(passt or self.passt_dir)
        return self.run_bash(
            HOOK, "yolobox-box", operation, sub, "-", input=xml, env=env
        )

    def setfacl_calls(self):
        return self.calls.read_text().splitlines()

    def test_passt_dir_gets_the_acl_only_when_the_hook_must_fix_it(self):
        for operation, sub, xml, passt, granted in (
            ("prepare", "begin", self.yolobox_xml, self.passt_dir, True),
            ("prepare", "begin", FOREIGN_XML, self.passt_dir, False),
            ("prepare", "begin", self.yolobox_xml, self.tmp / "absent", False),
            ("started", "begin", FOREIGN_XML, self.passt_dir, True),
            ("release", "end", FOREIGN_XML, self.passt_dir, True),
            ("prepare", "end", self.yolobox_xml, self.passt_dir, False),
            ("lizard", "", self.yolobox_xml, self.passt_dir, False),
        ):
            with self.subTest(operation=operation, sub=sub, passt=passt.name):
                self.calls.write_text("")
                result = self.hook(operation, sub, xml, passt=passt)
                self.assertEqual((result.returncode, result.stdout), (0, ""))
                if not granted:
                    self.assertEqual(self.setfacl_calls(), [])
                    continue
                # -P: the ACL goes on the directory itself, never through a symlink.
                (call,) = self.setfacl_calls()
                self.assertIn("-P", call.split())
                self.assertIn("u:%s:rwx" % FACTS["vm_user"], call)
                self.assertTrue(call.endswith(str(passt)))

    def test_a_path_that_is_not_qemus_directory_is_never_relabelled(self):
        # A symlink here would make setfacl grant rwx on its target, e.g. /etc.
        link = self.tmp / "link"
        link.symlink_to(self.tmp)
        regular = self.tmp / "regular"
        regular.write_text("")
        alices = self.tmp / "alices"
        alices.mkdir()
        for path, owner in ((link, "qemu"), (regular, "qemu"), (alices, "alice")):
            for operation, sub, xml, code in (
                ("prepare", "begin", self.yolobox_xml, 1),
                ("started", "begin", FOREIGN_XML, 0),
            ):
                with self.subTest(path=path.name, operation=operation):
                    result = self.hook(operation, sub, xml, passt=path, owner=owner)
                    self.assertEqual((result.returncode, result.stdout), (code, ""))
                    self.assertIn(str(path), result.stderr)
                    self.assertEqual(self.setfacl_calls(), [])

    def test_a_failed_setfacl_stops_a_yolobox_start_and_is_only_logged_otherwise(self):
        # A hook left behind with yolobox-vm deleted must not stop every VM.
        for operation, sub, xml, code in (
            ("prepare", "begin", self.yolobox_xml, 1),
            ("started", "begin", FOREIGN_XML, 0),
            ("release", "end", FOREIGN_XML, 0),
        ):
            with self.subTest(operation=operation, sub=sub):
                result = self.hook(operation, sub, xml, rc="1")
                self.assertEqual((result.returncode, result.stdout), (code, ""))
                self.assertIn(str(self.passt_dir), result.stderr)


if __name__ == "__main__":
    unittest.main()
