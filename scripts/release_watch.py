#!/usr/bin/env python3
"""Release watch: fail when upstream has a GA release newer than the newest one CI tests.

For each engine family this compares the newest GA release upstream with the
highest version the workflows test:

* ``postgres`` (series = major), ``mysql`` (series = major.minor, Innovation
  releases included) and ``mariadb`` (series = major.minor, rolling releases
  included): the newest GA tag of the official Docker Hub image, against the
  images in .github/workflows/*.yml (Percona builds are not upstream releases
  and are ignored).
* ``sqlite``: the newest release on sqlite.org/chronology.html, against the
  newest library the job can load (CPython's bundled ``sqlite3`` and ``apsw``,
  whose wheels bundle their own SQLite and lag a release by days, sometimes
  skipping one). A SQLite release gets ``SQLITE_GRACE_DAYS`` days as a warning
  before it fails the run: nothing here can ship the library earlier.

A newer upstream release fails the check unless ``.github/release-watch-waivers.json``
lists that exact version with a reason, a date and an ``expires`` date at most
``WAIVER_MAX_DAYS`` after it; an expired waiver fails again. Only network
trouble is tolerated: after bounded retries a family is reported ``unknown``
with the cause (a ``::warning::`` annotation) and the run stays green. A source
that answers but cannot be understood (no GA tag, no release table) fails the
run: the watch must not go blind silently.

    python3 scripts/release_watch.py

The network access is the two thin ``fetch_*`` functions; everything else is
pure and unit-tested in test_p2_ci_matrix_verification.py.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
WAIVERS = ROOT / ".github" / "release-watch-waivers.json"

Series = Tuple[int, ...]

# family -> (Docker Hub repository, number of version components that name a release series)
DOCKER_FAMILIES: Dict[str, Tuple[str, int]] = {
    "postgres": ("postgres", 1),
    "mysql": ("mysql", 2),
    "mariadb": ("mariadb", 2),
}
SQLITE = "sqlite"
FAMILIES = (*DOCKER_FAMILIES, SQLITE)

SQLITE_GRACE_DAYS = 30
WAIVER_MAX_DAYS = 90

# Network bounds: a failing endpoint costs at most ATTEMPTS * TIMEOUT_S plus the pauses.
ATTEMPTS = 3
BACKOFF_S = (2.0, 5.0)
TIMEOUT_S = 20
HUB_PAGES = 5  # 100 tags per page, most recently pushed first: a new series is among them
HUB_URL = "https://hub.docker.com/v2/repositories/library/{repo}/tags?page_size=100&ordering=last_updated"
SQLITE_CHRONOLOGY_URL = "https://sqlite.org/chronology.html"


# --------------------------------------------------------------------------
# Pure logic
# --------------------------------------------------------------------------


def parse_release_tag(tag: str, length: int) -> Optional[Series]:
    """The first ``length`` components of a GA release tag (``19``, ``26.10``, ``13.1.2``).

    Only tags made of dot-separated decimal numbers are GA releases; ``19beta1``,
    ``13.1-rc``, ``18-alpine``, ``latest`` and the like return None, and so does a
    tag with fewer than ``length`` components (``mariadb:13`` names a line, not a series).
    """
    parts = tag.split(".")
    if not 1 <= len(parts) <= 3 or not all(p.isascii() and p.isdigit() for p in parts):
        return None
    if len(parts) < length:
        return None
    return tuple(int(p) for p in parts[:length])


def newest_series(tags: Iterable[str], length: int) -> Optional[Series]:
    series = [s for s in (parse_release_tag(t, length) for t in tags) if s is not None]
    return max(series, default=None)


def format_series(series: Series) -> str:
    return ".".join(str(n) for n in series)


class _ChronologyCells(HTMLParser):
    """The text of every ``<td>`` of the page, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.cells: List[str] = []
        self._open = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "td":
            self._open = True
            self.cells.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "td":
            self._open = False

    def handle_data(self, data: str) -> None:
        if self._open:
            self.cells[-1] += data


def parse_sqlite_chronology(text: str) -> Optional[Tuple[Series, date]]:
    """The newest release (version, release date) of sqlite.org/chronology.html, or None.

    The page is a table of ``<td>date</td><td>version</td>`` rows; maintenance
    releases of older series are rows too, so the newest is the highest version.
    """
    parser = _ChronologyCells()
    parser.feed(text)
    releases: List[Tuple[Series, date]] = []
    for day, version in zip(parser.cells, parser.cells[1:]):
        version = version.strip()
        parsed = parse_release_tag(version, 3)
        if parsed is None or len(version.split(".")) != 3:
            continue
        try:
            released = date.fromisoformat(day.strip())
        except ValueError:
            continue
        releases.append((parsed, released))
    return max(releases, default=None)


@dataclass(frozen=True)
class Waiver:
    family: str
    version: str
    reason: str
    date: str
    expires: str


