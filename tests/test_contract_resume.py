"""The resume loops: a command cut off after any of its steps, then run again, must end
where one clean run did. One class per command and host.

A clean run's steps are the calls that changed the box. Each step is cut once. Its
answer is lost (the session drops after yo has done the step), or yo is interrupted
by a real SIGINT as the step's call returns, and must stop with 130 rather than
swallow it. The two cuts alternate by step, so a loop costs one cut per step. The
next run from the cut box must end where the clean run did.
"""

import unittest

import shell_harness  # noqa: F401 loads the home guard before any test runs
from test_contract_lifecycle import (
    facts_of,
    stopped_box,
    stopped_encrypted_box,
    what_happened,
)
from world import World

INTERRUPTED = 130
CUTS = ("answer lost", "interrupted")


def assert_resumes_after_each_step(testcase, platform, setup, argv):
    with World(platform) as world:
        setup(world)
        world.checkpoint()
        first = world.run(*argv)
        testcase.assertEqual(first.code, 0, what_happened(world, first))
        steps = world.steps()
        testcase.assertTrue(steps, "the clean run changed nothing")
        final = facts_of(world.state)
        for index, step in enumerate(steps):
            tool, match = step[0], " ".join(step[1:])
            cut = CUTS[index % len(CUTS)]
            with testcase.subTest(step=" ".join(step), cut=cut):
                world.restore()
                if cut == "answer lost":
                    world.drop_answer(tool, match)
                else:
                    world.interrupt(tool, match)
                cut_run = world.run(*argv)
                if cut == "interrupted":
                    testcase.assertEqual(
                        cut_run.code, INTERRUPTED, what_happened(world, cut_run)
                    )
                again = world.run(*argv)
                testcase.assertEqual(again.code, 0, what_happened(world, again))
                testcase.assertEqual(facts_of(world.state), final)


def unencrypted_box(world):
    stopped_box(world, encrypted=False)


def seed_box(world):
    world.box(exists=True)


COMMANDS = (
    ("Up", unencrypted_box, ("up",)),  # a first encryption
    ("Bootstrap", seed_box, ("bootstrap", "--version", "v1.2.3")),
    ("Destroy", stopped_encrypted_box, ("destroy", "--yes")),
    ("DiskGrow", stopped_encrypted_box, ("disk-grow", "120")),
)


def resume_case(name, platform, setup, argv):
    def test(self):
        assert_resumes_after_each_step(self, platform, setup, argv)

    return type(name, (unittest.TestCase,), {"test_resumes_after_each_step": test})


# One class per command and host, because tests/run.py runs each in its own process.
for command, setup, argv in COMMANDS:
    for platform in ("darwin", "linux"):
        name = "Resume%s%s" % (command, platform.title())
        globals()[name] = resume_case(name, platform, setup, argv)


if __name__ == "__main__":
    unittest.main()
