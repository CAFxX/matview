"""Structured diagnostics for maintenance-strategy decisions.

A diagnostic tells the user which maintenance strategy a view got and why,
whenever matview cannot use the fast exact algebraic maintenance:

* exact result required (the default): ``exact result required: falling back
  to strategy <X>`` -- matview keeps the result equal to the original view by
  a more expensive strategy;
* relaxed result allowed (an explicit per-code opt-in): ``relaxed result
  allowed: using strategy <Y>`` -- matview uses a faster strategy whose result
  may differ from the original view as documented.

Strategy names are defined once here (``Strategy``) and used by the planner,
the diagnostics, the CLI output, the README and the tests. The registry is
open: new strategies and new diagnostic codes are added here.
"""

from __future__ import annotations

import logging
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, Sequence, Tuple

from ._immutable import deep_freeze as _deep_freeze, deep_thaw as _deep_thaw
from .engines import UnsupportedMaterializedViewError

_LOG = logging.getLogger("matview")


EXACT_LEAD = "exact result required: falling back to strategy"
RELAXED_LEAD = "relaxed result allowed: using strategy"
NOTE_LEAD = "recommendation:"


class Strategy(str, Enum):
    """Human-readable maintenance strategy names (shared vocabulary)."""

    FULL_REFRESH = "full refresh of the original query"
    ALGEBRAIC_DELTA = "algebraic delta (add/subtract)"
    GROUP_SCOPED_RECOMPUTE = "group-scoped recompute"
    # SQLite: algebraic join deltas, except that the AFTER UPDATE/DELETE
    # triggers of a source whose cascading FK actions reach another join
    # source re-run the plan's population for the whole view.
    CASCADE_PARENT_REBUILD = "rebuild on cascading parent UPDATE/DELETE"
    # Relaxed single-table float aggregates: plan.strategy algebraic_delta,
    # the order-sensitive columns natively recomputed per group after the lock.
    ALGEBRAIC_DELTA_NATIVE_RECOMPUTE = "algebraic delta with post-lock native group recompute"
    # No strategy satisfies the requested guarantee: registration is refused.
    REFUSED = "none (registration refused)"


class DiagnosticSeverity(str, Enum):
    NOTE = "note"  # recommendation: nothing about the result guarantee changed; never a Python warning
    INFO = "info"
    WARNING = "warning"


# Diagnostic codes (open registry).
# Relaxed opt-in FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED: full refresh, equal to a
# read of the live view at refresh time.
FLOAT_RELAXED_REFRESH = "FLOAT_RELAXED_REFRESH"
# Default: an order-sensitive floating-point aggregate is refused (its live
# result is plan-dependent); the diagnostic carries computed remedies.
FLOAT_PLAN_DEPENDENT_REFUSED = "FLOAT_PLAN_DEPENDENT_REFUSED"
FLOAT_RELAXED_MAINTENANCE = "FLOAT_RELAXED_MAINTENANCE"
# SQLite reads a column outside every aggregate and GROUP BY key of a grouped SELECT from an arbitrary row of the group.
SQLITE_UNGROUPED_COLUMN_REFUSED = "SQLITE_UNGROUPED_COLUMN_REFUSED"
SQLITE_STRICT_RECOMMENDED = "SQLITE_STRICT_RECOMMENDED"
# SQLite: the view calls a function that is not built in; every connection that writes its source tables must define it.
SQLITE_APPLICATION_FUNCTION = "SQLITE_APPLICATION_FUNCTION"
SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT = "SQLITE_COMPOUND_AFFINITY_PLAN_DEPENDENT"
MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT = "MYSQL_GENERATED_INDEX_KEY_TYPE_PLAN_DEPENDENT"


