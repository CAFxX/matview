"""How a column of a SQLite view is stored and read back so that it keeps the affinity of the live view's column.

A comparison converts its operands by the affinity of the *columns* in it, and every column of a view has one (that of
the column or ``CAST`` it is, none for any other expression). A stored copy must therefore be read with the same
affinity, which a table column gives by converting each value written to it. That conversion changes some values the
live view returns unchanged, so a column is stored in one of four ways (``Stored``), chosen from the affinity the engine
reports for the view's column and from where its values come from (``output_leaves``):

* ``DECLARED``: the table column has the affinity. The values are what that affinity makes of them already (a column of
  a base table, a ``CAST`` to INTEGER or TEXT), so storing them converts nothing.
* ``CAST``: the table column has no affinity and the reader reads it through ``CAST(c AS REAL|NUMERIC)``. The values are
  results of such a cast, which a REAL or NUMERIC column would convert again (``CAST('1e16' AS NUMERIC)`` is a REAL
  that a NUMERIC column stores as an integer; ``CAST('-0.0x' AS REAL)`` is -0.0, which a REAL column stores as 0.0)
  and which the cast does not change a second time.
* ``RAW``: no affinity, read as stored: the view's column is BLOB (a column declared BLOB or without a type, or the
  column of a compound select whose arms disagree on text against numbers).
* ``STRIPPED``: no affinity, read through unary plus, which also gives the column none: the view's column is an
  expression, and unlike a table column an expression takes the affinity of a TEXT column it is compared with.

A column that is none of these is refused with a remedy: only a few shapes of REAL and NUMERIC columns (and of
INTEGER and TEXT columns of a compound select whose arms differ) can be stored so that every value survives, and a
shape this module cannot trace to its source is not guessed at.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

import sqlglot.errors
from sqlglot import exp as sqlglot_exp

from .engines import Dialect
from .sql_frontend import _sqlite_type_affinity, parse_sql_ast
from .sqlite_dialect import WRITTEN_TYPE


class Stored(str, Enum):
    DECLARED = "declared"
    CAST = "cast"
    RAW = "raw"
    STRIPPED = "stripped"


#: The affinity of each column of a base table (lower-case name to affinity), or None when the table is not known.
ColumnsOf = Callable[[str], Optional[Dict[str, str]]]


def sqlite_result_affinity(declared: str) -> str:
    """The affinity class of a view column from the declared type SQLite reports for it: ``NONE`` for an expression
    (it reports no type), else the affinity of that type, which includes ``BLOB`` (a column declared BLOB, ANY or
    with no type). The two differ in a comparison: a column compared with an expression takes the affinity of the
    column (``NONE`` expression vs TEXT column: the text conversion applies), while two columns compare without
    conversion unless one is numeric (``BLOB`` column vs TEXT column)."""
    return _sqlite_type_affinity(declared) if declared.strip() else "NONE"


def _is_real_zero(number: sqlglot_exp.Literal) -> bool:
    """Whether the numeric literal ``number`` is a real that is zero (``0.0``, ``.0``, ``0e5``; not the integer 0)."""
    return not number.name.isdigit() and float(number.name) == 0.0


@dataclass(frozen=True)
class Leaf:
    """Where the values of a view column come from, in one arm of a compound select: ``BASE`` a column of a base table
    (``affinity`` is its), ``CAST`` the result of a ``CAST`` (``affinity`` is that of its target when sure), ``NULL`` the
    literal, ``STRING`` a string literal or a ``||`` (text whatever its operands), ``INT`` an integer literal, ``REAL`` a number written with a point or an
    exponent, ``EXPR`` any other expression (it has no
    affinity), ``OTHER`` a column or anything else this module cannot trace to its source."""

    kind: str
    affinity: str = ""
    #: The one value of a column of the first arm of the select that is not a compound or a derived table: before
    #: SQLite 3.44 the column of a compound has the affinity of its first arm, and the types the engine reports do not
    #: tell a BLOB column from an expression.
    first: bool = False
    #: One of the sources of a column that ``USING`` or ``NATURAL`` merges behind a RIGHT or FULL JOIN (a COALESCE of
    #: them): no affinity converts its value, so the pairs of ``_STABLE_BASE`` (found for the arms of a compound) do not apply.
    merged: bool = False


_OTHER = Leaf("OTHER")
_FIXPOINT_ROUNDS = 6  # the leaf kinds are few: a recursive CTE settles in two or three rounds
_ROWID_NAMES = frozenset({"rowid", "_rowid_", "oid"})

#: The affinities of a base column whose values a stored column of the key's affinity keeps unchanged, for a column
#: that SQLite reports with the key's affinity although the arms of its compound select differ. Found by running every
#: pair of arms against the live view (a read of it and a read behind ``LIMIT -1``); a REAL arm under an INTEGER or
#: NUMERIC column is the one that fails (``5.0`` is stored as ``5``), and a numeric arm under TEXT never has this
#: affinity (SQLite reports BLOB then).
_STABLE_BASE: Dict[str, FrozenSet[str]] = {
    "INTEGER": frozenset({"INTEGER", "NUMERIC"}),
    "NUMERIC": frozenset({"INTEGER", "NUMERIC"}),
    "REAL": frozenset({"REAL", "INTEGER", "NUMERIC"}),
    "TEXT": frozenset({"TEXT"}),
}


#: The affinities of a source column whose values a stored column of the key's affinity keeps unchanged, for the column
#: of a ``USING`` that merges the sources (no pair of ``_STABLE_BASE``: that was found for the arms of a compound, whose
#: REAL column converts an INTEGER arm). The values of an INTEGER and of a NUMERIC column are alike: numbers that no
#: numeric affinity converts again, and text that is not a well formed number.
_MERGED_STABLE: Dict[str, FrozenSet[str]] = {
    "INTEGER": frozenset({"INTEGER", "NUMERIC"}),
    "NUMERIC": frozenset({"INTEGER", "NUMERIC"}),
}


def _peeled(item: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
    """The expression of an output item without its alias, parentheses and collation (none of which changes the value
    or its affinity)."""
    node = item.this if isinstance(item, sqlglot_exp.Alias) else item
    while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Collate)):
        node = node.this
    return node


def _refers_to(node: sqlglot_exp.Expr, table: str) -> bool:
    """Whether ``node`` reads the (unqualified) table or CTE called ``table`` anywhere."""
    return any(not t.db and t.name.lower() == table for t in node.find_all(sqlglot_exp.Table))


def _is_star(item: sqlglot_exp.Expr) -> bool:
    return isinstance(item, sqlglot_exp.Star) or (isinstance(item, sqlglot_exp.Column) and isinstance(item.this, sqlglot_exp.Star))


def _arms(node: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
    """The SELECTs of a compound select, left to right, through parentheses and nested set operations."""
    while isinstance(node, sqlglot_exp.Subquery) and not node.args.get("alias"):
        node = node.this
    if isinstance(node, sqlglot_exp.SetOperation):
        return _arms(node.this) + _arms(node.expression)
    return [node]


class _Tracer:
    """Resolves the output columns of a SELECT to their ``Leaf`` kinds through compound selects, derived tables and
    CTEs. Anything it cannot resolve is ``OTHER``: a source it does not know, a column it cannot tell the source of."""

    def __init__(self, root: sqlglot_exp.Expr, columns_of: ColumnsOf) -> None:
        self.columns_of = columns_of
        prefix = root.args.get("with_")
        self._fixpoint: Dict[str, List[Tuple[str, List[Leaf]]]] = {}
        self.ctes: Dict[str, sqlglot_exp.Expr] = {c.alias.lower(): c.this for c in prefix.expressions} if prefix is not None else {}
        # ``WITH c(a, b) AS (...)`` names the columns of c, whatever the select inside calls its own
        self.cte_columns: Dict[str, List[str]] = (
            {c.alias.lower(): [i.name.lower() for i in c.args["alias"].columns] for c in prefix.expressions if c.args["alias"].columns}
            if prefix is not None
            else {}
        )

    def columns(self, node: sqlglot_exp.Expr, depth: int = 0) -> List[List[Leaf]]:
        """The leaves of each output column of ``node`` (a SELECT or a compound of them), one list per column."""
        out: List[List[Leaf]] = []
        for n, arm in enumerate(_arms(node)):
            row = self._arm(arm, depth)
            if depth == 0 and n == 0:
                row = [[dataclasses.replace(leaf, first=True) for leaf in leaves] if len(leaves) == 1 else leaves for leaves in row]
            if len(row) != len(out) and out:
                return [[_OTHER]] * max(len(row), len(out))
            out = [[*prev, *leaves] for prev, leaves in zip(out, row)] if out else [list(leaves) for leaves in row]
        return out

    def _sources(self, arm: sqlglot_exp.Expr) -> List[sqlglot_exp.Expr]:
        found = [arm.args.get("from_"), *(arm.args.get("joins") or [])]
        return [src.this for src in found if src is not None]

    def _source_columns(self, source: sqlglot_exp.Expr, depth: int) -> Optional[List[Tuple[str, List[Leaf]]]]:
        """``(name, leaves)`` of each column a source of a FROM clause provides, or None when they are not known."""
        if isinstance(source, sqlglot_exp.Table):
            cte = self.ctes.get(source.name.lower()) if not source.db else None
            if cte is not None:
                name = source.name.lower()
                derived = self._recursive_cte(name, cte, depth) if _refers_to(cte, name) else self._derived(cte, depth)
                named = self.cte_columns.get(name)
                if derived is None or named is None:
                    return derived
                return [(name, leaves) for name, (_, leaves) in zip(named, derived)] if len(named) == len(derived) else None
            main = not source.db or source.db.lower() == "main"
            known = self.columns_of(source.name) if isinstance(source.this, sqlglot_exp.Identifier) and main else None
            return None if known is None else [(name, [Leaf("BASE", aff)]) for name, aff in known.items()]
        if isinstance(source, sqlglot_exp.Subquery):
            return self._derived(source.this, depth)
        return None

    def _recursive_cte(self, name: str, cte: sqlglot_exp.Expr, depth: int) -> Optional[List[Tuple[str, List[Leaf]]]]:
        """The columns of a recursive CTE: the leaves of its anchor arms, plus those of its recursive arms, where a
        reference to the CTE itself stands for the leaves found so far (a fixpoint over a finite set of leaves; the
        values of a recursive reference are the values the CTE has already produced). Inside its own definition the
        CTE is what the iteration has found so far."""
        if name in self._fixpoint:
            return self._fixpoint[name]
        arms = _arms(cte)
        names = self._names(arms[0], depth + 1) if isinstance(arms[0], sqlglot_exp.Select) else None
        anchors = [arm for arm in arms if not _refers_to(arm, name)]
        recursive = [arm for arm in arms if _refers_to(arm, name)]
        if depth > 8 or names is None or not anchors or anchors[0] is not arms[0]:
            return None
        current = self._merged([self._arm(arm, depth + 1) for arm in anchors])
        for _ in range(_FIXPOINT_ROUNDS):
            if current is None or len(current) != len(names):
                return None
            self._fixpoint[name] = list(zip(names, current))
            try:
                found = self._merged([current, *(self._arm(arm, depth + 1) for arm in recursive)])
            finally:
                del self._fixpoint[name]
            if found == current:
                return list(zip(names, current))
            current = found
        return None

    @staticmethod
    def _merged(rows: List[List[List[Leaf]]]) -> Optional[List[List[Leaf]]]:
        """The leaves of each column over several rows of columns (None when they do not all have as many columns)."""
        if any(len(row) != len(rows[0]) for row in rows):
            return None
        return [list(dict.fromkeys(leaf for row in rows for leaf in row[column])) for column in range(len(rows[0]))]

    def _is_base_table(self, source: sqlglot_exp.Expr) -> bool:
        return isinstance(source, sqlglot_exp.Table) and not source.db and source.name.lower() not in self.ctes

    def _derived(self, node: sqlglot_exp.Expr, depth: int) -> Optional[List[Tuple[str, List[Leaf]]]]:
        if depth > 8:
            return None
        first = _arms(node)[0]
        if not isinstance(first, sqlglot_exp.Select):
            return None
        names = self._names(first, depth + 1)
        leaves = self.columns(node, depth + 1)
        return None if names is None or len(names) != len(leaves) else list(zip(names, leaves))

    def _names(self, select: sqlglot_exp.Expr, depth: int) -> Optional[List[str]]:
        """The output column names of a SELECT, with ``*`` expanded over its sources."""
        names: List[str] = []
        for item in select.expressions:
            if _is_star(_peeled(item)):
                provided = self._star_columns(select, _peeled(item), depth)
                if provided is None:
                    return None
                names.extend(name for name, _ in provided)
            else:
                names.append(item.alias_or_name.lower())
        return names

    def _star_columns(self, arm: sqlglot_exp.Expr, star: sqlglot_exp.Expr, depth: int) -> Optional[List[Tuple[str, List[Leaf]]]]:
        """The columns ``*`` (or ``t.*``) stands for. ``t.*`` is every column of ``t``. Bare ``*`` is every column of every
        source, except that a column a ``USING`` or a ``NATURAL`` join merges is listed once, at the first source that has it
        (the later sources omit it: ``selectExpander`` of SQLite), and behind a RIGHT or FULL JOIN its value is the COALESCE
        of the sources, which ``_merge_leaves`` says as it does for the column named by its bare name."""
        qualifier = star.table.lower() if isinstance(star, sqlglot_exp.Column) and star.table else None
        joins = arm.args.get("joins") or []
        sources = self._sources(arm)
        if qualifier is not None:
            wanted = [source for source in sources if source.alias_or_name.lower() == qualifier]
            provided = [self._source_columns(source, depth) for source in wanted]
            return None if any(p is None for p in provided) else [column for p in provided for column in p or []]
        every = [self._source_columns(source, depth) for source in sources]
        if any(columns is None for columns in every):
            return None
        provided_by = [columns or [] for columns in every]
        omitted = [self._omitted(index, joins, provided_by) for index in range(len(sources))]
        out: List[Tuple[str, List[Leaf]]] = []
        for index, columns in enumerate(provided_by):
            for name, leaves in columns:
                if name in omitted[index]:
                    continue
                partners = [
                    other for later in range(index + 1, len(sources)) if name in omitted[later]
                    for other_name, other in provided_by[later] if other_name == name
                ]
                out.append((name, self._merge_leaves(arm, [leaves, *partners])))
        return out

    @staticmethod
    def _omitted(index: int, joins: Sequence[sqlglot_exp.Expr], provided_by: List[List[Tuple[str, List[Leaf]]]]) -> FrozenSet[str]:
        """The names of the columns of source ``index`` that a bare ``*`` leaves out because the join of the source merges
        them into those of the sources before it: the names of its ``USING`` and, for a ``NATURAL`` join, every name an
        earlier source has. None for the first source."""
        if index == 0:
            return frozenset()
        join = joins[index - 1]
        names = {identifier.name.lower() for identifier in join.args.get("using") or []}
        if (join.args.get("method") or "").upper() == "NATURAL":
            names |= {name for earlier in provided_by[:index] for name, _ in earlier}
        return frozenset(names & {name for name, _ in provided_by[index]})

    @staticmethod
    def _merge_leaves(arm: sqlglot_exp.Expr, candidates: List[List[Leaf]]) -> List[Leaf]:
        """The leaves of a column that several sources have (a ``USING`` or ``NATURAL`` column) when ``candidates`` are the
        leaves of each source. It is the column of the first source that has it, except behind a RIGHT or FULL JOIN, where
        it is a COALESCE of them (SQLite 3.39 and later; the engine reports its type as that of the first on 3.54 and as none
        on 3.46): every source counts then. Measured against the live view with INTEGER and TEXT columns joined by USING in
        the four join kinds on 3.46.1 and 3.54.1 (a first-source-only reading diverged for FULL JOIN on 3.54.1)."""
        if len(candidates) > 1 and any(join.args.get("side") in ("RIGHT", "FULL") for join in arm.args.get("joins") or []):
            return [dataclasses.replace(leaf, merged=True) for leaves in candidates for leaf in leaves]
        return list(candidates[0])

    def _arm(self, arm: sqlglot_exp.Expr, depth: int) -> List[List[Leaf]]:
        if not isinstance(arm, sqlglot_exp.Select):
            return [[_OTHER]]
        row: List[List[Leaf]] = []
        for item in arm.expressions:
            node = _peeled(item)
            if _is_star(node):
                provided = self._star_columns(arm, node, depth)
                if provided is None:
                    return [[_OTHER]]
                row.extend(leaves for _, leaves in provided)
            else:
                row.append(self._item(arm, node, depth))
        return row

    def _item(self, arm: sqlglot_exp.Expr, node: sqlglot_exp.Expr, depth: int) -> List[Leaf]:
        if isinstance(node, sqlglot_exp.Neg):
            # a negative literal is a literal; the negation of anything else is an expression
            number = node.this
            if isinstance(number, sqlglot_exp.Literal) and not number.is_string and not _is_real_zero(number):
                return [Leaf("INT" if number.name.isdigit() else "REAL")]
            # (negative zero is not a literal a REAL column keeps: it stores -0.0 as the integer 0, which reads +0.0)
            return [Leaf("EXPR")]
        if isinstance(node, sqlglot_exp.Cast) and not isinstance(node, sqlglot_exp.TryCast):
            # SQLite gives the result of a CAST the affinity of the type name as it was written (``STRING``, which sqlglot
            # reads as TEXT, has none of the letters of a TEXT name and is NUMERIC): the same rule as for a declared type
            written = node.meta.get(WRITTEN_TYPE)
            target = node.args.get("to")
            spelled = written if written is not None else target.sql(dialect="sqlite") if target is not None else ""
            affinity = _sqlite_type_affinity(spelled)
            return [Leaf("CAST", affinity if affinity in ("INTEGER", "TEXT") else "")]
        if isinstance(node, sqlglot_exp.Null):
            return [Leaf("NULL")]
        if isinstance(node, sqlglot_exp.Literal):
            if node.is_string:
                return [Leaf("STRING")]
            return [Leaf("INT" if node.name.isdigit() else "REAL")]
        if isinstance(node, sqlglot_exp.DPipe):
            return [Leaf("STRING")]  # ``a || b`` is text (or NULL) whatever its operands are: a value as a string literal is
        if isinstance(node, sqlglot_exp.Subquery) and not node.args.get("alias"):
            # a scalar subquery has the affinity of its column
            inner = self.columns(node.this, depth + 1) if depth <= 8 else []
            return inner[0] if len(inner) == 1 else [_OTHER]
        if isinstance(node, sqlglot_exp.Column) and isinstance(node.this, sqlglot_exp.Star):
            return [_OTHER]
        if not isinstance(node, sqlglot_exp.Column):
            return [Leaf("EXPR")]
        wanted = node.name.lower()
        candidates: List[List[Leaf]] = []
        for source in self._sources(arm):
            if node.table and source.alias_or_name.lower() != node.table.lower():
                continue
            provided = self._source_columns(source, depth)
            if provided is None:
                return [_OTHER]
            found = [leaves for name, leaves in provided if name == wanted]
            if not found and wanted in _ROWID_NAMES and self._is_base_table(source):
                found = [[Leaf("BASE", "INTEGER")]]  # the implicit rowid of a table that has no column of that name
            candidates.extend(found)
        # An unqualified column that more than one source has can only be a ``USING`` (or ``NATURAL``) column
        if len(candidates) > 1:
            return self._merge_leaves(arm, candidates)
        return list(candidates[0]) if candidates else [_OTHER]


def output_leaves(select_sql: str, columns_of: ColumnsOf) -> Optional[List[List[Leaf]]]:
    """The leaves of each output column of ``select_sql``, or None when it cannot be parsed."""
    try:
        root = parse_sql_ast(select_sql, dialect=Dialect.SQLITE)
    except sqlglot.errors.SqlglotError:
        return None
    return _Tracer(root, columns_of).columns(root)


def comparable_class(klass: str, reports_blob: bool) -> str:
    """``klass`` as the engine reports it for comparison with another: before SQLite 3.44 a BLOB column and a column
    without a type are reported alike (no declared type), and ``result_storage`` decided from the source which is which."""
    return klass if reports_blob or klass != "BLOB" else "NONE"


def _stored_as(column: int, klass: str, leaves: Sequence[Leaf], reports_blob: bool) -> Tuple[Optional[Stored], str]:
    """How a column of affinity ``klass`` is stored (None and the reason when it cannot be). ``reports_blob``: whether
    the engine tells a column without affinity from a BLOB one (SQLite 3.44 on)."""
    if klass == "BLOB":
        return Stored.RAW, ""
    if klass == "NONE":
        if reports_blob:
            return Stored.STRIPPED, ""
        # SQLite before 3.44 reports no type for a column declared BLOB or without a type, as it does for an
        # expression, and the two differ (compared with a TEXT column a BLOB column is not converted and an expression
        # is). The column of a compound has the affinity of its first arm: the source of that arm says which it is.
        first = [leaf for leaf in leaves if leaf.first]
        if first and first[0].kind != "OTHER" and not any(leaf.kind == "OTHER" for leaf in leaves):
            return (Stored.RAW if first[0].kind == "BASE" and first[0].affinity == "BLOB" else Stored.STRIPPED), ""
        return None, (
            f"column {column + 1} has no type and this SQLite cannot tell a column without a declared type from an "
            f"expression, and the source of the first arm of the column is not known"
        )
    kinds = {leaf.kind for leaf in leaves}
    if any(
        leaf.merged and leaf.kind in ("BASE", "CAST") and leaf.affinity not in _MERGED_STABLE.get(klass, {klass})
        for leaf in leaves
    ):
        # the engine types the merged column as the first source's (SQLite 3.54; as none on 3.46) and converts no value
        # to it: a table column of that affinity would hold the other source's INTEGER 5 as the REAL 5.0, the view returns 5
        return None, (
            f"column {column + 1} merges columns of different affinities (USING or NATURAL behind a RIGHT or FULL JOIN: "
            f"{_describe(leaves)}) and no affinity converts what it returns"
        )
    if klass in ("REAL", "NUMERIC") and kinds <= {"CAST", "NULL"} and (reports_blob or len(leaves) == 1):
        return Stored.CAST, ""
    if klass in ("INTEGER", "TEXT") and len(leaves) == 1 and not (leaves[0].kind == "BASE" and leaves[0].affinity != klass):
        # one arm: an expression has one of these affinities only as a column, a CAST or a scalar subquery of one,
        # which return what a column of that affinity holds
        return Stored.DECLARED, ""
    # the pairs of _STABLE_BASE were found on SQLite 3.44 and later (a REAL column with an INTEGER arm differs on 3.37)
    stable = _STABLE_BASE.get(klass, frozenset()) if reports_blob else frozenset({klass})
    for leaf in leaves:
        if leaf.kind == "NULL" or (leaf.kind == "STRING" and klass == "TEXT") or (leaf.kind == "INT" and klass in ("INTEGER", "NUMERIC")):
            continue
        # a CAST to the affinity of the column returns what a column of that affinity holds
        if leaf.kind == "CAST" and leaf.affinity == klass:
            continue
        if leaf.kind == "REAL" and klass == "REAL":
            continue  # a REAL column keeps a number written with a point or an exponent as the REAL it is
        if leaf.kind == "BASE" and leaf.affinity in stable:
            continue
        return None, f"column {column + 1} has affinity {klass} but values that its table column would change ({_describe(leaves)})"
    return Stored.DECLARED, ""


def _describe(leaves: Sequence[Leaf]) -> str:
    return ", ".join(sorted({f"{leaf.kind} {leaf.affinity}".strip() for leaf in leaves}))


def _arm_affinity(leaf: Leaf) -> Optional[str]:
    """The affinity a filter pushed into the arm holding ``leaf`` compares by, ``NONE`` for what has none (a literal, an
    expression, a column of no type), ``?`` for a source this module cannot trace, None for a leaf that takes no part (a
    NULL, and a column that ``USING`` merges: that is not an arm of a compound)."""
    if leaf.kind == "NULL" or leaf.merged:
        return None
    if leaf.kind == "OTHER":
        return "?"
    if leaf.kind in ("BASE", "CAST") and leaf.affinity not in ("", "BLOB", "NONE"):
        return leaf.affinity
    return "NONE"


def disagreeing_columns(select_sql: str, classes: Sequence[str], columns_of: ColumnsOf) -> List[int]:
    """The columns (indexes) of ``select_sql`` whose arms compare by more than one affinity: columns or casts of different
    affinities, or a column next to a literal or an expression (which has none). SQLite answers a filter on such a column by
    the plan: pushed into the arms it compares by each arm's affinity, not pushed it compares by the one of the compound
    column (none, or the first arm's: ``i`` next to ``5`` is INTEGER)."""
    traced = output_leaves(select_sql, columns_of) if classes else []
    if not traced:
        return []
    return [
        j
        for j in range(min(len(classes), len(traced)))
        if len({a for a in map(_arm_affinity, traced[j]) if a is not None}) > 1
    ]


def result_storage(select_sql: str, classes: Sequence[str], columns_of: ColumnsOf, reports_blob: bool) -> Tuple[List[Stored], List[str]]:
    """``(storage, problems)`` of the output columns of ``select_sql`` whose affinity classes (``sqlite_result_affinity``
    of the declared types the engine reports) are ``classes``: how each is stored (``Stored``), and why the ones that
    cannot be are not. The first is meaningless for a column that has a problem."""
    needs_trace = any(c != "BLOB" for c in classes)
    traced = output_leaves(select_sql, columns_of) if needs_trace else []
    if traced is None:
        return [Stored.RAW] * len(classes), ["the definition cannot be parsed"]
    storage: List[Stored] = []
    problems: List[str] = []
    for j, klass in enumerate(classes):
        leaves = traced[j] if j < len(traced) else [_OTHER]
        how, why = _stored_as(j, klass, leaves, reports_blob)
        storage.append(how or Stored.RAW)
        if how is None:
            problems.append(why)
    return storage, problems