def parse_waivers(text: str) -> List[Waiver]:
    """Waivers from the checked-in JSON; ValueError names the first malformed entry."""
    data = json.loads(text)
    entries = data.get("waivers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError('waiver file must be an object {"waivers": [...]}')
    waivers: List[Waiver] = []
    for i, entry in enumerate(entries):
        keys = ("family", "version", "reason", "date", "expires")
        if not isinstance(entry, dict) or set(entry) != set(keys):
            raise ValueError(f"waiver #{i}: needs exactly the keys {', '.join(keys)}")
        family, version, reason, day, expires = (entry[k] for k in keys)
        if family not in FAMILIES:
            raise ValueError(f"waiver #{i}: family must be one of {FAMILIES}, got {family!r}")
        length = 3 if family == SQLITE else DOCKER_FAMILIES[family][1]
        parsed = parse_release_tag(str(version), length)
        if parsed is None or len(str(version).split(".")) != length:
            raise ValueError(f"waiver #{i}: version {version!r} must be an exact {length}-component release number")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"waiver #{i}: a reason is required")
        try:
            waived_on = date.fromisoformat(str(day))
            expires_on = date.fromisoformat(str(expires))
        except ValueError:
            raise ValueError(f"waiver #{i}: date {day!r} and expires {expires!r} must be YYYY-MM-DD") from None
        if not waived_on < expires_on <= waived_on + timedelta(days=WAIVER_MAX_DAYS):
            raise ValueError(
                f"waiver #{i}: expires {expires} must be after the waiver date {day} "
                f"and at most {WAIVER_MAX_DAYS} days after it"
            )
        waivers.append(Waiver(family, str(version), reason.strip(), str(day), str(expires)))
    return waivers


@dataclass(frozen=True)
class Finding:
    family: str
    # ok | waived | grace (SQLite release inside its grace period) | behind
    # | unknown (the network failed) | broken (the source answered but was not understood)
    status: str
    newest: Optional[Series]
    tested: Series
    detail: str

    @property
    def failed(self) -> bool:
        return self.status in ("behind", "broken")


FIX_HINT = {
    "postgres": "add postgres:{v} to the pg-version axis of the `postgres` job in ci.yml",
    "mysql": "add mysql:{v} to the compatibility-sweep and newest-engine-modules rows of ci-deferred.yml",
    "mariadb": "add mariadb:{v} to the compatibility-sweep and newest-engine-modules rows of ci-deferred.yml",
    "sqlite": "update the SQLite driver the jobs install (apsw bundles its own SQLite) or add a CI row that runs {v}",
}


def evaluate(
    family: str,
    newest: Optional[Series],
    tested: Series,
    waivers: Sequence[Waiver],
    *,
    today: date,
    released: Optional[date] = None,
    unknown_cause: str = "",
    broken_cause: str = "",
) -> Finding:
    """Compare one family.

    ``unknown_cause`` (the network failed) makes it a warning; ``broken_cause``
    (the source answered but was not understood) makes it a failure. ``released``
    is the upstream release date (SQLite only: it starts the grace period).
    """
    if broken_cause:
        return Finding(family, "broken", None, tested, broken_cause)
    if unknown_cause or newest is None:
        return Finding(family, "unknown", None, tested, unknown_cause or "no upstream release found")
    if newest <= tested:
        return Finding(family, "ok", newest, tested, "")
    version = format_series(newest)
    waiver = next((w for w in waivers if w.family == family and w.version == version), None)
    if waiver is not None and today <= date.fromisoformat(waiver.expires):
        return Finding(
            family, "waived", newest, tested,
            f"waived on {waiver.date} until {waiver.expires}: {waiver.reason}",
        )
    if family == SQLITE and released is not None and (today - released).days <= SQLITE_GRACE_DAYS:
        due = released + timedelta(days=SQLITE_GRACE_DAYS)
        return Finding(
            family, "grace", newest, tested,
            f"SQLite {version} was released on {released}; it fails the watch after {due} "
            f"unless a driver that bundles it is tested by then",
        )
    expired = f"The waiver of {waiver.date} expired on {waiver.expires}. " if waiver is not None else ""
    hint = FIX_HINT[family].format(v=version)
    return Finding(
        family,
        "behind",
        newest,
        tested,
        f"{expired}upstream has {version}, the highest tested is {format_series(tested)}. To fix: {hint}, run the "
        f"native suites against it, and regenerate the README/GUIDE tables (python3 test_readme_examples.py "
        f"--print-engines / --print-matrix). To waive for now (at most {WAIVER_MAX_DAYS} days): add "
        f'{{"family": "{family}", "version": "{version}", "reason": "...", "date": "YYYY-MM-DD", '
        f'"expires": "YYYY-MM-DD"}} to .github/release-watch-waivers.json.',
    )


def report(findings: Sequence[Finding]) -> List[str]:
    """One GitHub Actions line per finding: ``::error::`` for a failure, ``::warning::`` when attention is due."""
    lines = []
    for f in findings:
        newest = format_series(f.newest) if f.newest else "?"
        head = f"release-watch {f.family}: newest GA {newest}, highest tested {format_series(f.tested)}"
        if f.failed:
            lines.append(f"::error::{head}: {f.status.upper()}: {f.detail}")
        elif f.status == "unknown":
            lines.append(f"::warning::{head}: UNKNOWN ({f.detail}); not failing on a lookup problem")
        elif f.status == "grace":
            lines.append(f"::warning::{head}: {f.detail}")
        else:
            lines.append(f"{head}: {f.status}{': ' + f.detail if f.detail else ''}")
    return lines


