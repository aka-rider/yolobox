"""yo cp: what lands on each side of a copy, what is refused, and what reaches the
terminal. Each test enters yo through World.run on a box that is up. The guest side
is its home directory; a hostile download is a tar stream the test builds with
tarfile and hands to the guest, which only delivers it.
"""

import io
import os
import shutil
import stat
import tarfile
import tempfile
import unittest

# Every test module loads the home guard in shell_harness.
import shell_harness  # noqa: F401
from test_contract_ssh import read_text, up_box, write_file
from world import World

CONTROL_NAMES = [".git", ".Hg", ".SVN", ".jj", ".husky", ".envrc", ".vscode", ".IDEA"]


def tree(root):
    """Every file under root, and every empty dir with a trailing slash, sorted."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        if not dirnames and not filenames and rel != ".":
            found.append(rel + "/")
        found.extend(os.path.normpath(os.path.join(rel, name)) for name in filenames)
    return sorted(found)


def contents(root):
    """{path: text} of every file under root."""
    return {
        path: read_text(os.path.join(root, path))
        for path in tree(root)
        if not path.endswith("/")
    }


def member(name, data=b"", mode=0o644, uname="", **fields):
    """A regular file for a hostile stream (or, with fields, another kind of member)."""
    info = tarfile.TarInfo(name)
    info.mode, info.uname, info.size = mode, uname, len(data)
    for key, value in fields.items():
        setattr(info, key, value)
    return info, data


def link(name, target, kind=tarfile.SYMTYPE):
    return member(name, type=kind, linkname=target)


def build(members, form=tarfile.GNU_FORMAT):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=form) as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data) if data else None)
    return buffer.getvalue()


class CpCase(unittest.TestCase):
    """A box that is up, a host home with a cwd in it, and an empty guest home."""

    def setUp(self):
        self.world = World("darwin").__enter__()
        self.addCleanup(self.world.__exit__, None, None, None)
        self.addCleanup(os.chdir, os.getcwd())
        up_box(self.world)
        self.home = os.path.realpath(self.world.home)
        self.guest = self.world.state["guest_home"]
        os.chdir(self.home)

    def path(self, *parts):
        return os.path.join(self.home, *parts)

    def host(self, rel, text=""):
        return write_file(self.path(rel), text)

    def guest_put(self, rel, text=""):
        write_file(os.path.join(self.guest, rel), text)

    def guest_project(self):
        self.guest_put("proj/a.txt", "A")
        self.guest_put("proj/sub/b.bin", "B")

    def cp(self, *operands, cwd=None):
        os.chdir(cwd or self.home)
        return self.world.run("cp", *operands)

    def outside_dir(self):
        """A directory outside $HOME, spelled as the real path."""
        path = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def ok(self, result):
        self.assertEqual(result.code, 0, result)
        return result

    def assert_nothing_landed(self, before, result, fact=""):
        self.assertNotEqual(result.code, 0, result)
        self.assertEqual(sorted(set(os.listdir(self.home)) - set(before)), [], result)
        self.assertIn(fact, result.err, result)


class Upload(CpCase):
    def test_sources_land_under_the_guest_path_given(self):
        self.host("src/a.txt", "A")
        self.host("src/tree/sub/b.bin", "B")
        self.host("src/-rf", "R")
        self.host("src/--help", "H")
        outside = os.path.join(self.outside_dir(), "o.txt")
        write_file(outside, "O")
        for label, sources, target, landed in (
            ("renamed", ["a.txt"], ":~/r1.txt", {"r1.txt": "A"}),
            ("into a directory", ["a.txt"], ":~/r2/", {"r2/a.txt": "A"}),
            (
                "several and a tree",
                ["a.txt", "tree"],
                ":~/r3/",
                {"r3/a.txt": "A", "r3/tree/sub/b.bin": "B"},
            ),
            ("a tree renamed", ["tree"], ":~/r4", {"r4/sub/b.bin": "B"}),
            (
                "option-like names",
                ["./-rf", "./--help"],
                ":~/r5/",
                {"r5/-rf": "R", "r5/--help": "H"},
            ),
            ("guest tmp", ["a.txt"], ":/tmp/r6", {"tmp/r6": "A"}),
            ("from outside home", [outside], ":~/r7", {"r7": "O"}),
            ("the mirrored cwd", ["a.txt"], ":", {"src/a.txt": "A"}),
        ):
            with self.subTest(label):
                before = contents(self.guest)
                self.ok(self.cp(*sources, target, cwd=self.path("src")))
                self.assertEqual(contents(self.guest), {**before, **landed})

    def test_a_symlink_in_or_on_the_way_to_a_source_refuses_the_copy(self):
        self.host("src/a.txt", "A")
        self.host("src/tree/b.bin", "B")
        # A name that forges a line of yo's output must come out as data.
        os.symlink("../a.txt", self.path("src/tree/x\nyo: FAIL: forged"))
        os.symlink("a.txt", self.path("src/top"))
        os.symlink(self.path("src"), self.path("alias"))
        for source in ("src/tree", "src/top", "alias/a.txt"):
            with self.subTest(source):
                result = self.cp(source, ":~/x/")
                self.assertNotEqual(result.code, 0, result)
                lines = result.err.splitlines()
                forged = [line for line in lines if line.startswith("yo: FAIL")]
                self.assertEqual(forged, [])
        self.assertEqual(tree(self.guest), [])

    def test_an_operand_yo_cannot_send_is_refused_and_nothing_is_sent(self):
        self.host("src/a.txt", "A")
        self.host("src/b.txt", "B")
        os.makedirs(self.path("dest"))
        outside = self.outside_dir()
        a = "src/a.txt"
        before = sorted(os.listdir(self.home))
        mark = len(self.world.argv_log())
        for operands, fact in (
            ([a, ":~/a\nb"], "a newline or NUL byte"),
            ([a, ":~/a\x00b"], "a newline or NUL byte"),
            ([":~/a"], "needs at least one source and a"),
            ([a], "needs at least one source and a"),
            ([a, "src/b.txt"], 'use plain "cp"'),
            ([a, ":b.txt", ":dest"], "split between"),
            ([":a", ":b"], 'use "yo enter"'),
            ([a, ":/etc/yo-test"], "outside the guest"),
            ([a, ":/tmpx/y"], "outside the guest"),
            ([a, ":/tmp/../etc"], "outside the guest"),
            ([a, ":../../../tmp"], "leave the guest"),
            ([a, ":../../x"], "leave the guest"),
            (["", ":~/x"], "empty operand"),
            ([":~/src/x", ":~/src/X", "dest"], "one name"),
            (["nope", ":~/x"], self.path("nope")),
        ):
            with self.subTest(operands=operands):
                result = self.cp(*operands)
                self.assertEqual(result.code, 1, result)
                self.assertIn(fact, result.err, result)
        no_mirror = self.cp(self.path(a), ":x/y", cwd=outside)
        self.assertIn('spell it as ":~/', no_mirror.err, no_mirror)
        self.assertEqual(sorted(os.listdir(self.home)), before)
        self.assertEqual(tree(self.guest), [])
        self.assertNotIn("'scp'", self.world.argv_log()[mark:])


class Download(CpCase):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.guest, "proj"))

    def test_sources_land_merged_into_what_is_there(self):
        self.guest_project()
        os.mkdir(os.path.join(self.guest, "proj", "empty"))
        project = {"a.txt": "A", "sub/b.bin": "B"}
        self.host("into/keep.txt", "K")
        self.ok(self.cp(":~/proj/a.txt", ":~/proj/sub", "into"))
        self.assertEqual(contents(self.path("into")), {**project, "keep.txt": "K"})
        self.ok(self.cp(":~/proj", "newname"))
        self.assertEqual(contents(self.path("newname")), project)
        self.host("merge/proj/keep.txt", "K")
        self.host("merge/proj/a.txt", "OLD")
        self.ok(self.cp(":~/proj", "merge"))
        self.assertEqual(
            contents(self.path("merge/proj")), {**project, "keep.txt": "K"}
        )
        self.ok(self.cp(":~/proj/empty", "out"))
        self.assertEqual(os.listdir(self.path("out")), [])

    def test_a_directory_with_a_long_path_lands(self):
        deep = os.path.join("proj", "d" * 120, "e" * 120)
        self.guest_put(os.path.join(deep, "f"), "F")
        self.ok(self.cp(":~/proj", "long"))
        self.assertEqual(tree(self.path("long")), [os.path.join(deep, "f")[5:]])

    def test_a_symlink_at_or_inside_the_destination_is_never_written_through(self):
        self.guest_project()
        self.guest_put("proj/b", "B")
        outside = self.outside_dir()
        kept = os.path.join(outside, "kept")
        write_file(kept, "KEEP")
        for label, link_at, target, operands in (
            ("the file", "d1/a.txt", kept, [":~/proj/a.txt", "d1"]),
            ("the directory", "d2", outside, [":~/proj", "d2"]),
            ("inside it", "d3/proj", outside, [":~/proj", "d3"]),
            ("one entry", "d4/proj/b", "/etc/hosts", [":~/proj", "d4"]),
        ):
            with self.subTest(label):
                os.makedirs(os.path.dirname(self.path(link_at)), exist_ok=True)
                os.symlink(target, self.path(link_at))
                result = self.cp(*operands)
                self.assertEqual(contents(outside), {"kept": "KEEP"}, result)
        # A refused entry lands none of the download.
        self.assertNotEqual(result.code, 0, result)
        self.assertIn("refusing to copy over symlink", result.err)
        self.assertFalse(os.path.lexists(self.path("d4/proj/a.txt")))
        # An absolute destination may pass through a symlinked directory.
        self.ok(self.cp(":~/proj", self.path("d2", "dst")))
        self.assertIn("dst/a.txt", tree(outside))

    def test_a_guest_file_never_replaces_a_directory_on_the_mac(self):
        self.guest_put("x", "data")
        self.host("dest/x/keep", "K")
        result = self.cp(":~/x", "dest/")
        self.assertNotEqual(result.code, 0, result)
        self.assertIn("cannot copy over", result.err)
        self.assertEqual(contents(self.path("dest/x")), {"keep": "K"})

    def test_a_wrong_destination_is_refused_before_the_box_is_asked(self):
        self.guest_project()
        self.host("afile", "keep")
        mark = len(self.world.argv_log())
        for operands, fact in (
            (
                [":~/proj/a.txt", ":~/proj/sub", "nowhere"],
                '"%s" is not an existing directory' % self.path("nowhere"),
            ),
            ([":~/proj", "newdir/"], '"%s/" is not a directory' % self.path("newdir")),
            (
                [":~/proj/a.txt", "afile/"],
                '"%s/" is not a directory' % self.path("afile"),
            ),
            (
                [":~/proj/a.txt", "no/such/parent"],
                "cannot stage a copy in %s" % self.path("no/such"),
            ),
        ):
            with self.subTest(operands=operands):
                result = self.cp(*operands)
                self.assertEqual(result.code, 1, result)
                self.assertIn(fact, result.err, result)
        self.assertEqual(read_text(self.path("afile")), "keep")
        self.assertFalse(os.path.exists(self.path("newdir")))
        self.assertFalse(os.path.exists(self.path("nowhere")))
        sent = self.world.argv_log()[mark:]
        self.assertNotIn("find /home", sent)
        self.assertNotIn("tar --anchored", sent)

    def test_control_paths_and_build_output_are_skipped_and_the_macs_own_untouched(
        self,
    ):
        for name in CONTROL_NAMES:
            self.guest_put(os.path.join("proj", name, "x"))
        for path in (
            "a.txt",
            "sub/.git/config",
            "node_modules/x.js",
            ".venv/v",
            "Cargo.toml",
            "target/t.o",
            "other/target/k",
            "web/package.json",
            "web/.next/n",
            "api/.next/n",
        ):
            self.guest_put("proj/" + path, "guest")
        mine = {"node_modules/keep": "mine", ".git/config": "mine"}
        for path, text in mine.items():
            self.host("dest/proj/" + path, text)
        result = self.ok(self.cp(":~/proj", "dest"))
        landed = [
            "a.txt",
            "Cargo.toml",
            "other/target/k",
            "web/package.json",
            "api/.next/n",
        ]
        self.assertEqual(
            contents(self.path("dest/proj")),
            {**mine, **dict.fromkeys(landed, "guest")},
        )
        for name in CONTROL_NAMES + ["node_modules"]:
            self.assertIn(name, result.out + result.err)

    def test_a_control_path_by_any_spelling_or_named_itself_is_skipped(self):
        self.guest_put("proj/.git/config", "evil")
        os.makedirs(self.path("dest"))
        named = self.cp(":~/proj/.git", "dest")
        self.assertIn('skipped ".git"', named.err)
        self.assertEqual(os.listdir(self.path("dest")), [])
        self.world.guest_stream(
            build(
                [
                    member("proj/ok", b"ok"),
                    member("proj/.vſcode/settings.json", b"{}"),
                    member("proj/.git", b"gitdir: ../x"),
                ]
            )
        )
        result = self.ok(self.cp(":~/proj", "spelled"))
        self.assertEqual(tree(self.path("spelled")), ["ok"])
        self.assertIn('skipped "proj/.vſcode"', result.err)
        self.assertIn('skipped "proj/.git"', result.err)

    def test_a_hostile_member_refuses_the_whole_download(self):
        self.guest_project()
        victim = self.host("victim", "precious")
        deep = "/".join(["proj"] + ["d"] * 199 + ["f"])
        refusing = "refusing the download"
        for label, odd, fact in (
            ("symlink", link("proj/l", "/etc/passwd"), refusing),
            ("hard link", link("proj/h", "proj/a.txt", tarfile.LNKTYPE), refusing),
            ("to a mac file", link("proj/h", victim, tarfile.LNKTYPE), refusing),
            ("climbing", link("proj/h", "../../victim", tarfile.LNKTYPE), refusing),
            ("fifo", member("proj/f", type=tarfile.FIFOTYPE), refusing),
            ("device", member("proj/c", type=tarfile.CHRTYPE), refusing),
            ("dotdot", member("proj/../escape.txt", b"E"), ""),
            ("absolute", member("/tmp/yo-escape.txt", b"E"), ""),
            ("absolute in source", member("/proj/yo-escape.txt", b"E"), ""),
            ("twice", member("proj/a.txt", b"two"), "arrives twice"),
            ("outside", member("other/x", b"X"), "is not below a source you named"),
            ("too deep", member(deep, b"X"), "is nested too deep"),
        ):
            with self.subTest(label):
                before = os.listdir(self.home)
                self.world.guest_stream(build([member("proj/a.txt", b"A"), odd]))
                result = self.cp(":~/proj", "dst")
                self.assert_nothing_landed(before, result, fact)
                self.assertEqual(os.stat(victim).st_nlink, 1)

    def test_a_damaged_broken_or_cut_stream_lands_nothing_and_leaves_no_staging(self):
        self.guest_project()
        two = build([member("proj/a.txt", b"A"), member("proj/b.txt", b"B")])
        one = build([member("proj/a.txt", b"A")])[:1024]
        long_name = member("n", b"proj/a" + b"\0" * (2 << 20), type=b"L")
        before = os.listdir(self.home)
        for label, data in {
            "cut inside a header": two[:1124],
            "garbage after the first member": one + b"garbage" * 80,
            "empty": b"",
            "data after the end": two + b"\0" * (2 << 20),
            "sparse": build([member("proj/s", type=tarfile.GNUTYPE_SPARSE)]),
            "pax": build(
                [member("proj/p", pax_headers={"comment": "x"})], tarfile.PAX_FORMAT
            ),
            "endless long names": build([member("proj/n", type=b"L")])[:512] * 2000,
            "a name of 2 MiB": build([long_name, member("proj/a.txt", b"A")]),
        }.items():
            with self.subTest(label):
                self.world.guest_stream(data)
                result = self.cp(":~/proj", "dst")
                self.assert_nothing_landed(before, result, "cannot unpack the download")
        for code, err, out, fact in (
            (2, "tar: write error\n", b"", ""),
            (2, "tar: write error\n", one, "tar exited 2"),
            (255, "connection lost\n", two[:700], "exited 255"),
            (1, "", b"", "with no output"),
        ):
            with self.subTest(code=code, fact=fact):
                self.world.fail("ssh", "-cf", code, err, out=out)
                result = self.cp(":~/proj", "dst")
                self.assert_nothing_landed(before, result, fact)
                self.assertIn(err, result.err)
        missing = self.cp(":~/nope", "dst")
        self.assert_nothing_landed(before, missing, "No such file or directory")
        self.world.interrupt("ssh", "-cf")
        self.assert_nothing_landed(before, self.cp(":~/proj", "dst"))

    def test_the_hosts_own_tar_is_never_run_on_the_stream(self):
        self.guest_project()
        tar = os.path.join(self.world.bin, "tar")
        os.remove(tar)
        write_file(tar, "#!/bin/sh\nprintf 'lizard'\n")
        os.chmod(tar, 0o755)
        self.ok(self.cp(":~/proj", "dest"))
        self.assertEqual(read_text(self.path("dest/a.txt")), "A")

    def test_names_differing_only_in_case_land_both_or_are_refused(self):
        self.host("Probe")
        folds = os.path.exists(self.path("probe"))
        before = os.listdir(self.home)
        self.world.guest_stream(
            build([member("proj/A.txt", b"one"), member("proj/a.txt", b"two")])
        )
        result = self.cp(":~/proj", "dst")
        if folds:
            self.assert_nothing_landed(before, result, "arrives twice")
        else:
            self.ok(result)
            self.assertEqual(
                contents(self.path("dst")), {"A.txt": "one", "a.txt": "two"}
            )

    def test_setuid_bits_do_not_survive(self):
        run = member("proj/run", b"#!/bin/sh\n", mode=0o6755, uname="root")
        self.world.guest_stream(build([run]))
        self.ok(self.cp(":~/proj", "dst"))
        landed = os.stat(self.path("dst", "run"))
        self.assertEqual(landed.st_mode & (stat.S_ISUID | stat.S_ISGID), 0)
        self.assertEqual(landed.st_uid, os.getuid())

    def test_names_empty_and_large_files_survive_a_round_trip(self):
        self.host("src/names/café.txt", "c")
        self.host("src/names/日本語/ファイル.txt", "j")
        self.host("src/names/zero.bin")
        self.host("src/names/big.bin", "0123456789abcdef" * 300000)
        self.ok(self.cp("src/names", ":~/"))
        self.ok(self.cp(":~/names", "back"))
        self.assertEqual(contents(self.path("back")), contents(self.path("src/names")))

    def test_hostile_names_cannot_forge_output_or_reach_the_terminal_raw(self):
        before = os.listdir(self.home)
        hostile = "proj/evil\nyo: FAIL: forged\x1b[2J\x07"
        self.world.guest_stream(build([link(hostile, "/etc/passwd")]))
        result = self.cp(":~/proj", "dst")
        self.assert_nothing_landed(before, result)
        said = result.out + result.err
        forged = [x for x in said.splitlines() if x.startswith("yo: FAIL")]
        self.assertEqual(forged, [])
        self.assertNotIn("\x1b", said)
        self.assertNotIn("\x07", said)
        surrogate = self.cp(":~/a\udcffb", "dest")
        self.assertEqual(surrogate.code, 1, surrogate)
        surrogate.err.encode("utf-8")
        self.assertNotIn("\udcff", surrogate.err)


if __name__ == "__main__":
    unittest.main()
