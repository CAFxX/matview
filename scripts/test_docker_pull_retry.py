"""Tests for scripts/docker_pull_retry.sh and for its use by every workflow.

A fake ``docker`` on PATH fails the first N pulls; backoff is zeroed through
DOCKER_PULL_RETRY_DELAYS (the real 5/15/45 s schedule is asserted textually).
"""
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "scripts" / "docker_pull_retry.sh"

_FAKE_DOCKER = """#!/bin/sh
n=$(cat "$FAKE_DIR/count" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$FAKE_DIR/count"
echo "$*" >> "$FAKE_DIR/calls"
if [ "$n" -le "$FAKE_FAILS" ]; then
  echo "Error response from daemon: 504 Gateway Timeout" >&2
  exit 1
fi
"""


def pull(fails: int, delays: str = "0 0 0") -> "tuple[int, int, str]":
    """Run docker_pull_retry against a docker failing `fails` times; return (rc, calls, stderr)."""
    with tempfile.TemporaryDirectory() as d:
        fake = Path(d) / "docker"
        fake.write_text(_FAKE_DOCKER)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", FAKE_DIR=d, FAKE_FAILS=str(fails),
                   DOCKER_PULL_RETRY_DELAYS=delays)
        r = subprocess.run(["sh", "-ec", f'. "{HELPER}"; docker_pull_retry img:1'], env=env,
                           capture_output=True, text=True, timeout=60)
        calls = (Path(d) / "calls").read_text().splitlines()
        assert all(c == "pull img:1" for c in calls), calls
        return r.returncode, len(calls), r.stderr


class HelperTest(unittest.TestCase):
    def test_succeeds_first_try_silently(self) -> None:
        self.assertEqual(pull(0), (0, 1, ""))

    def test_retries_until_success(self) -> None:
        for fails in (1, 2, 3):
            with self.subTest(fails=fails):
                rc, calls, err = pull(fails)
                self.assertEqual((rc, calls), (0, fails + 1))
                self.assertEqual(err.count("failed on attempt"), fails)

    def test_gives_up_after_four_attempts(self) -> None:
        rc, calls, err = pull(99)
        self.assertEqual((rc, calls), (1, 4))
        self.assertIn("giving up", err)
        self.assertEqual(err.count("retrying in"), 3)

    def test_default_backoff_is_5_15_45_seconds(self) -> None:
        self.assertIn('DOCKER_PULL_RETRY_DELAYS-"5 15 45"', HELPER.read_text())


def pull_site_problems(workflow: dict) -> "tuple[int, list[str]]":
    """Return (call sites, problems) for one parsed workflow.

    A call site is a docker_pull_retry call in a `run:` step. It must source the
    helper in the same step, and an actions/checkout step must precede it in the
    same job: scripts/docker_pull_retry.sh only exists once the repository is
    checked out. Raw `docker pull` lines are problems too.
    """
    sites, problems = 0, []
    for job_id, job in workflow["jobs"].items():
        checked_out = False
        for step in job.get("steps", []):
            checked_out = checked_out or str(step.get("uses", "")).startswith("actions/checkout@")
            lines = [ln.strip() for ln in str(step.get("run", "")).splitlines()]
            where = f"{job_id}: step {step.get('name', '?')!r}"
            if any(re.match(r"docker\s+pull\b", ln) for ln in lines):
                problems.append(f"{where}: raw docker pull")
            if not any(ln.startswith("docker_pull_retry ") for ln in lines):
                continue
            sites += sum(ln.startswith("docker_pull_retry ") for ln in lines)
            if ". scripts/docker_pull_retry.sh" not in lines:
                problems.append(f"{where}: helper not sourced")
            if not checked_out:
                problems.append(f"{where}: runs before actions/checkout, so the helper file is missing")
    return sites, problems


class WorkflowsTest(unittest.TestCase):
    def test_every_pull_goes_through_the_helper_after_checkout(self) -> None:
        total = 0
        for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            sites, problems = pull_site_problems(yaml.safe_load(wf.read_text()))
            self.assertEqual(problems, [], wf.name)
            total += sites
        self.assertGreaterEqual(total, 8)

    def test_checker_rejects_bad_call_sites(self) -> None:
        pull = {"name": "pull", "run": '. scripts/docker_pull_retry.sh\ndocker_pull_retry "$IMG"\n'}
        checkout = {"uses": "actions/checkout@v4"}

        def wf(*steps: dict) -> dict:
            return {"jobs": {"j": {"steps": list(steps)}}}

        self.assertEqual(pull_site_problems(wf(checkout, pull)), (1, []))
        self.assertIn("before actions/checkout", pull_site_problems(wf(pull, checkout))[1][0])
        self.assertIn("not sourced", pull_site_problems(wf(checkout, {"run": "docker_pull_retry x"}))[1][0])
        self.assertIn("raw docker pull", pull_site_problems(wf(checkout, {"run": "docker pull x"}))[1][0])
        # a checkout in another job does not count
        other = {"jobs": {"a": {"steps": [checkout]}, "b": {"steps": [pull]}}}
        self.assertEqual(len(pull_site_problems(other)[1]), 1)


if __name__ == "__main__":
    unittest.main()