# --------------------------------------------------------------------------
# Network (thin) and retry
# --------------------------------------------------------------------------


class FetchError(Exception):
    """An upstream lookup failed after all retries; the message names the cause."""


def with_retries(
    fn: Callable[[], object],
    *,
    attempts: int = ATTEMPTS,
    backoff: Sequence[float] = BACKOFF_S,
    sleep: Optional[Callable[[float], None]] = None,
) -> object:
    """``fn()``, retried on network and decoding errors; FetchError after ``attempts`` failures."""
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            return fn()
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
            last = exc
            if attempt + 1 < attempts:
                (sleep or time.sleep)(backoff[min(attempt, len(backoff) - 1)])
    raise FetchError(f"{type(last).__name__}: {last} (after {attempts} attempts)")


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "release-watch"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310 (fixed https URLs)
        return response.read()


def fetch_docker_tags(repo: str) -> List[str]:
    """Tag names of the official image, most recently pushed first, at most HUB_PAGES pages."""

    def pages() -> List[str]:
        names: List[str] = []
        url: Optional[str] = HUB_URL.format(repo=repo)
        for _ in range(HUB_PAGES):
            if not url:
                break
            data = json.loads(_get(url))
            names += [str(t["name"]) for t in data["results"]]
            url = data.get("next")
        return names

    tags = with_retries(pages)
    assert isinstance(tags, list)
    return tags


def fetch_sqlite_chronology() -> str:
    page = with_retries(lambda: _get(SQLITE_CHRONOLOGY_URL).decode("utf-8"))
    assert isinstance(page, str)
    return page


# --------------------------------------------------------------------------
# Tested versions and driver
# --------------------------------------------------------------------------


def highest_tested(tags: Iterable[str], length: int) -> Optional[Series]:
    """The highest upstream series among the image tags the workflows run (Percona builds are not upstream releases)."""
    return newest_series((t for t in tags if not t.startswith("Percona ")), length)


def tested_docker_series() -> Dict[str, Series]:
    """Highest upstream series of each Docker family in the workflows' matrices (generated-table machinery)."""
    sys.path.insert(0, str(ROOT / "tests"))
    sys.path.insert(0, str(ROOT))
    import test_readme_examples as tables

    products = {"postgres": "PostgreSQL", "mysql": "MySQL", "mariadb": "MariaDB"}
    tags: Dict[str, List[str]] = {family: [] for family in DOCKER_FAMILIES}
    for workflow in ("ci.yml", "ci-deferred.yml", "ci-extended.yml"):
        cells, _ = tables._engine_cells(tables.render_matrix_rows(tables.load_workflow(tables.WORKFLOWS / workflow)))
        for family, product in products.items():
            tags[family] += cells[product]
    highest = {family: highest_tested(found, DOCKER_FAMILIES[family][1]) for family, found in tags.items()}
    missing = [family for family, series in highest.items() if series is None]
    if missing:
        raise RuntimeError(f"no tested version found in the workflows for {missing}")
    return {family: series for family, series in highest.items() if series is not None}


def tested_sqlite_version() -> Series:
    """The newest SQLite library this environment loads: CPython's and, when installed, APSW's."""
    versions = [sqlite3.sqlite_version]
    try:
        import apsw  # pyright: ignore[reportMissingImports]  # optional driver, absent from the typing gate

        versions.append(apsw.sqlite_lib_version())
    except ImportError:
        pass
    parsed = [parse_release_tag(v, 3) for v in versions]
    return max(p for p in parsed if p is not None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    today = date.today()
    waivers = parse_waivers(WAIVERS.read_text(encoding="utf-8"))
    findings: List[Finding] = []
    tested = tested_docker_series()
    for family, (repo, length) in DOCKER_FAMILIES.items():
        try:
            newest = newest_series(fetch_docker_tags(repo), length)
        except FetchError as exc:
            findings.append(evaluate(family, None, tested[family], waivers, today=today,
                                     unknown_cause=f"Docker Hub lookup failed: {exc}"))
            continue
        broken = "" if newest is not None else f"no GA tag of {repo} among the newest {HUB_PAGES * 100} tags"
        findings.append(evaluate(family, newest, tested[family], waivers, today=today, broken_cause=broken))
    sqlite_tested = tested_sqlite_version()
    try:
        release = parse_sqlite_chronology(fetch_sqlite_chronology())
    except FetchError as exc:
        findings.append(evaluate(SQLITE, None, sqlite_tested, waivers, today=today,
                                 unknown_cause=f"sqlite.org lookup failed: {exc}"))
    else:
        if release is None:
            findings.append(evaluate(SQLITE, None, sqlite_tested, waivers, today=today,
                                     broken_cause="no release row found on sqlite.org/chronology.html"))
        else:
            findings.append(evaluate(SQLITE, release[0], sqlite_tested, waivers, today=today, released=release[1]))
    print("\n".join(report(findings)))
    return 1 if any(f.failed for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
