#!/usr/bin/env python3
"""Run one part of test_matview_sync.py through the scripts/ci_parallel.py pool.

The deferred sweep runs the whole of test_matview_sync.py once per engine cell,
split over ``PART_COUNT`` jobs (a matrix axis) so that every job stays within the
15 minute budget. Part ``i`` runs Suite 12 (the differential fuzzer, 8 seeds at
scale 2, the bulk of the work) restricted to seed shard ``i/PART_COUNT``, plus the
suites in ``EXTRA_SUITES[i]``; together the parts run every suite exactly once
(``test_p2_ci_matrix_verification.py`` checks this partition).

    python3 scripts/suite_parts.py --part 2 --jobs 2 --durations ci-durations.json

Everything after the options of this script is passed to ci_parallel.py
(``--jobs`` is required there); the part's tasks are appended as ``--task``.
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional, Sequence

import ci_parallel

# Suites other than 12 run alongside Suite 12's seed shard in the part with the
# same index; None means the part runs its seed shard alone. Serial minutes
# measured on the 2026-12-03/06 MariaDB 13.0 runs: Suite 12 is 4.6 min per seed
# (2 seeds per part), suites 2-8 about 4, 9-11,13,unit about 4, suite 1 about 3.
EXTRA_SUITES: Sequence[Optional[str]] = ("2-8", "9-11,13,unit", "1", None)
PART_COUNT = len(EXTRA_SUITES)


def part_tasks(part: int) -> List[str]:
    """The test_matview_sync.py commands of one part; ValueError for an unknown part."""
    if not 0 <= part < PART_COUNT:
        raise ValueError(f"part must be 0..{PART_COUNT - 1}, got {part}")
    tasks = [f"python3 tests/test_matview_sync.py --suites 12 --seed-shard {part}/{PART_COUNT}"]
    extra = EXTRA_SUITES[part]
    if extra is not None:
        tasks.append(f"python3 tests/test_matview_sync.py --suites {extra}")
    return tasks


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--part", type=int, required=True, help=f"0..{PART_COUNT - 1}")
    args, pool_args = ap.parse_known_args(argv)
    try:
        tasks = part_tasks(args.part)
    except ValueError as exc:
        ap.error(str(exc))
    return ci_parallel.main([*pool_args, *(a for t in tasks for a in ("--task", t))])


if __name__ == "__main__":
    sys.exit(main())
