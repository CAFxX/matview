"""Tests for scripts/ci_retry.sh and for its use by every workflow.

Fake ``docker``, ``sudo`` and ``apt-get`` on PATH; backoff is zeroed through
CI_RETRY_DELAYS (the real 5/15/45/120/240 s schedule is asserted textually). The real
apt-get, where present, checks which sources the passed options make it read.
"""
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "scripts" / "ci_retry.sh"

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

# Appends each call to $FAKE_DIR/calls and fails the first $FAKE_FAILS calls whose
# arguments contain $FAKE_FAIL_ON.
_FAKE_APT_GET = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/calls"
case " $* " in *" $FAKE_FAIL_ON "*) ;; *) exit 0 ;; esac
n=$(cat "$FAKE_DIR/count" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$FAKE_DIR/count"
[ "$n" -gt "$FAKE_FAILS" ] || exit 100
"""


def fake_bin(directory: str, name: str, script: str) -> None:
    fake = Path(directory) / name
    fake.write_text(script)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)


def apt_install(etc: Path, apt_get: str = _FAKE_APT_GET, **env: str) -> "tuple[int, list[str], str]":
    """Run `apt_install pkg-a pkg-b` under `sh -e`; return (rc, apt-get calls, output)."""
    with tempfile.TemporaryDirectory() as d:
        fake_bin(d, "sudo", '#!/bin/sh\nexec "$@"\n')
        fake_bin(d, "apt-get", apt_get)
        full = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "FAKE_DIR": d, "APT_ETC": str(etc),
                "CI_RETRY_DELAYS": "0 0 0", "FAKE_FAILS": "0", "FAKE_FAIL_ON": "update", **env}
        r = subprocess.run(["sh", "-ec", f'. "{HELPER}"; apt_install pkg-a pkg-b'], env=full,
                           capture_output=True, text=True, timeout=60)
        log = Path(d) / "calls"
        return r.returncode, log.read_text().splitlines() if log.exists() else [], r.stdout + r.stderr


def etc_tree(root: Path, files: "dict[str, str]") -> Path:
    (root / "sources.list.d").mkdir(parents=True)
    for name, text in files.items():
        (root / name).write_text(text)
    return root


def deb822(uri: str) -> str:
    return f"Types: deb\nURIs: {uri}\nSuites: stable\nComponents: main\n"


def one_line(uri: str) -> str:
    return f"deb {uri} stable main\n"


def pull(fails: int, delays: str = "0 0 0") -> "tuple[int, int, str]":
    """Run docker_pull_retry against a docker failing `fails` times; return (rc, calls, stderr)."""
    with tempfile.TemporaryDirectory() as d:
        fake_bin(d, "docker", _FAKE_DOCKER)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", FAKE_DIR=d, FAKE_FAILS=str(fails),
                   CI_RETRY_DELAYS=delays)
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

    def test_default_backoff_is_5_15_45_120_240_seconds(self) -> None:
        self.assertIn('CI_RETRY_DELAYS-"5 15 45 120 240"', HELPER.read_text())


class AptInstallTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_update_then_install_read_only_the_ubuntu_list(self) -> None:
        for layout in ({"sources.list.d/ubuntu.sources": "", "sources.list": ""}, {"sources.list": ""}):
            with self.subTest(layout=sorted(layout)):
                etc = etc_tree(self.tmp / str(len(layout)), layout)
                used = etc / next(iter(layout))
                only = f"-o Dir::Etc::SourceList={used} -o Dir::Etc::SourceParts=-"
                self.assertEqual(apt_install(etc)[:2], (0, [f"{only} update", f"{only} install -y pkg-a pkg-b"]))

    def test_retries_update_and_install_together_and_is_bounded(self) -> None:
        etc = etc_tree(self.tmp / "etc", {"sources.list": ""})
        for fail_on, per_try in (("update", ["update"]), ("install", ["update", "install"])):
            for fails, rc, tries in ((1, 0, 2), (3, 0, 4), (99, 1, 4)):
                with self.subTest(fail_on=fail_on, fails=fails):
                    got, calls, out = apt_install(etc, FAKE_FAIL_ON=fail_on, FAKE_FAILS=str(fails))
                    verbs = [next(w for w in c.split() if w in ("update", "install")) for c in calls]
                    want = per_try * tries + (["install"] if rc == 0 and fail_on == "update" else [])
                    self.assertEqual((got, verbs), (rc, want), out)

    def test_fails_fast_without_an_ubuntu_list(self) -> None:
        rc, calls, out = apt_install(etc_tree(self.tmp / "etc", {}))
        self.assertEqual((rc, calls), (1, []))
        self.assertIn("no Ubuntu source list", out)

    @unittest.skipUnless(shutil.which("apt-get"), "needs apt-get")
    def test_real_apt_ignores_third_party_sources_of_both_formats(self) -> None:
        real = shutil.which("apt-get")
        for main, ubuntu in (("sources.list.d/ubuntu.sources", deb822), ("sources.list", one_line)):
            with self.subTest(main=main):
                root = self.tmp / ubuntu.__name__
                etc = etc_tree(root / "etc", {
                    main: ubuntu("http://ubuntu.invalid/ubuntu"),
                    "sources.list.d/microsoft-prod.list": one_line("http://third-party-list.invalid/x"),
                    "sources.list.d/azure.sources": deb822("http://third-party-deb822.invalid/x"),
                })
                conf = root / "apt.conf"
                conf.write_text(f'Dir::Etc "{etc}/";\nDir::State "{root}/state/";\nDir::Cache "{root}/cache/";\n')
                # Control: without the helper's options apt reads all three.
                control = subprocess.run([str(real), "update", "--print-uris"], capture_output=True, text=True,
                                         env={**os.environ, "APT_CONFIG": str(conf)}, check=True, timeout=60).stdout
                for host in ("ubuntu.invalid", "third-party-list.invalid", "third-party-deb822.invalid"):
                    self.assertIn(host, control)
                printing = f'#!/bin/sh\ncase " $* " in *" update "*) exec {real} "$@" --print-uris ;; esac\n'
                rc, _, out = apt_install(etc, printing, APT_CONFIG=str(conf))
                self.assertEqual(rc, 0, out)
                self.assertIn("ubuntu.invalid", out)
                self.assertNotIn("third-party", out)


# Helper function -> the raw commands (as leading words) that bypass it.
_HELPERS = {
    "docker_pull_retry": (("docker", "pull"),),
    "apt_install": (("apt",), ("apt-get",), ("apt-key",), ("add-apt-repository",)),
}


def shell_words(script: str) -> "list[list[str]]":
    """Tokenise a shell script line by line; quoted text stays one word, comments drop."""
    lines = []
    for line in script.replace("\\\n", " ").splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            lines.append(list(lexer))
        except ValueError:  # part of a multi-line quoted string
            lines.append(line.split())
    return lines


def runs(words: "list[str]", raw: "tuple[str, ...]") -> bool:
    """True if `raw` occurs anywhere in `words`, so that no prefix (assignment, sudo and its flags,
    env, timeout, a path) can hide it. An unquoted mention is flagged too: that fails loudly."""
    names = [w.rsplit("/", 1)[-1] for w in words]
    return any(tuple(names[i:i + len(raw)]) == raw for i in range(len(names)))


def helper_site_problems(workflow: dict) -> "tuple[dict[str, int], list[str]]":
    """Return (call sites per helper, problems) for one parsed workflow.

    A call site is a helper call in a `run:` step. It must source
    scripts/ci_retry.sh in the same step, and an actions/checkout step must
    precede it in the same job: the file only exists once the repository is
    checked out. Raw `docker pull` and apt command lines are problems too.
    """
    sites, problems = dict.fromkeys(_HELPERS, 0), []
    for job_id, job in workflow["jobs"].items():
        checked_out = False
        for step in job.get("steps", []):
            checked_out = checked_out or str(step.get("uses", "")).startswith("actions/checkout@")
            script = str(step.get("run", ""))
            lines = [ln.strip() for ln in script.splitlines()]
            words = shell_words(script)
            where = f"{job_id}: step {step.get('name', '?')!r}"
            calls = 0
            for helper, raws in _HELPERS.items():
                if any(runs(line, raw) for line in words for raw in raws):
                    problems.append(f"{where}: raw command instead of {helper}")
                n = sum(ln.startswith(f"{helper} ") for ln in lines)
                sites[helper] += n
                calls += n
            if not calls:
                continue
            if ". scripts/ci_retry.sh" not in lines:
                problems.append(f"{where}: helper not sourced")
            if not checked_out:
                problems.append(f"{where}: runs before actions/checkout, so the helper file is missing")
    return sites, problems


class WorkflowsTest(unittest.TestCase):
    def test_every_pull_and_apt_install_goes_through_the_helper_after_checkout(self) -> None:
        total = dict.fromkeys(_HELPERS, 0)
        for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            sites, problems = helper_site_problems(yaml.safe_load(wf.read_text()))
            self.assertEqual(problems, [], wf.name)
            total = {helper: total[helper] + n for helper, n in sites.items()}
        self.assertGreaterEqual(total["docker_pull_retry"], 8)
        self.assertGreaterEqual(total["apt_install"], 1)

    def test_checker_rejects_bad_call_sites(self) -> None:
        checkout = {"uses": "actions/checkout@v4"}

        def wf(*steps: dict) -> dict:
            return {"jobs": {"j": {"steps": list(steps)}}}

        for call, raws in (("docker_pull_retry img", ["docker pull x"]),
                           ("apt_install pkg", [
                               "sudo apt-get update",
                               "true && sudo apt install -y x",
                               "sudo -E apt-get update",
                               "DEBIAN_FRONTEND=noninteractive sudo apt-get install -y x",
                               "DEBIAN_FRONTEND=noninteractive sudo -E -u root /usr/bin/apt-get update",
                               "sudo \\\n  apt-get update",
                           ])):
            step = {"run": f". scripts/ci_retry.sh\n{call}\n"}
            self.assertEqual(helper_site_problems(wf(checkout, step))[1], [])
            self.assertIn("before actions/checkout", helper_site_problems(wf(step, checkout))[1][0])
            self.assertIn("not sourced", helper_site_problems(wf(checkout, {"run": call}))[1][0])
            for raw in raws:
                # alone, and injected next to a proper helper call
                for script in (raw, f"{step['run']}{raw}\n"):
                    problems = helper_site_problems(wf(checkout, {"run": script}))[1]
                    self.assertTrue(any("raw command" in p for p in problems), script)
            quiet = {"run": f'{step["run"]}echo "apt-get docker pull"  # apt-get\n'}
            self.assertEqual(helper_site_problems(wf(checkout, quiet))[1], [])
            # a checkout in another job does not count
            other = {"jobs": {"a": {"steps": [checkout]}, "b": {"steps": [step]}}}
            self.assertEqual(len(helper_site_problems(other)[1]), 1)


if __name__ == "__main__":
    unittest.main()
