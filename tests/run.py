"""Run each test class of each test_*.py module in its own process, as many at once as
YOLOBOX_TEST_WORKERS says (default: the CPU count). Prints the output of each failed
job, then one total line. Exits 1 when a job fails or, with YOLOBOX_FORBID_SKIP=1, when
a test is skipped. A module that does not import runs as one job, so its error prints.
"""

import concurrent.futures
import glob
import os
import re
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FORBID_SKIP = os.environ.get("YOLOBOX_FORBID_SKIP") == "1"
WORKERS = int(os.environ.get("YOLOBOX_TEST_WORKERS") or os.cpu_count())


def number(pattern, output):
    found = re.search(pattern, output, re.M)
    return int(found.group(1)) if found else 0


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def jobs_of(name):
    tests = list(flatten(unittest.TestLoader().loadTestsFromName(name)))
    if any(type(test).__name__ == "_FailedTest" for test in tests):
        return [name]
    classes = sorted(
        {type(test).__name__ for test in tests if type(test).__module__ == name}
    )
    return ["%s.%s" % (name, cls) for cls in classes] or [name]


def run_job(job):
    done = subprocess.run(
        [sys.executable, "-m", "unittest", job],
        cwd=HERE,
        capture_output=True,
        text=True,
    )
    output = done.stdout + done.stderr
    skips = number(r"skipped=(\d+)", output)
    failed = done.returncode != 0 or (FORBID_SKIP and skips > 0)
    return job, failed, number(r"^Ran (\d+) tests?", output), skips, output


def main():
    paths = sorted(glob.glob(os.path.join(HERE, "test_*.py")))
    jobs = [job for path in paths for job in jobs_of(os.path.basename(path)[:-3])]
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(run_job, jobs))
    failed = [result for result in results if result[1]]
    for job, _, _, _, output in failed:
        print("==== %s\n%s" % (job, output))
    tests = sum(result[2] for result in results)
    skipped = sum(result[3] for result in results)
    print(
        "%d classes, %d tests, %d skipped, %d failed, %.1f s"
        % (len(results), tests, skipped, len(failed), time.monotonic() - started)
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