@dataclass(frozen=True)
class Diagnostic:
    """One diagnostic for one view.

    ``columns`` and ``expressions`` name the output columns and aggregate
    expressions that triggered it; ``strategy`` is the strategy in effect;
    ``message`` starts with ``EXACT_LEAD`` or ``RELAXED_LEAD`` (a fallback or a
    relaxed mode) or, for a ``NOTE`` (a recommendation that changes no
    guarantee), with ``NOTE_LEAD``."""

    code: str
    severity: DiagnosticSeverity
    view: str
    strategy: Strategy
    columns: Tuple[str, ...]
    expressions: Tuple[str, ...]
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)
    # Concrete, view-specific ways to get the view accepted, each a mapping with
    # ``kind`` ``accept_limitation`` (``code``), ``rewrite`` (``target``,
    # ``replacement``, ``view_sql``: the whole rewritten SELECT, ``note``) or
    # ``schema_change``.
    remedies: Tuple[Mapping[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "expressions", tuple(self.expressions))
        object.__setattr__(self, "details", _deep_freeze(self.details))
        object.__setattr__(self, "remedies", tuple(_deep_freeze(dict(r)) for r in self.remedies))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "view": self.view,
            "strategy": self.strategy.value,
            "columns": list(self.columns),
            "expressions": list(self.expressions),
            "message": self.message,
            "details": _deep_thaw(self.details),
            "remedies": [_deep_thaw(r) for r in self.remedies],
        }

    def __str__(self) -> str:
        return f"[{self.code}] view {self.view}: {self.message}"


def format_remedies(remedies: Sequence[Mapping[str, str]]) -> str:
    """Human-readable list of remedies (the error message and the CLI text)."""
    lines = []
    for i, r in enumerate(remedies, start=1):
        if r.get("kind") == "accept_limitation":
            lines.append(f"  {i}. accept the relaxed result: accept_limitations=['{r['code']}'] / --accept-limitation {r['code']} ({r.get('note', '')})")
        elif r.get("kind") == "schema_change":
            lines.append(f"  {i}. for {r['target']}: {r['replacement']} ({r.get('note', '')})")
        else:
            lines.append(f"  {i}. rewrite {r['target']} as {r['replacement']} ({r.get('note', '')})")
    return "\n".join(lines)


class DiagnosedRefusal(UnsupportedMaterializedViewError):
    """A refusal that carries its ``Diagnostic`` (with computed ``remedies``)."""

    def __init__(self, diagnostic: Diagnostic) -> None:
        super().__init__(f"{diagnostic}\nRemedies:\n{format_remedies(diagnostic.remedies)}")
        self.diagnostic = diagnostic


class MatviewDiagnosticWarning(UserWarning):
    """Python warning carrying a ``Diagnostic`` (``warning.diagnostic``)."""

    def __init__(self, diagnostic: Diagnostic) -> None:
        super().__init__(str(diagnostic))
        self.diagnostic = diagnostic


def exact_fallback_message(strategy: Strategy, reason: str, cost: str, remedy: str) -> str:
    return f"{EXACT_LEAD} {strategy.value}. Why: {reason} Cost: {cost} To change it: {remedy}"


def relaxed_message(strategy: Strategy, contract: str, remedy: str) -> str:
    return f"{RELAXED_LEAD} {strategy.value}. Contract: {contract} To return to exact: {remedy}"


def emit(diagnostics: Iterable[Diagnostic], silence: Sequence[str] = (), stacklevel: int = 3) -> None:
    """Emit each diagnostic as a MatviewDiagnosticWarning (and a WARNING
    record on the ``matview`` logger), except ``NOTE`` recommendations (an INFO
    log record only), unless its code is in
    ``silence`` (the per-code suppression for applications that already
    decided; the global ``ignore_limitations`` never silences diagnostics)."""
    silenced = set(silence or ())
    for d in diagnostics:
        if d.code in silenced:
            continue
        if d.severity == DiagnosticSeverity.NOTE:
            _LOG.info("%s", d)  # a recommendation is logged, never raised as a warning
            continue
        if _LOG.hasHandlers():  # no duplicate via logging's last-resort stderr handler
            _LOG.warning("%s", d)
        warnings.warn(MatviewDiagnosticWarning(d), stacklevel=stacklevel)
