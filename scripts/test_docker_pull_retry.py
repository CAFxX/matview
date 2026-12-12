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


class WorkflowsTest(unittest.TestCase):
    def test_every_pull_goes_through_the_helper(self) -> None:
        pulls = 0
        for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            text = wf.read_text()
            self.assertIsNone(re.search(r"^\s*(?!#).*\bdocker\s+pull\b", text, re.M), f"{wf.name}: raw docker pull")
            for m in re.finditer(r"^( *)docker_pull_retry ", text, re.M):
                pulls += 1
                before = text[: m.start()].rsplit("run: |", 1)[-1]
                self.assertIn(". scripts/docker_pull_retry.sh", before, f"{wf.name}: helper not sourced")
        self.assertGreaterEqual(pulls, 8)


if __name__ == "__main__":
    unittest.main()
