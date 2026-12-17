#!/usr/bin/env python3
"""Print the test command of one part of a PR-gate job of ci.yml.

The deferred sweep runs the gate's native test modules against newer engine
releases (the ``newest-engine-modules`` job of ci-deferred.yml). It takes the
command from the gate job itself, so the module list cannot drift between the
two workflows: the part's step is the one conditioned on ``matrix.part == '<part>'``
(or, in a job whose cells may run both parts, ``matrix.<part> == 'yes'``) whose name
starts with ``Run the``.

The script runs outside Actions, so it must hold no ``${{ }}`` expression: matrix values reach it through
the step's ``env``, and the deferred step sets every name of that ``env``.

    python3 scripts/gate_commands.py mysql modules
    bash -c "$(python3 scripts/gate_commands.py mysql-compat modules)"

Requires PyYAML (requirements-dev.txt).
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

import yaml

GATE_WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def gate_command(workflow: Dict[str, Any], job: str, part: str) -> str:
    """The ``run`` script of ``job``'s ``part`` test step; ValueError unless exactly one step matches and
    a shell can run it."""
    steps = ((workflow.get("jobs") or {}).get(job) or {}).get("steps") or []
    wanted = (f"matrix.part == '{part}'", f"matrix.{part} == 'yes'")
    runs = [
        str(step["run"])
        for step in steps
        if any(w in str(step.get("if", "")) for w in wanted) and str(step.get("name", "")).startswith("Run the")
    ]
    if len(runs) != 1:
        raise ValueError(f"ci.yml job {job!r} has {len(runs)} test steps for part {part!r}, expected exactly 1")
    if "${{" in runs[0]:
        raise ValueError(f"ci.yml job {job!r} part {part!r} holds a workflow expression; pass the value through env")
    return runs[0]


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    workflow = yaml.safe_load(GATE_WORKFLOW.read_text(encoding="utf-8"))
    try:
        sys.stdout.write(gate_command(workflow, args[0], args[1]))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
