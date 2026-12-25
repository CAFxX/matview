"""SQLite-specific codegen helpers."""

from __future__ import annotations

import re
import sqlite3
import warnings
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from .._host import MixinHost
from ..aggregate_semantics import BaseTableInfo, ungrouped_columns
from ..engines import (
    Dialect,
    UnsupportedMaterializedViewError,
    _sqlglot_dialect,
    ascii_fold,
)
from ..logical_ir import SelectItem
from ..sqlite_affinity import Stored, disagreeing_columns, result_storage, sqlite_result_affinity
from ..sqlite_trigger_affinity import CarriedColumn, original_affinity
from ..sql_frontend import (
    _fresh_internal_prefix,
    _sqlite_column_affinity,
    _sqlite_type_affinity,
    _tokenize_sql,
    parse_sql_ast,
)
from .mysql import guard_mariadb_in_subqueries


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scratch_table_ddl(table: Any) -> str:
    """CREATE TABLE of an empty stand-in for ``table`` (columns, declared types, primary key, rowid-ness)."""
    columns = [
        f"{_quote_identifier(c.name)} {c.data_type}" + (" PRIMARY KEY" if c.is_rowid_alias else "")
        for c in table.columns.values()
    ]
    key = [] if any(c.is_rowid_alias for c in table.columns.values()) or not table.pk_columns else [
        "PRIMARY KEY (" + ", ".join(_quote_identifier(c) for c in table.pk_columns) + ")"
    ]
    return f"CREATE TABLE {_quote_identifier(table.name)} ({', '.join(columns + key)})" + (
        " WITHOUT ROWID" if table.without_rowid else ""
    )


# The declared type that gives a column each affinity. INT, not INTEGER: a single-column PRIMARY KEY declared exactly
# INTEGER becomes the rowid alias, which holds nothing but integers and turns a NULL into a fresh rowid.
_AFFINITY_DECLARED_TYPE = {"INTEGER": "INT", "TEXT": "TEXT", "REAL": "REAL", "NUMERIC": "NUMERIC", "BLOB": "BLOB"}
# The STRICT type of a stored column whose affinity is the key (see _sqlite_sources_are_strict).
_STRICT_RESULT_TYPES = {"INTEGER": "INTEGER", "TEXT": "TEXT", "REAL": "REAL"}
# The first word of a column definition is its name; a table constraint starts with a keyword.
_NAME_TOKENS = frozenset({SQLGlotTokenType.IDENTIFIER, SQLGlotTokenType.VAR})
# Tokens that end the declared type in a column definition.
_TYPE_ENDING_TOKENS = frozenset({
    SQLGlotTokenType.NOT, SQLGlotTokenType.NULL, SQLGlotTokenType.DEFAULT, SQLGlotTokenType.PRIMARY_KEY,
    SQLGlotTokenType.COLLATE, SQLGlotTokenType.REFERENCES, SQLGlotTokenType.UNIQUE,
    SQLGlotTokenType.CONSTRAINT, SQLGlotTokenType.ALIAS,
})


def _ends_declared_type(token: Any) -> bool:
    return token.token_type in _TYPE_ENDING_TOKENS or (
        token.token_type == SQLGlotTokenType.VAR and token.text.upper() in ("GENERATED", "CHECK")
    )


def _quote_collation(name: str) -> str:
    return _quote_identifier(name)


class SQLiteDialectMixin(MixinHost):
    def _sqlite_base_column_affinities(self, table: str) -> Optional[Dict[str, str]]:
        """``{lower-case column: affinity}`` of the base table ``table``, in column order, or None when it is not one."""
        schema = self._schemas_lower.get(table.lower())
        if schema is None:
            return None
        return {name.lower(): _sqlite_column_affinity(col.data_type, schema.strict) for name, col in schema.columns.items()}

    def _sqlite_disagreeing_columns(self) -> List[str]:
        """The output columns of the view that are a compound whose arms compare by different affinities."""
        bound = self.view.sqlite_result_columns
        if not bound:
            return []
        classes = [sqlite_result_affinity(declared) for _, declared, _ in bound]
        indexes = disagreeing_columns(self.view.raw_select_sql, classes, self._sqlite_base_column_affinities)
        return [bound[j][0] for j in indexes]

    def _sqlite_result_columns_by_name(self) -> Dict[str, Tuple[str, str, Stored]]:
        """``{lower-case output column: (affinity, collation, how it is stored)}`` of the original view's columns as the
        engine bound them (empty offline without a connection). A column of the materialized view that a user reads
        must have exactly the affinity and the collation: the first decides how a comparison converts its operand and
        the second which values are equal. A column that cannot be stored under them is refused."""
        bound = self.view.sqlite_result_columns
        if not bound:
            return {}
        classes = [sqlite_result_affinity(declared) for _, declared, _ in bound]
        reports_blob = self.engine_version is None or self.engine_version.at_least((3, 44))
        storage, problems = result_storage(self.view.raw_select_sql, classes, self._sqlite_base_column_affinities, reports_blob)
        if problems:
            raise UnsupportedMaterializedViewError(
                f"View {self.view.view_name!r}: a table column cannot hold what the view returns under the affinity "
                f"of the view's column ({'; '.join(problems)}), and a filter on the materialized view would select "
                f"other rows than the same filter on the view. Remedy: read a column of a base table, or "
                f"CAST(<expression> AS REAL|NUMERIC) as the only thing the column is, or give the arms of a compound "
                f"select columns of the same affinity (CAST them), or drop the affinity with a unary plus, for "
                f"example +<expression>, or for a USING or NATURAL column behind a RIGHT or FULL JOIN write the "
                f"COALESCE of the joined columns (an expression has no affinity) and the join with ON."
            )
        # The i-th select item is the i-th column of the view, whatever the engine calls an unaliased expression; a
        # definition with a ``*`` is keyed by the engine's names, which the expanded columns take.
        aliases = [item.alias.lower() for item in self.view.select_items]
        names = aliases if len(aliases) == len(bound) else [name for name, _, _ in bound]
        out: Dict[str, Tuple[str, str, Stored]] = {}
        for name, klass, (_, _, collation), how in zip(names, classes, bound, storage):
            out.setdefault(name, (klass, collation.upper(), how))
        return out

    def _sqlite_read_as(self, column: str, stored: str) -> Optional[str]:
        """How the reader view reads the stored output column ``column`` (``stored`` is how the caller spells it) when
        that is not as it is stored: ``STRIPPED`` ones behind a unary plus (a table column always has an affinity, an
        expression none: ``COUNT(*)``, ``TOTAL(x)``) and ``CAST`` ones through ``CAST(c AS REAL|NUMERIC)``, which gives
        them the affinity and returns what the cast returned. None for a column read as stored."""
        expected = self._sqlite_result_columns_by_name().get(column.lower())
        if expected is None:
            return None
        klass, _, how = expected
        if how == Stored.STRIPPED:
            return f"+{stored}"
        if how == Stored.CAST:
            return f"CAST({stored} AS {klass})"
        return None

    def _sqlite_join_columns(self, join: Any) -> Dict[str, Tuple[str, str]]:
        """``{column: (affinity, collation)}`` of the table of ``join`` as its declaration says."""
        schema = self._schemas_lower.get(join.table_name.lower())
        if schema is None:
            return {}
        return {
            name.lower(): (_sqlite_column_affinity(col.data_type, schema.strict), (col.effective_collation or "BINARY").upper())
            for name, col in schema.columns.items()
        }

    def _sqlite_exact_alias_comparisons(self, expr: str, target_alias: str, rec_prefix: str, condition: bool = False) -> str:
        """``expr`` of a join, in which the columns of the alias ``target_alias`` were replaced by the trigger row
        ``rec_prefix``, with its comparisons rewritten to compare as the original's do: the row has no affinity and
        the columns of the other tables have their own. ``condition``: only whether ``expr`` is true is used."""
        tables = {join.alias.lower(): self._sqlite_join_columns(join) for join in self.view.joins}
        tables[rec_prefix.lower()] = tables.get(target_alias.lower(), {})
        return self._sqlite_exact_qualified_comparisons(
            expr, tables, {rec_prefix.lower()}, condition, row_name=target_alias
        )

    def _sqlite_exact_probe_comparisons(
        self, expr: str, alias_by_idx: Dict[int, str], row_indexes: Set[int], condition: bool = False
    ) -> str:
        """``expr`` (an ON condition of the join graph of a group probe, whose tables are named by ``alias_by_idx``)
        with its comparisons rewritten to compare as the original's do, where the tables of ``row_indexes`` are the
        trigger row as a derived table, which has no TEXT affinity (``u.w = 5`` is false for a TEXT ``w`` holding '5')."""
        tables = {alias.lower(): self._sqlite_join_columns(self.view.joins[idx]) for idx, alias in alias_by_idx.items()}
        return self._sqlite_exact_qualified_comparisons(
            expr, tables, {alias_by_idx[idx].lower() for idx in row_indexes}, condition
        )

    def _sqlite_exact_qualified_comparisons(
        self,
        expr: str,
        tables: Dict[str, Dict[str, Tuple[str, str]]],
        rows: Set[str],
        condition: bool = False,
        row_name: Optional[str] = None,
    ) -> str:
        """``expr`` with its comparisons rewritten to compare as the original's do (``sqlite_trigger_affinity``).
        ``tables`` has the columns of every table by the qualifier ``expr`` names it with; the columns of the
        qualifiers in ``rows`` are those of a trigger row, which has no affinity. ``row_name`` is the name the user wrote
        the table of a trigger row (``NEW``, ``OLD``) with."""

        def carried(column: sqlglot_exp.Column) -> Optional[CarriedColumn]:
            name = column.name.lower()
            qualifier = column.table.lower()
            found = tables.get(qualifier, {}).get(name)
            if found is None and self._is_implicit_sqlite_rowid(name) and qualifier in tables:
                found = ("INTEGER", "BINARY")
            if found is None:
                return None
            return CarriedColumn(found[0], "NONE" if qualifier in rows else found[0], found[1])

        return self._exact_comparisons_or_refusal(expr, carried, "a column of a joined table", condition, row_name)

    def _sqlite_exact_reader_filter(self, filter_sql: str) -> str:
        """The filter the reader view applies to the store (a HAVING over the store's columns) with its comparisons
        rewritten to compare as the original's HAVING does (``sqlite_trigger_affinity``). The store's column has the
        affinity of the original's for a column stored as declared, none for one stored to be read through a cast and
        its declared type's for an aggregate, where the original's has none: ``HAVING COUNT(*) > '1'`` must stay
        false for any count."""
        outputs = self._sqlite_result_columns_by_name()
        hidden_keys = {self._group_col_alias(g).lower(): g for g in self._effective_group_by_exprs}

        def key_column(group_expr: str) -> CarriedColumn:
            found = self._lookup_column(group_expr)
            if found is None:  # an expression: the affinity it has in the original is that of a CAST, else none
                return CarriedColumn(original_affinity(group_expr), "STORED", None)
            table, c_def = found
            strict = table.strict
            return CarriedColumn(
                _sqlite_column_affinity(c_def.data_type, strict), "STORED", (c_def.effective_collation or "BINARY").upper()
            )

        def carried(column: sqlglot_exp.Column) -> Optional[CarriedColumn]:
            if column.table:  # the store's columns are named bare in the filter: this is a column of a subquery's table
                return None
            name = column.name.lower()
            output = outputs.get(name)
            if output is not None:
                klass, collation, how = output
                if how in (Stored.DECLARED, Stored.RAW):
                    return CarriedColumn(klass, klass, collation)
                if how == Stored.CAST:
                    return CarriedColumn(klass, "NONE", collation)
                return CarriedColumn("NONE", "STORED", None)  # an expression: no collation of its own
            # a group key the view does not output, or any column offline; else an aggregate's own column, whose
            # original has no affinity
            return key_column(hidden_keys[name]) if name in hidden_keys else CarriedColumn("NONE", "STORED", None)

        return self._exact_comparisons_or_refusal(filter_sql, carried, "a stored column")

    def _sqlite_declare_result_columns(self, col_defs_sql: List[str]) -> List[str]:
        """``col_defs_sql`` of the backing table with every stored output column declared as ``Stored`` says: with the
        affinity of the same column of the original view (``DECLARED``), without any (``RAW``, ``CAST``) or as it is
        (``STRIPPED``: an expression, which no table column can be declared like; the reader strips the affinity of
        what it reads). Each carries the view's collation."""
        wanted = self._sqlite_result_columns_by_name()
        strict_sources = self._sqlite_sources_are_strict()
        strict_types: Dict[str, str] = {}
        out: List[str] = []
        for line in col_defs_sql:
            tokens = _tokenize_sql(line, read="sqlite", commands=False)
            name = tokens[0].text.lower() if tokens and tokens[0].token_type in _NAME_TOKENS else None
            if name not in wanted:
                out.append(line)
                continue
            affinity, collation, how = wanted[name]
            end = next((i for i, t in enumerate(tokens[1:], 1) if _ends_declared_type(t)), len(tokens))
            type_tokens = tokens[1:end]
            declared = [t.text.upper() for t in type_tokens]
            current = _sqlite_type_affinity(" ".join(declared))
            head = line[: type_tokens[0].start] if type_tokens else line.rstrip() + " "
            tail = line[type_tokens[-1].end + 1 :] if type_tokens else ""
            declaration = line[type_tokens[0].start : type_tokens[-1].end + 1] if type_tokens else ""
            if how in (Stored.RAW, Stored.CAST):
                declaration = _AFFINITY_DECLARED_TYPE["BLOB"]
            elif how == Stored.DECLARED and current != affinity:
                declaration, current = _AFFINITY_DECLARED_TYPE[affinity], affinity
            if how == Stored.DECLARED and strict_sources and current in _STRICT_RESULT_TYPES:
                # the canonical declaration (VARCHAR, DOUBLE, BIGINT have these affinities too) is what STRICT maps
                declaration = _AFFINITY_DECLARED_TYPE[current]
                strict_types[name] = _STRICT_RESULT_TYPES[current]
            if collation != "BINARY" and not any(t.token_type == SQLGlotTokenType.COLLATE for t in tokens):
                declaration += f" COLLATE {_quote_collation(collation)}"
            out.append(f"{head}{declaration}{tail}")
        self._sqlite_strict_result_types = strict_types
        return out

    def _sqlite_sources_are_strict(self) -> bool:
        """Whether every table the view reads is STRICT, so that a column of the view with an INTEGER, TEXT or REAL
        affinity holds nothing but that type and NULL (a column, a CAST or a compound of them), which a STRICT
        stored column of that type accepts: a write that is legal on the base tables never fails in a trigger.
        Over any other table a column of that affinity can hold any storage class (a TEXT value in an INTEGER
        column) and the stored table is not STRICT."""
        if self.view.referenced_plain_views or not self.view.referenced_tables:
            return False
        schemas = (self._schemas_lower.get(name.lower()) for name in self.view.referenced_tables)
        return all(schema is not None and schema.strict for schema in schemas)

    def _sqlite_reader_projection(self, user_columns: Sequence[str], projection: List[str], stored_as: Callable[[str], str]) -> List[str]:
        """``projection`` of the reader view with the stored output columns that need it read as their original
        column is (``_sqlite_read_as``). ``stored_as(name)`` is how the projection spells the stored column ``name``."""
        out = list(projection)
        for i, name in enumerate(user_columns):
            if i >= len(out):
                continue
            if out[i] != stored_as(name):
                out[i] = self._sqlite_collate_projection(name, out[i])
                continue
            read_as = self._sqlite_read_as(name, out[i])
            if read_as is not None:
                out[i] = f"{read_as} AS {self._q(name)}"
        return out

    def _sqlite_collate_projection(self, column: str, item: str) -> str:
        """The reader's select ``item`` for the output column ``column`` when it is not the stored column itself (an
        expression of stored ones: the raised sum of an integer SUM) with the collation of the view's column named: an
        expression has none of its own, where the original's has the one of a COLLATE inside it
        (``SUM(i COLLATE NOCASE = 5)``)."""
        expected = self._sqlite_result_columns_by_name().get(column.lower())
        if expected is None or expected[1] == "BINARY":
            return item
        node = parse_sql_ast(f"SELECT {item}", dialect=Dialect.SQLITE).expressions[0]
        value = node.this if isinstance(node, sqlglot_exp.Alias) else node
        collated = sqlglot_exp.Collate(
            this=sqlglot_exp.Paren(this=value.copy()),
            expression=sqlglot_exp.Identifier(this=expected[1], quoted=True),
        )
        return sqlglot_exp.Alias(this=collated, alias=sqlglot_exp.to_identifier(column, quoted=True)).sql(dialect="sqlite")

    def _refuse_sqlite_double_quoted_strings(self) -> None:
        """SQLite reads a double-quoted word that names no column as a string literal (`WHERE g = "a"`); the
        parser reads a column, so the maintenance SQL would fail on every write with "no such column". A
        double-quoted word that names no column of the tables read, no alias and no implicit rowid is such a
        literal: refused, with the single-quoted spelling as the remedy. Names match as SQLite matches them,
        folding ASCII case only (`"é"` does not name a column `É`). When a source is not in the schema
        (a table function, a plain view) the columns are unknown and nothing is refused here."""
        if self.dialect != Dialect.SQLITE or not self.raw_view.raw_select_sql:
            return
        try:
            root = parse_sql_ast(self.raw_view.raw_select_sql, dialect=Dialect.SQLITE)
        except (sqlglot.errors.SqlglotError, UnsupportedMaterializedViewError):
            return  # Unparseable here: compilation reports it.
        cte_names = {ascii_fold(cte.alias) for cte in root.find_all(sqlglot_exp.CTE)}
        named = {"rowid", "oid", "_rowid_"}
        for table in root.find_all(sqlglot_exp.Table):
            if ascii_fold(table.name) in cte_names:
                continue
            read = self._schemas_lower.get(table.name.lower())
            if read is None:
                return
            named.update(ascii_fold(column) for column in read.columns)
        named.update(ascii_fold(alias.alias) for alias in root.find_all(sqlglot_exp.Alias))
        named.update(
            ascii_fold(column.name) for table_alias in root.find_all(sqlglot_exp.TableAlias) for column in table_alias.columns
        )
        for column in root.find_all(sqlglot_exp.Column):
            word = column.this
            if isinstance(word, sqlglot_exp.Identifier) and word.args.get("quoted") and ascii_fold(word.name) not in named:
                literal = "'" + word.name.replace("'", "''") + "'"
                raise UnsupportedMaterializedViewError(
                    f"View '{self.logical_view_name}': \"{word.name}\" names no column of the tables it reads, so "
                    f"SQLite reads it as the string literal {literal}, but matview would maintain it as a "
                    f"column and fail on every write. Write the string literal with single quotes: {literal}."
                )

    def _sqlite_ungrouped_columns(self, root: sqlglot_exp.Expr) -> List[sqlglot_exp.Column]:
        """The columns of ``root`` that a grouped SELECT reads outside every aggregate and GROUP BY key."""

        def base_table(table: sqlglot_exp.Table) -> Optional[BaseTableInfo]:
            schema = self._schemas_lower.get(table.name.lower()) if not table.args.get("db") else None
            if schema is None:
                return None
            columns = {name.lower(): col for name, col in schema.columns.items()}

            pk = tuple(c.lower() for c in schema.effective_pk_columns())

            def identifies(key: Sequence[str]) -> bool:
                # A key identifies one row when it admits no NULL (SQLite lets a UNIQUE or PRIMARY KEY hold many
                # NULLs; only the PRIMARY KEY columns of a WITHOUT ROWID table are NOT NULL by themselves).
                return bool(key) and all(
                    c in columns and (columns[c].not_null or columns[c].is_rowid_alias or (schema.without_rowid and c in pk))
                    for c in key
                )

            keys = [pk]
            # A non-partial UNIQUE index on plain columns (an expression or COLLATE entry is not a column name).
            keys += [
                tuple(c.lower() for c in index.columns)
                for index in schema.indexes if index.unique and not index.where_clause
            ]
            rowid = next((n for n, c in columns.items() if c.is_rowid_alias), None)
            return BaseTableInfo(frozenset(columns), tuple(k for k in dict.fromkeys(keys) if identifies(k)), rowid)

        scalars = {name for name, _ in self.view.native_scalar_types}
        return ungrouped_columns(
            root,
            self._native_aggregate_names(),
            _sqlglot_dialect(self.dialect),
            base_table,
            lambda call: f"{str(call.name).upper()}/{len(call.expressions)}" in scalars,
        )

    def _refuse_sqlite_unnamed_star_columns(self) -> None:
        """Refuse a ``*`` over a join whose stored columns cannot be named.

        The stored table takes the column names of the base tables a ``*`` reads. A qualified ``a.*`` next to
        other sources, a source that is not a base table (a subquery, a CTE, a function), or two tables that
        share a column name (SQLite names the second ``id:1``) leave the stored table with fewer columns than
        the query returns, and the first write fails with a raw ``N values for M columns``."""
        if self.dialect != Dialect.SQLITE:
            return
        try:
            root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return
        if not isinstance(root, sqlglot_exp.Select) or not root.args.get("joins") or root.args.get("from_") is None:
            return  # one source keeps its expansion (a set operation takes the names of its first arm)
        stars = [
            p for p in root.expressions
            if isinstance(p, sqlglot_exp.Star) or (isinstance(p, sqlglot_exp.Column) and isinstance(p.this, sqlglot_exp.Star))
        ]
        if not stars:
            return
        # SQLite folds ASCII case only. A CTE of the name anywhere in the statement makes the source count as a
        # CTE: only ever a refusal, never a registration.
        ctes = {ascii_fold(c.alias) for c in root.find_all(sqlglot_exp.CTE) if c.alias}
        by_name = {ascii_fold(k): ts for k, ts in self.schemas.items()}
        sources = [root.args["from_"].this, *(j.this for j in root.args["joins"])]
        schemas = [
            by_name.get(ascii_fold(s.name))
            if isinstance(s, sqlglot_exp.Table) and ascii_fold(s.name) not in ctes
            and (not s.args.get("db") or ascii_fold(s.args["db"].name) == "main") else None
            for s in sources
        ]
        why: Optional[str] = None
        if any(isinstance(s, sqlglot_exp.Column) for s in stars):
            why = f"{stars[0].sql(dialect='sqlite')} is read next to other sources"
        elif any(ts is None for ts in schemas):
            why = "a source it reads is not a base table (a subquery, CTE or function)"
        else:
            counts: Dict[str, int] = {}
            for position, ts in enumerate(schemas):
                assert ts is not None
                # `*` lists a column named by USING (or shared by a NATURAL join) once: it is not a collision.
                collapsed: Set[str] = set()
                if position:
                    join = root.args["joins"][position - 1]
                    if join.args.get("using"):
                        collapsed = {ascii_fold(u.name) for u in join.args["using"]}
                    elif str(join.args.get("method") or "").upper() == "NATURAL":
                        collapsed = set(counts)
                for name in {ascii_fold(c) for c in ts.columns} - collapsed:
                    counts[name] = counts.get(name, 0) + 1
            shared = sorted(n for n, k in counts.items() if k > 1)
            if shared:
                why = f"the tables it joins share the column name(s) {', '.join(shared)}"
        if why is None:
            return
        raise UnsupportedMaterializedViewError(
            f"View '{self.logical_view_name}': `SELECT *` over a join cannot be stored, because {why}, so the "
            f"stored columns cannot be named like the query's. Remedy: list the output columns, each with a "
            f"distinct name (for example `SELECT a.id AS a_id, b.id AS b_id, ...`)."
        )

    def _refuse_sqlite_ungrouped_columns(self) -> None:
        """Refuse a grouped SELECT that reads a column outside every aggregate and every GROUP BY key.

        SQLite accepts it and returns the column of an arbitrary row of the group (`SELECT g, a + b ... GROUP BY g`,
        `sum(v) + a`, `HAVING a > 1`): the live value depends on the plan's row order, which an index or
        ANALYZE changes with no write, and a maintained copy keeps the row it saw first (measured: count(*)
        with `a + b` read 3 where the live view read 15 after one INSERT). No strategy keeps the view equal
        to every read of the live view, so it is refused; no limitation code lifts it. A column of a table
        whose whole primary key is a GROUP BY key is determined and stays supported."""
        if self.dialect != Dialect.SQLITE:
            return
        from ..diagnostics import (
            SQLITE_UNGROUPED_COLUMN_REFUSED, DiagnosedRefusal, Diagnostic, DiagnosticSeverity, Strategy,
        )

        sql = self._remedy_select_sql()
        try:
            root = parse_sql_ast(sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return
        offending = self._sqlite_ungrouped_columns(root)
        if not offending:
            return
        names = tuple(dict.fromkeys(c.sql(dialect="sqlite") for c in offending))
        message = (
            f"View '{self.logical_view_name}' refused: column(s) {', '.join(names)} read outside every aggregate and "
            f"every GROUP BY key of a grouped SELECT. SQLite accepts that and returns the column of an arbitrary row of "
            f"the group, so the live view's result depends on the order its plan reads the rows (an index or "
            f"ANALYZE changes it with no write) and no maintenance strategy can keep the view equal to every "
            f"read of the live view (a column the GROUP BY key determines but that is read bare next to an aggregate "
            f"in a join is not kept up to date either). ignore_limitations does not lift this refusal."
        )
        remedies: List[Dict[str, str]] = []
        if self._remedy_text_is_the_definition():
            view_sql = self._sqlite_ungrouped_rewrite(sql)
            if view_sql is not None and self._sqlite_remedy_registers(view_sql):
                remedies.append({
                    "kind": "rewrite", "target": ", ".join(names),
                    "replacement": ", ".join(f"MAX({n})" for n in names),
                    "note": "the largest value of the group instead of the value of an arbitrary row: "
                            "deterministic, and it is your choice",
                    "view_sql": view_sql,
                })
        diag = Diagnostic(
            code=SQLITE_UNGROUPED_COLUMN_REFUSED, severity=DiagnosticSeverity.WARNING,
            view=self.logical_view_name, strategy=Strategy.REFUSED, columns=(), expressions=names, message=message,
            details={"dialect": self.dialect.value}, remedies=tuple(remedies),
        )
        raise DiagnosedRefusal(diag)

    @staticmethod
    def _inside_plain_aggregate(col: sqlglot_exp.Column) -> bool:
        """Whether ``col`` sits in the arguments of an aggregate that is not a windowed call."""
        node: Optional[sqlglot_exp.Expr] = col.parent
        while node is not None and not isinstance(node, sqlglot_exp.Select):
            head = node.parent if isinstance(node.parent, sqlglot_exp.Filter) and node.parent.this is node else node
            if isinstance(node, sqlglot_exp.AggFunc) and not isinstance(head.parent, sqlglot_exp.Window):
                return True
            node = node.parent
        return False

    def _sqlite_remedy_registers(self, view_sql: str) -> bool:
        """Whether ``view_sql`` registers under the default settings and then works, by a dry run on an empty
        scratch database that has this schema's tables: compile it, create what the plan would, populate, read the
        view and fire every maintenance trigger once (an error in a trigger body surfaces only when it runs). A
        rewrite that fails anywhere (invalid SQL, another refusal, an unreadable view, a function the scratch
        database lacks) is not offered: the refusal stands and says so."""
        from ..manager import MaterializedViewManager, generate_materialized_view  # it imports this module

        if self.raw_view.nondeterministic_calls:
            # The engine reported a call as not deterministic (NONDETERMINISTIC_EXPR): the rewrite keeps every call,
            # and the scratch compile below has no function list to see it, so it would be refused the same way.
            return False

        schemas = {s.name: s for s in self._schemas_lower.values()}
        scratch = sqlite3.connect(":memory:")
        MaterializedViewManager.configure_sqlite_connection(scratch)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                plan = generate_materialized_view(
                    schemas, f"CREATE VIEW {self.logical_view_name} AS {view_sql};", dialect=self.dialect,
                    engine_version=self.engine_version, object_prefix=self.object_prefix or "__matview_",
                )
            for table in schemas.values():
                scratch.execute(_scratch_table_ddl(table))
            scratch.execute("EXPLAIN " + view_sql)
            for ddl in (
                plan.backing_table_ddl, *plan.auxiliary_table_ddls, *plan.index_ddls, *plan.trigger_ddls,
                *([plan.reader_view_ddl] if plan.reader_view_ddl else []), *plan.readonly_trigger_ddls,
                *plan.initial_populate_sqls,
            ):
                scratch.execute(ddl)
            scratch.execute(f'SELECT * FROM "{plan.view_name}"').fetchall()
            for table in schemas.values():
                quoted = _quote_identifier(table.name)
                scratch.execute(f"INSERT INTO {quoted} VALUES ({', '.join('0' for _ in table.columns)})")
                scratch.execute(f"UPDATE {quoted} SET {_quote_identifier(next(iter(table.columns)))} = 1")
                scratch.execute(f"DELETE FROM {quoted}")
            scratch.execute(f'SELECT * FROM "{plan.view_name}"').fetchall()
            return True
        except Exception:  # any failure means the rewrite is not a verified remedy
            return False
        finally:
            scratch.close()

    def _sqlite_ungrouped_rewrite(self, sql: str) -> Optional[str]:
        """``sql`` with every ungrouped column wrapped in MAX(...); None when the text does not parse or the
        rewrite still has an ungrouped column."""
        try:
            root = parse_sql_ast(sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        columns = self._sqlite_ungrouped_columns(root)
        if any(self._inside_plain_aggregate(col) for col in columns):
            return None  # MAX inside another aggregate is invalid SQL: no rewrite is offered
        for col in columns:
            col.replace(sqlglot_exp.Max(this=col.copy()))
        rewritten = root.sql(dialect="sqlite")
        return None if self._sqlite_ungrouped_columns(parse_sql_ast(rewritten, dialect=self.dialect)) else rewritten

    def _enforce_nonstandard_statistics_refusal(self) -> None:
        """Refuse VAR_POP/VAR_SAMP/STDDEV_POP/STDDEV_SAMP when the connection
        defines that function and its results differ from the exact definition.

        SQLite has no built-in statistical aggregates, so such a function was
        supplied by the connection (sqlean's `stats` extension, a loaded
        extension, an application-defined function) and is what the original
        view would call. matview maintains the exact definition (a sample
        statistic of one value is NULL, a population one is 0; correctly
        accumulated), which that function does not reproduce (probed
        behaviourally, see probe_sqlite_nonstandard_statistics), so the
        materialized view could not equal the view. Not bypassable by
        ignore_limitations or any accept_limitations code (no relaxed guarantee
        covers it), so it runs before the default floating-point refusal.
        """
        flagged = self.engine_version.sqlite_nonstandard_statistics
        unprobed = self.engine_version.sqlite_statistics_unprobed
        if self.dialect != Dialect.SQLITE or not (flagged or unprobed):
            return
        from ..engines import SQLITE_STATISTICAL_FUNCTIONS, UnsupportedMaterializedViewError

        try:
            root = sqlglot.parse_one(self.raw_view.raw_select_sql, read="sqlite")
        except sqlglot.errors.SqlglotError:
            return
        canonical = {
            sqlglot_exp.Variance: "var_samp", sqlglot_exp.VariancePop: "var_pop",
            sqlglot_exp.StddevPop: "stddev_pop", sqlglot_exp.StddevSamp: "stddev_samp",
        }
        used: Set[str] = set()
        for node in root.walk():
            name = canonical.get(type(node))
            if name is None and isinstance(node, sqlglot_exp.Anonymous):
                name = node.name.lower()
            if name is not None and name in (flagged if flagged else SQLITE_STATISTICAL_FUNCTIONS):
                used.add(name)
        if not used:
            return
        # The user's own spelling and arguments, from the source text.
        source = self.raw_view.raw_select_sql
        calls: List[str] = []
        for m in re.finditer(r"\b(%s)\s*\(" % "|".join(sorted(used)), source, flags=re.IGNORECASE):
            depth, end = 1, m.end()
            while end < len(source) and depth:
                depth += {"(": 1, ")": -1}.get(source[end], 0)
                end += 1
            calls.append(source[m.start():end])
        shown = ", ".join(dict.fromkeys(calls)) or ", ".join(sorted(used))
        if not flagged:
            raise UnsupportedMaterializedViewError(
                f"View '{self.logical_view_name}' uses {shown}, but the connection could not be probed "
                "(no usable cursor, e.g. another thread, or a stub), so it is unknown whether its "
                "VAR_*/STDDEV_* functions (SQLite has none built in: sqlean's stats extension, a loaded "
                "extension or an application-defined function) match the exact definition matview "
                "maintains. Register the view from a usable connection of the thread that owns it."
            )
        raise UnsupportedMaterializedViewError(
            f"View '{self.logical_view_name}' uses {shown}, but this SQLite connection defines "
            f"{', '.join(sorted(used))} (SQLite has none built in: sqlean's stats extension, a loaded "
            "extension or an application-defined function) with results that differ from the exact "
            "definition matview maintains (probed on known values: e.g. another rounding, or another "
            "result for one value or none), so the materialized view could not equal the original view. "
            "No limitation code and not ignore_limitations lifts this refusal. Use the connection's own "
            "differently named functions (sqlean: stats_var_pop, stats_var_samp, stats_stddev_pop, "
            "stats_stddev_samp; floating-point accumulators like SUM over floats, so they need "
            "accept_limitations=['FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED'] and are then maintained by a full "
            "refresh of the original query, and every connection that writes the base tables must define "
            "them), or a connection that does not define "
            f"{', '.join(sorted(used))}, on which matview computes the aggregate itself (floating point, "
            "so it needs accept_limitations=['FLOAT_PLAN_DEPENDENT_REFRESH_ALLOWED'] or "
            "['FLOAT_REASSOCIATION_ALLOWED'])."
        )

    def _sqlite_m2_agg_sql(
        self,
        item: SelectItem,
        eff_override: Optional[str] = None,
    ) -> str:
        """
        Computes Welford's centered sum of squared deviations `M2 = SUM((x - mean)^2)`
        in SQLite using an anchor-shifted two-pass identity `SUM((x - K)^2) - SUM(x - K)^2 / N`
        so that large offsets (e.g. `1e9 + delta` or `1e12 + delta`) cancel before squaring.
        """
        eff = eff_override if eff_override is not None else self._effective_agg_value_expr(item, record_prefix=None)
        anchor_k = "0.0"
        mode = getattr(self, "_alg_mode", "single")
        if mode in ("single", "distinct") and self.view.base_table:
            k_eff = self._effective_agg_value_expr(item, record_prefix="__mv_k")
            outer_t = self._q(self.view.base_table)
            base_alias = (
                self.view.joins[0].alias
                if len(self.view.joins) == 1
                and self.view.joins[0].alias
                and self.view.joins[0].alias.lower() != self.view.base_table.lower()
                else None
            )
            outer_ref = self._q(base_alias) if base_alias else outer_t
            k_conds = [f"({k_eff}) IS NOT NULL"]
            for g_expr in getattr(self, "_effective_group_by_exprs", ()):
                k_g = self._rewrite_expr_for_record(g_expr, "__mv_k")
                o_g = self._rewrite_expr_for_record(g_expr, outer_ref)
                k_conds.append(f"(({k_g}) IS ({o_g}))")
            anchor_k = (
                f"COALESCE((SELECT 1.0 * ({k_eff}) FROM {outer_t} AS __mv_k "
                f"WHERE {' AND '.join(k_conds)} LIMIT 1), 0.0)"
            )
        elif mode == "join" and self.view.joins:
            for j in self.view.joins:
                if re.search(rf"\b{re.escape(j.alias)}\.", eff, flags=re.IGNORECASE):
                    k_eff = re.sub(
                        rf"\b{re.escape(j.alias)}\.",
                        "__mv_k.",
                        eff,
                        flags=re.IGNORECASE,
                    )
                    if not any(
                        re.search(rf"\b{re.escape(oj.alias)}\.", k_eff, flags=re.IGNORECASE)
                        for oj in self.view.joins
                        if oj.alias.lower() != j.alias.lower()
                    ):
                        anchor_k = (
                            f"COALESCE((SELECT 1.0 * ({k_eff}) FROM {self._q(j.table_name)} AS __mv_k "
                            f"WHERE ({k_eff}) IS NOT NULL LIMIT 1), 0.0)"
                        )
                    break
        elif mode == "union_all_agg" and getattr(self, "_union_all_inner_sql", None):
            inner_u = getattr(self, "_union_all_inner_sql")
            u_al = getattr(self, "_union_all_sub_alias", "__mv_u")
            k_eff = re.sub(rf"\b{re.escape(u_al)}\.", "__mv_k.", eff, flags=re.IGNORECASE)
            anchor_k = (
                f"COALESCE((SELECT 1.0 * ({k_eff}) FROM ({inner_u}) AS __mv_k "
                f"WHERE ({k_eff}) IS NOT NULL LIMIT 1), 0.0)"
            )
        d = f"((1.0 * ({eff})) - {anchor_k})"
        raw_m2 = f"(SUM({d} * {d}) - (SUM({d}) * SUM({d})) / COUNT({eff}))"
        return (
            f"(CASE WHEN COUNT({eff}) < 1 THEN NULL "
            f"WHEN COUNT({eff}) = 1 OR MIN(1.0 * ({eff})) = MAX(1.0 * ({eff})) THEN 0.0 "
            f"WHEN ({raw_m2}) < 0.0 THEN 0.0 "
            f"ELSE ({raw_m2}) END)"
        )


    @staticmethod
    def _sqlite_bit_or_tree(terms: Sequence[str]) -> str:
        chunks = [
            "(" + " | ".join(terms[i : i + 8]) + ")"
            for i in range(0, len(terms), 8)
        ]
        return "(" + " | ".join(chunks) + ")"

    def _sqlite_exact_stat_sql(
        self,
        val_expr: str,
        *,
        is_sample: bool,
        is_stddev: bool,
        prefix: str = "__mv_",
    ) -> str:
        """Return a pure-SQLite aggregate expression computing the **correctly
        rounded** binary64 ``VAR_POP``, ``VAR_SAMP``, ``STDDEV_POP``, or
        ``STDDEV_SAMP`` of ``val_expr`` against the exact rational variance of
        the exact row values (exact 64-bit ``INTEGER`` and exact IEEE-754
        binary64 ``REAL``, with SQLite numeric coercion ``1.0 * x`` for
        ``TEXT``/``BLOB``).

        Properties:
        - Zero external functions or extensions (does not require ``SQRT()`` /
          ``SQLITE_ENABLE_MATH_FUNCTIONS``; works on SQLite 3, APSW, SQLCipher
          4, and Turso libSQL).
        - Exact base-2^26 multi-limb accumulation of ``S1 = SUM(x)`` and
          ``S2 = SUM(x^2)``, exact ``M2_num = n * S2 - S1^2 >= 0``, bit-by-bit
          long division by ``Q = n * n`` (population) or ``Q = n * (n - 1)``
          (sample), and exact 54-bit binary integer square root for ``STDDEV``
          (eliminating double rounding from ``SQRT(fl(V))``), followed by a
          single IEEE-754 round-to-nearest-even conversion (including subnormals
          down to ``2^-1074`` and overflow to ``+Inf``).
        - Linear CTE pipeline (each CTE referenced at most once) so SQLite
          never re-materializes correlated group aggregates.
        - ``val_expr`` is only evaluated in scopes without internal CTE columns,
          preventing any user column name from being shadowed.
        """
        B = 1 << 26  # 67108864
        M = B - 1    # 67108863
        min_n = 2 if is_sample else 1
        p = f"{prefix}st_"
        # Prefix every internal CTE column name with ``c`` (derived from the
        # collision-free ``prefix``) so downstream join qualification
        # (``_qualify_join_expr``) can never mistake an internal CTE column for
        # a base-table column even when the user names columns ``a``, ``e``,
        # ``st``, ``x``, etc.
        c = f"{prefix}c_"
        q_expr = f"{c}n * ({c}n - 1)" if is_sample else f"{c}n * {c}n"

        def _map_get(map_col: str, pos_e: str) -> str:
            ke = f"(';' || ({pos_e}) || '=')"
            return (
                f"(CASE WHEN instr({map_col}, {ke}) = 0 THEN 0 "
                f"ELSE CAST(substr({map_col}, instr({map_col}, {ke}) + length({ke})) AS INTEGER) END)"
            )

        # Encode each non-NULL row value into a comma/semicolon-free exact token:
        #   'i<int64>'       exact 64-bit integer (or exact-zero float -> 'i0')
        #   'I'              +/-Inf
        #   'p<m>:<p>' / 'n<m>:<p>'  exact non-zero finite REAL = +/- m * 2^p
        p64 = "18446744073709551616.0"
        # Exact powers of two 2^(2^(k-1)) for the exponent-ladder step k,
        # built by exact multiplication of the exact literal 2^64 (no decimal
        # literal parsing of large constants).
        p128 = f"({p64} * {p64})"
        p256 = f"({p128} * {p128})"

        def pw_of(k: int) -> str:
            return {
                10: f"({p256} * {p256})", 9: p256, 8: p128, 7: p64,
                6: "4294967296.0", 5: "65536.0", 4: "256.0", 3: "16.0", 2: "4.0", 1: "2.0",
            }[k]

        sh_expr = f"(1 << ({c}st - 1))"

        def start_case(r16: str, r64: str, r128: str, rest: str) -> str:
            # The ladder starting at step k normalizes |v| in [2^-(2^k), 2^(2^k));
            # start at the smallest step covering |v| (fewer recursive steps).
            av = f"ABS(1.0 * {c}v)"
            return (
                f"CASE WHEN {av} >= 1.0 / 65536.0 AND {av} < 65536.0 THEN {r16} "
                f"WHEN {av} >= 1.0 / {p64} AND {av} < {p64} THEN {r64} "
                f"WHEN {av} >= 1.0 / {p128} AND {av} < {p128} THEN {r128} ELSE {rest} END"
            )

        # The power of the next step (st - 1), carried as a column so each step
        # is a plain projection (no per-step join with a power table).
        pw_next = f"CASE {c}st " + " ".join(f"WHEN {k + 1} THEN {pw_of(k)}" for k in range(1, 10)) + " ELSE 1.0 END"
        enc = (
            f"(WITH RECURSIVE "
            f"{p}v({c}v) AS (SELECT ({val_expr})), "
            f"{p}e({c}st, {c}sg, {c}a, {c}e, {c}pw) AS ("
            f"SELECT {start_case('4', '6', '7', '10')}, "
            f"CASE WHEN (1.0 * {c}v) < 0.0 THEN 'n' ELSE 'p' END, "
            f"CASE WHEN ABS(1.0 * {c}v) < 1e-280 THEN ABS(1.0 * {c}v) * {p64} ELSE ABS(1.0 * {c}v) END, "
            f"CASE WHEN ABS(1.0 * {c}v) < 1e-280 THEN -64 ELSE 0 END, "
            f"{start_case(pw_of(4), pw_of(6), pw_of(7), pw_of(10))} "
            f"FROM {p}v WHERE {c}v IS NOT NULL AND typeof({c}v) <> 'integer' AND ((1.0 * {c}v) - (1.0 * {c}v)) IS NOT NULL AND (1.0 * {c}v) != 0.0 "
            f"UNION ALL "
            f"SELECT {c}st - 1, {c}sg, "
            f"CASE WHEN {c}a >= {c}pw THEN {c}a / {c}pw WHEN {c}a < 1.0 / {c}pw THEN {c}a * {c}pw ELSE {c}a END, "
            f"CASE WHEN {c}a >= {c}pw THEN {c}e + ({sh_expr}) WHEN {c}a < 1.0 / {c}pw THEN {c}e - ({sh_expr}) ELSE {c}e END, "
            f"{pw_next} "
            f"FROM {p}e WHERE {c}st > 0) "
            f"SELECT CASE WHEN {c}v IS NULL THEN NULL "
            f"WHEN typeof({c}v) = 'integer' THEN 'i' || {c}v "
            f"WHEN ((1.0 * {c}v) - (1.0 * {c}v)) IS NULL THEN 'I' "
            f"WHEN (1.0 * {c}v) = 0.0 THEN 'i0' "
            f"ELSE (SELECT {c}sg || CAST((CASE WHEN {c}a < 1.0 THEN {c}a * 2.0 ELSE {c}a END) * 4503599627370496.0 AS INTEGER) "
            f"|| ':' || ((CASE WHEN {c}a < 1.0 THEN {c}e - 1 ELSE {c}e END) - 52) FROM {p}e WHERE {c}st = 0) END "
            f"FROM {p}v)"
        )

        # Optimization barrier (SQLite never flattens a subquery with an OFFSET):
        # without it the limb CTEs are inlined into their consumers and every
        # column reference re-evaluates (and duplicates) the whole per-row
        # parse/limb/square expression chain, ~5x the per-row cost.
        nf = " LIMIT -1 OFFSET 0"

        r2_expr = f"({c}rem * 2 + (({c}cd >> {c}o) & 1))"
        if is_stddev:
            stop_expr = (
                f"2 * (MAX((CASE WHEN ({c}i - 1) >= 0 THEN ({c}i - 1) / 2 "
                f"ELSE (({c}i - 1) - 1) / 2 END) - 52, -1074) - 1)"
            )
            floor_stop = -2150
            w_hi_step = (
                f"CASE WHEN {r2_expr} >= {c}q "
                f"AND (({c}i - 1) - (CASE WHEN {c}go = 1 THEN {c}ist ELSE {stop_expr} END)) >= 54 "
                f"THEN {c}wh | (1 << ((({c}i - 1) - (CASE WHEN {c}go = 1 THEN {c}ist ELSE {stop_expr} END)) - 54)) "
                f"ELSE {c}wh END"
            )
            w_lo_step = (
                f"CASE WHEN {r2_expr} >= {c}q "
                f"AND (({c}i - 1) - (CASE WHEN {c}go = 1 THEN {c}ist ELSE {stop_expr} END)) BETWEEN 0 AND 53 "
                f"THEN {c}wl | (1 << (({c}i - 1) - (CASE WHEN {c}go = 1 THEN {c}ist ELSE {stop_expr} END))) "
                f"ELSE {c}wl END"
            )
            overflow_cond = f"(CASE WHEN {c}ev >= 0 THEN {c}ev / 2 ELSE ({c}ev - 1) / 2 END) > 1023"
            q_final = f"{c}y"
            sticky_cond = f"{c}r > 0 OR {c}di = 1"
            l_out = f"MAX((CASE WHEN {c}ev >= 0 THEN {c}ev / 2 ELSE ({c}ev - 1) / 2 END) - 52, -1074)"
        else:
            stop_expr = f"MAX(({c}i - 1) - 52, -1074) - 1"
            floor_stop = -1075
            w_hi_step = "0"
            w_lo_step = f"({c}wl << 1) | (CASE WHEN {r2_expr} >= {c}q THEN 1 ELSE 0 END)"
            overflow_cond = f"{c}ev > 1023"
            q_final = f"{c}wl"
            sticky_cond = f"{c}di = 1"
            l_out = f"MAX({c}ev - 52, -1074)"

        final_sig = (
            f"CAST((({q_final} >> 1) + (CASE WHEN ({q_final} & 1) = 1 "
            f"AND (({sticky_cond}) OR (({q_final} >> 1) & 1) = 1) THEN 1 ELSE 0 END)) AS REAL)"
        )
        i_stop_k = f"(CASE WHEN {c}ist >= 0 THEN {c}ist / 26 ELSE ({c}ist - 25) / 26 END)"

        body = (
            f"(WITH RECURSIVE "
            f"{p}sides({c}k) AS (VALUES (0), (1)), "
            f"{p}chk({c}s) AS ("
            f"SELECT GROUP_CONCAT({enc}) || ',' "
            f"UNION ALL "
            f"SELECT CASE WHEN {p}sides.{c}k = 0 "
            f"THEN substr({p}chk.{c}s, 1, (length({p}chk.{c}s) / 2) + instr(substr({p}chk.{c}s, (length({p}chk.{c}s) / 2) + 1, 32), ',')) "
            f"ELSE substr({p}chk.{c}s, (length({p}chk.{c}s) / 2) + instr(substr({p}chk.{c}s, (length({p}chk.{c}s) / 2) + 1, 32), ',') + 1) END "
            f"FROM {p}chk CROSS JOIN {p}sides "
            f"WHERE length({p}chk.{c}s) > 256 AND instr(substr({p}chk.{c}s, (length({p}chk.{c}s) / 2) + 1, 32), ',') > 0), "
            f"{p}tok({c}tok, {c}rest) AS ("
            f"SELECT NULL, {c}s FROM {p}chk WHERE {c}s IS NOT NULL AND {c}s != '' AND length({c}s) <= 256 "
            f"UNION ALL "
            f"SELECT substr({c}rest, 1, instr({c}rest, ',') - 1), substr({c}rest, instr({c}rest, ',') + 1) "
            f"FROM {p}tok WHERE {c}rest IS NOT NULL AND {c}rest != ''), "
            f"{p}parsed AS ("
            f"SELECT {c}tok, {c}mult, "
            f"CASE WHEN {c}tok = 'I' THEN 1 ELSE 0 END AS {c}inf, "
            f"CASE WHEN substr({c}tok, 1, 1) = 'i' THEN CAST(substr({c}tok, 2) AS INTEGER) ELSE 0 END AS {c}iv, "
            f"CASE WHEN substr({c}tok, 1, 1) IN ('p', 'n') THEN CAST(substr({c}tok, 2, instr({c}tok, ':') - 2) AS INTEGER) ELSE 0 END AS {c}m, "
            f"CASE WHEN substr({c}tok, 1, 1) IN ('p', 'n') THEN CAST(substr({c}tok, instr({c}tok, ':') + 1) AS INTEGER) ELSE 0 END AS {c}p "
            f"FROM (SELECT {c}tok, COUNT(*) AS {c}mult FROM {p}tok WHERE {c}tok IS NOT NULL AND {c}tok != '' GROUP BY {c}tok){nf}), "
            f"{p}limbs AS ("
            f"SELECT "
            f"CASE WHEN {c}inf = 1 OR substr({c}tok, 1, 1) = 'i' THEN 0 WHEN {c}p >= 0 THEN {c}p / 26 ELSE ({c}p - 25) / 26 END AS {c}b, "
            f"CASE WHEN {c}inf = 1 THEN 0 WHEN substr({c}tok, 1, 1) = 'i' THEN (CASE WHEN {c}iv < 0 THEN -1 WHEN {c}iv > 0 THEN 1 ELSE 0 END) WHEN substr({c}tok, 1, 1) = 'n' THEN -1 ELSE 1 END AS {c}s, "
            f"{c}mult, {c}inf, "
            f"CASE WHEN {c}inf = 1 THEN 0 WHEN substr({c}tok, 1, 1) = 'i' THEN (CASE WHEN {c}iv = -9223372036854775808 THEN 0 ELSE ABS({c}iv) & {M} END) "
            f"ELSE (({c}m & {M}) << ({c}p - 26 * (CASE WHEN {c}p >= 0 THEN {c}p / 26 ELSE ({c}p - 25) / 26 END))) & {M} END AS {c}u0, "
            f"CASE WHEN {c}inf = 1 THEN 0 WHEN substr({c}tok, 1, 1) = 'i' THEN (CASE WHEN {c}iv = -9223372036854775808 THEN 0 ELSE (ABS({c}iv) >> 26) & {M} END) "
            f"ELSE ((({c}m >> 26) << ({c}p - 26 * (CASE WHEN {c}p >= 0 THEN {c}p / 26 ELSE ({c}p - 25) / 26 END))) + ((({c}m & {M}) << ({c}p - 26 * (CASE WHEN {c}p >= 0 THEN {c}p / 26 ELSE ({c}p - 25) / 26 END))) >> 26)) & {M} END AS {c}u1, "
            f"CASE WHEN {c}inf = 1 THEN 0 WHEN substr({c}tok, 1, 1) = 'i' THEN (CASE WHEN {c}iv = -9223372036854775808 THEN 2048 ELSE ABS({c}iv) >> 52 END) "
            f"ELSE ((({c}m >> 26) << ({c}p - 26 * (CASE WHEN {c}p >= 0 THEN {c}p / 26 ELSE ({c}p - 25) / 26 END))) + ((({c}m & {M}) << ({c}p - 26 * (CASE WHEN {c}p >= 0 THEN {c}p / 26 ELSE ({c}p - 25) / 26 END))) >> 26)) >> 26 END AS {c}u2 "
            f"FROM {p}parsed{nf}), "
            f"{p}sq0 AS (SELECT {c}b, {c}s, {c}mult, {c}inf, {c}u0, {c}u1, {c}u2, ({c}u0 * {c}u0) AS {c}w0, (2 * {c}u0 * {c}u1) AS {c}p1, ({c}u1 * {c}u1 + 2 * {c}u0 * {c}u2) AS {c}p2, (2 * {c}u1 * {c}u2) AS {c}p3, ({c}u2 * {c}u2) AS {c}p4 FROM {p}limbs{nf}), "
            f"{p}sq1 AS (SELECT {c}b, {c}s, {c}mult, {c}inf, {c}u0, {c}u1, {c}u2, {c}w0 & {M} AS {c}q0, ({c}p1 + ({c}w0 >> 26)) AS {c}w1, {c}p2, {c}p3, {c}p4 FROM {p}sq0{nf}), "
            f"{p}sq2 AS (SELECT {c}b, {c}s, {c}mult, {c}inf, {c}u0, {c}u1, {c}u2, {c}q0, {c}w1 & {M} AS {c}q1, ({c}p2 + ({c}w1 >> 26)) AS {c}w2, {c}p3, {c}p4 FROM {p}sq1{nf}), "
            f"{p}sq3 AS (SELECT {c}b, {c}s, {c}mult, {c}inf, {c}u0, {c}u1, {c}u2, {c}q0, {c}q1, {c}w2 & {M} AS {c}q2, ({c}p3 + ({c}w2 >> 26)) AS {c}w3, {c}p4 FROM {p}sq2{nf}), "
            f"{p}sq4 AS (SELECT {c}b, {c}s, {c}mult, {c}inf, {c}u0, {c}u1, {c}u2, {c}q0, {c}q1, {c}q2, {c}w3 & {M} AS {c}q3, ({c}p4 + ({c}w3 >> 26)) AS {c}w4 FROM {p}sq3{nf}), "
            f"{p}by_b AS ("
            f"SELECT {c}b, SUM({c}mult) AS {c}cnt, MAX({c}inf) AS {c}inf, "
            f"SUM({c}mult * {c}s * {c}u0) AS {c}l0, SUM({c}mult * {c}s * {c}u1) AS {c}l1, SUM({c}mult * {c}s * {c}u2) AS {c}l2, "
            f"SUM({c}mult * {c}q0) AS {c}q0, SUM({c}mult * {c}q1) AS {c}q1, SUM({c}mult * {c}q2) AS {c}q2, "
            f"SUM({c}mult * {c}q3) AS {c}q3, SUM({c}mult * ({c}w4 & {M})) AS {c}q4, SUM({c}mult * ({c}w4 >> 26)) AS {c}q5 "
            f"FROM {p}sq4 GROUP BY {c}b), "
            f"{p}slots({c}kind, {c}k) AS (VALUES (1,0),(1,1),(1,2),(2,0),(2,1),(2,2),(2,3),(2,4),(2,5)), "
            f"{p}pack1 AS ("
            f"SELECT COALESCE(SUM({c}cnt), 0) AS {c}n, COALESCE(MAX({c}inf), 0) AS {c}inf, "
            f"MIN(CASE WHEN {c}kind = 1 AND {c}v != 0 THEN {c}pos END) AS {c}s1lo, "
            f"MAX(CASE WHEN {c}kind = 1 AND {c}v != 0 THEN {c}pos END) AS {c}s1hi, "
            f"';' || COALESCE(GROUP_CONCAT(CASE WHEN {c}kind = 1 AND {c}v != 0 THEN {c}pos || '=' || {c}v END, ';'), '') || ';' AS {c}s1mp, "
            f"MIN(CASE WHEN {c}kind = 2 AND {c}v != 0 THEN {c}pos END) AS {c}s2lo, "
            f"MAX(CASE WHEN {c}kind = 2 AND {c}v != 0 THEN {c}pos END) AS {c}s2hi, "
            f"';' || COALESCE(GROUP_CONCAT(CASE WHEN {c}kind = 2 AND {c}v != 0 THEN {c}pos || '=' || {c}v END, ';'), '') || ';' AS {c}s2mp "
            f"FROM ("
            f"SELECT {p}o.{c}kind AS {c}kind, CASE WHEN {p}o.{c}kind = 1 THEN {c}b + {p}o.{c}k ELSE 2 * {c}b + {p}o.{c}k END AS {c}pos, "
            f"SUM(CASE WHEN {p}o.{c}kind = 1 THEN (CASE {p}o.{c}k WHEN 0 THEN {c}l0 WHEN 1 THEN {c}l1 ELSE {c}l2 END) "
            f"ELSE (CASE {p}o.{c}k WHEN 0 THEN {c}q0 WHEN 1 THEN {c}q1 WHEN 2 THEN {c}q2 WHEN 3 THEN {c}q3 WHEN 4 THEN {c}q4 ELSE {c}q5 END) END) AS {c}v, "
            f"SUM(CASE WHEN {p}o.{c}kind = 1 AND {p}o.{c}k = 0 THEN {c}cnt ELSE 0 END) AS {c}cnt, MAX({c}inf) AS {c}inf "
            f"FROM {p}by_b CROSS JOIN {p}slots AS {p}o "
            f"GROUP BY {p}o.{c}kind, (CASE WHEN {p}o.{c}kind = 1 THEN {c}b + {p}o.{c}k ELSE 2 * {c}b + {p}o.{c}k END))), "
            f"{p}s1_norm({c}pos, {c}d, {c}c, {c}hi, {c}mp, {c}n, {c}inf, {c}s2lo, {c}s2hi, {c}s2mp) AS ("
            f"SELECT {c}s1lo, CASE WHEN {c}s1lo IS NULL THEN 0 ELSE {_map_get(f'{c}s1mp', f'{c}s1lo')} % {B} END, "
            f"CASE WHEN {c}s1lo IS NULL THEN 0 ELSE {_map_get(f'{c}s1mp', f'{c}s1lo')} / {B} END, "
            f"{c}s1hi, {c}s1mp, {c}n, {c}inf, {c}s2lo, {c}s2hi, {c}s2mp FROM {p}pack1 "
            f"UNION ALL "
            f"SELECT {c}pos + 1, ({_map_get(f'{c}mp', f'{c}pos + 1')} + {c}c) % {B}, ({_map_get(f'{c}mp', f'{c}pos + 1')} + {c}c) / {B}, "
            f"{c}hi, {c}mp, {c}n, {c}inf, {c}s2lo, {c}s2hi, {c}s2mp FROM {p}s1_norm "
            f"WHERE {c}pos IS NOT NULL AND {c}n >= {min_n} AND {c}inf = 0 AND ({c}pos < {c}hi OR ({c}c != 0 AND {c}pos < {c}hi + 4))), "
            f"{p}s1_done AS ("
            f"SELECT MAX({c}n) AS {c}n, MAX({c}inf) AS {c}inf, MAX({c}s2lo) AS {c}s2lo, MAX({c}s2hi) AS {c}s2hi, MAX({c}s2mp) AS {c}s2mp, "
            f"COALESCE(GROUP_CONCAT(CASE WHEN {c}pos IS NOT NULL AND {c}d != 0 THEN {c}pos || ':' || {c}d END, ','), '') AS {c}s1s "
            f"FROM {p}s1_norm), "
            f"{p}s2_norm({c}pos, {c}d, {c}c, {c}hi, {c}mp, {c}n, {c}inf, {c}s1s) AS ("
            f"SELECT {c}s2lo, CASE WHEN {c}s2lo IS NULL THEN 0 ELSE {_map_get(f'{c}s2mp', f'{c}s2lo')} & {M} END, "
            f"CASE WHEN {c}s2lo IS NULL THEN 0 ELSE {_map_get(f'{c}s2mp', f'{c}s2lo')} >> 26 END, "
            f"{c}s2hi, {c}s2mp, {c}n, {c}inf, {c}s1s FROM {p}s1_done "
            f"UNION ALL "
            f"SELECT {c}pos + 1, ({_map_get(f'{c}mp', f'{c}pos + 1')} + {c}c) & {M}, ({_map_get(f'{c}mp', f'{c}pos + 1')} + {c}c) >> 26, "
            f"{c}hi, {c}mp, {c}n, {c}inf, {c}s1s FROM {p}s2_norm "
            f"WHERE {c}pos IS NOT NULL AND {c}n >= {min_n} AND {c}inf = 0 AND ({c}pos < {c}hi OR ({c}c != 0 AND {c}pos < {c}hi + 4))), "
            f"{p}s2_done AS ("
            f"SELECT MAX({c}n) AS {c}n, MAX({c}inf) AS {c}inf, MAX({c}s1s) AS {c}s1s, "
            f"COALESCE(GROUP_CONCAT(CASE WHEN {c}pos IS NOT NULL AND {c}d != 0 THEN {c}pos || ':' || {c}d END, ','), '') AS {c}s2s "
            f"FROM {p}s2_norm), "
            f"{p}m2_acc({c}ph, {c}r1, {c}r2, {c}p1, {c}d1, {c}cur, {c}n, {c}inf, {c}s1s) AS ("
            f"SELECT 0, CASE WHEN {c}s2s = '' THEN '' ELSE {c}s2s || ',' END, '', 0, 0, '', {c}n, {c}inf, "
            f"CASE WHEN {c}s1s = '' THEN '' ELSE {c}s1s || ',' END FROM {p}s2_done "
            f"UNION ALL "
            f"SELECT "
            f"CASE WHEN {c}ph = 0 AND {c}r1 != '' THEN 0 WHEN {c}ph = 0 THEN 1 "
            f"WHEN {c}ph = 1 AND {c}r2 != '' THEN 1 WHEN {c}ph = 1 AND {c}r1 != '' THEN 1 ELSE 2 END, "
            f"CASE WHEN {c}ph = 0 AND {c}r1 != '' THEN substr({c}r1, instr({c}r1, ',') + 1) "
            f"WHEN {c}ph = 0 THEN {c}s1s WHEN {c}ph = 1 AND {c}r2 != '' THEN {c}r1 "
            f"WHEN {c}ph = 1 AND {c}r1 != '' THEN substr({c}r1, instr({c}r1, ',') + 1) ELSE '' END, "
            f"CASE WHEN {c}ph = 0 THEN '' WHEN {c}ph = 1 AND {c}r2 != '' THEN substr({c}r2, instr({c}r2, ',') + 1) "
            f"WHEN {c}ph = 1 AND {c}r1 != '' THEN {c}s1s ELSE '' END, "
            f"CASE WHEN {c}ph = 1 AND {c}r2 != '' THEN {c}p1 "
            f"WHEN {c}ph = 1 AND {c}r1 != '' THEN CAST(substr({c}r1, 1, instr({c}r1, ':') - 1) AS INTEGER) ELSE 0 END, "
            f"CASE WHEN {c}ph = 1 AND {c}r2 != '' THEN {c}d1 "
            f"WHEN {c}ph = 1 AND {c}r1 != '' THEN CAST(substr({c}r1, instr({c}r1, ':') + 1, instr({c}r1, ',') - instr({c}r1, ':') - 1) AS INTEGER) ELSE 0 END, "
            f"CASE WHEN {c}ph = 0 AND {c}r1 != '' THEN substr({c}r1, 1, instr({c}r1, ':')) || ({c}n * CAST(substr({c}r1, instr({c}r1, ':') + 1, instr({c}r1, ',') - instr({c}r1, ':') - 1) AS INTEGER)) "
            f"WHEN {c}ph = 1 AND {c}r2 != '' THEN ({c}p1 + CAST(substr({c}r2, 1, instr({c}r2, ':') - 1) AS INTEGER)) || ':' || (-({c}d1 * CAST(substr({c}r2, instr({c}r2, ':') + 1, instr({c}r2, ',') - instr({c}r2, ':') - 1) AS INTEGER))) "
            f"ELSE '' END, {c}n, {c}inf, {c}s1s "
            f"FROM {p}m2_acc WHERE {c}n >= {min_n} AND {c}inf = 0 AND {c}ph < 2), "
            f"{p}m2_pack AS ("
            f"SELECT MAX({c}n) AS {c}n, MAX({c}inf) AS {c}inf, MIN({c}pos) AS {c}lo, MAX({c}pos) AS {c}hi, "
            f"';' || COALESCE(GROUP_CONCAT(CASE WHEN {c}pos IS NOT NULL THEN {c}pos || '=' || {c}v END, ';'), '') || ';' AS {c}mp "
            f"FROM ("
            f"SELECT MAX({c}n) AS {c}n, MAX({c}inf) AS {c}inf, "
            f"CASE WHEN {c}cur != '' THEN CAST(substr({c}cur, 1, instr({c}cur, ':') - 1) AS INTEGER) END AS {c}pos, "
            f"SUM(CASE WHEN {c}cur != '' THEN CAST(substr({c}cur, instr({c}cur, ':') + 1) AS INTEGER) ELSE 0 END) AS {c}v "
            f"FROM {p}m2_acc "
            f"GROUP BY (CASE WHEN {c}cur != '' THEN CAST(substr({c}cur, 1, instr({c}cur, ':') - 1) AS INTEGER) END) "
            f"HAVING (CASE WHEN {c}cur != '' THEN CAST(substr({c}cur, 1, instr({c}cur, ':') - 1) AS INTEGER) END) IS NULL "
            f"OR SUM(CASE WHEN {c}cur != '' THEN CAST(substr({c}cur, instr({c}cur, ':') + 1) AS INTEGER) ELSE 0 END) != 0)), "
            f"{p}m2_norm({c}pos, {c}d, {c}c, {c}hi, {c}mp, {c}n, {c}inf) AS ("
            f"SELECT {c}lo, CASE WHEN {c}lo IS NULL THEN 0 ELSE {_map_get(f'{c}mp', f'{c}lo')} & {M} END, "
            f"CASE WHEN {c}lo IS NULL THEN 0 ELSE {_map_get(f'{c}mp', f'{c}lo')} >> 26 END, "
            f"{c}hi, {c}mp, {c}n, {c}inf FROM {p}m2_pack "
            f"UNION ALL "
            f"SELECT {c}pos + 1, ({_map_get(f'{c}mp', f'{c}pos + 1')} + {c}c) & {M}, ({_map_get(f'{c}mp', f'{c}pos + 1')} + {c}c) >> 26, "
            f"{c}hi, {c}mp, {c}n, {c}inf FROM {p}m2_norm "
            f"WHERE {c}pos IS NOT NULL AND {c}n >= {min_n} AND {c}inf = 0 AND ({c}pos < {c}hi OR ({c}c != 0 AND {c}pos < {c}hi + 4))), "
            f"{p}m2_done AS ("
            f"SELECT {c}n, {c}inf, {c}kmax, {c}kmin, {c}m2s, CASE WHEN {c}kmax IS NULL THEN 0 ELSE {_map_get(f'{c}m2s', f'{c}kmax')} END AS {c}topd "
            f"FROM (SELECT MAX({c}n) AS {c}n, MAX({c}inf) AS {c}inf, "
            f"MAX(CASE WHEN {c}pos IS NOT NULL AND {c}d != 0 THEN {c}pos END) AS {c}kmax, "
            f"MIN(CASE WHEN {c}pos IS NOT NULL AND {c}d != 0 THEN {c}pos END) AS {c}kmin, "
            f"';' || COALESCE(GROUP_CONCAT(CASE WHEN {c}pos IS NOT NULL AND {c}d != 0 THEN {c}pos || '=' || {c}d END, ';'), '') || ';' AS {c}m2s "
            f"FROM {p}m2_norm)), "
            f"{p}div({c}i, {c}k, {c}o, {c}cd, {c}rem, {c}go, {c}ev, {c}ist, {c}wh, {c}wl, {c}q, {c}m2s, {c}kmin, {c}n, {c}inf, {c}nz) AS ("
            f"SELECT CASE WHEN {c}kmax IS NULL THEN 0 ELSE 26 * {c}kmax + {c}h + 1 END, "
            f"COALESCE({c}kmax, 0), {c}h, {c}topd, 0, 0, 0, -99999, 0, 0, {q_expr}, {c}m2s, {c}kmin, {c}n, {c}inf, "
            f"CASE WHEN {c}kmax IS NOT NULL THEN 1 ELSE 0 END "
            f"FROM (SELECT *, "
            f"CASE WHEN {c}topd >= 33554432 THEN 25 WHEN {c}topd >= 16777216 THEN 24 WHEN {c}topd >= 8388608 THEN 23 "
            f"WHEN {c}topd >= 4194304 THEN 22 WHEN {c}topd >= 2097152 THEN 21 WHEN {c}topd >= 1048576 THEN 20 "
            f"WHEN {c}topd >= 524288 THEN 19 WHEN {c}topd >= 262144 THEN 18 WHEN {c}topd >= 131072 THEN 17 "
            f"WHEN {c}topd >= 65536 THEN 16 WHEN {c}topd >= 32768 THEN 15 WHEN {c}topd >= 16384 THEN 14 "
            f"WHEN {c}topd >= 8192 THEN 13 WHEN {c}topd >= 4096 THEN 12 WHEN {c}topd >= 2048 THEN 11 "
            f"WHEN {c}topd >= 1024 THEN 10 WHEN {c}topd >= 512 THEN 9 WHEN {c}topd >= 256 THEN 8 "
            f"WHEN {c}topd >= 128 THEN 7 WHEN {c}topd >= 64 THEN 6 WHEN {c}topd >= 32 THEN 5 "
            f"WHEN {c}topd >= 16 THEN 4 WHEN {c}topd >= 8 THEN 3 WHEN {c}topd >= 4 THEN 2 "
            f"WHEN {c}topd >= 2 THEN 1 ELSE 0 END AS {c}h FROM {p}m2_done) "
            f"UNION ALL "
            f"SELECT {c}i - 1, CASE WHEN {c}o > 0 THEN {c}k ELSE {c}k - 1 END, CASE WHEN {c}o > 0 THEN {c}o - 1 ELSE 25 END, "
            f"CASE WHEN {c}o > 0 THEN {c}cd ELSE {_map_get(f'{c}m2s', f'{c}k - 1')} END, "
            f"CASE WHEN {r2_expr} >= {c}q THEN {r2_expr} - {c}q ELSE {r2_expr} END, "
            f"CASE WHEN {c}go = 1 THEN 1 WHEN {r2_expr} >= {c}q THEN 1 ELSE 0 END, "
            f"CASE WHEN {c}go = 1 THEN {c}ev WHEN {r2_expr} >= {c}q THEN {c}i - 1 ELSE 0 END, "
            f"CASE WHEN {c}go = 1 THEN {c}ist WHEN {r2_expr} >= {c}q THEN {stop_expr} ELSE {c}ist END, "
            f"{w_hi_step}, {w_lo_step}, {c}q, {c}m2s, {c}kmin, {c}n, {c}inf, {c}nz "
            f"FROM {p}div "
            f"WHERE {c}nz = 1 AND {c}n >= {min_n} AND {c}inf = 0 "
            f"AND (({c}go = 0 AND {c}i > {floor_stop}) OR ({c}go = 1 AND {c}i > {c}ist))), "
            f"{p}div_done AS ("
            f"SELECT {c}rem, {c}go, {c}ev, {c}ist, {c}wh, {c}wl, {c}n, {c}inf, {c}nz, "
            f"({c}rem != 0 OR ({c}kmin < {i_stop_k}) OR (({_map_get(f'{c}m2s', i_stop_k)} & ((1 << ({c}ist - 26 * {i_stop_k})) - 1)) != 0)) AS {c}di "
            f"FROM (SELECT * FROM {p}div ORDER BY {c}i ASC LIMIT 1)), "
            f"{p}sqrt({c}k, {c}y, {c}r, {c}wh, {c}wl, {c}go, {c}ev, {c}di, {c}n, {c}inf, {c}nz) AS ("
            f"SELECT {54 if is_stddev else 0}, 0, 0, {c}wh, {c}wl, {c}go, {c}ev, {c}di, {c}n, {c}inf, {c}nz FROM {p}div_done "
            f"UNION ALL "
            f"SELECT {c}k - 1, "
            f"CASE WHEN (({c}r << 2) | (CASE WHEN ({c}k - 1) >= 27 THEN ({c}wh >> (2 * (({c}k - 1) - 27))) & 3 ELSE ({c}wl >> (2 * ({c}k - 1))) & 3 END)) >= (({c}y << 2) | 1) "
            f"THEN ({c}y << 1) | 1 ELSE ({c}y << 1) END, "
            f"CASE WHEN (({c}r << 2) | (CASE WHEN ({c}k - 1) >= 27 THEN ({c}wh >> (2 * (({c}k - 1) - 27))) & 3 ELSE ({c}wl >> (2 * ({c}k - 1))) & 3 END)) >= (({c}y << 2) | 1) "
            f"THEN (({c}r << 2) | (CASE WHEN ({c}k - 1) >= 27 THEN ({c}wh >> (2 * (({c}k - 1) - 27))) & 3 ELSE ({c}wl >> (2 * ({c}k - 1))) & 3 END)) - (({c}y << 2) | 1) "
            f"ELSE (({c}r << 2) | (CASE WHEN ({c}k - 1) >= 27 THEN ({c}wh >> (2 * (({c}k - 1) - 27))) & 3 ELSE ({c}wl >> (2 * ({c}k - 1))) & 3 END)) END, "
            f"{c}wh, {c}wl, {c}go, {c}ev, {c}di, {c}n, {c}inf, {c}nz "
            f"FROM {p}sqrt WHERE {c}k > 0 AND {c}nz = 1 AND {c}go = 1 AND {c}n >= {min_n} AND {c}inf = 0), "
            f"{p}sc({c}ph, {c}k, {c}e2, {c}pw, {c}v, {c}df, {c}sr) AS ("
            f"SELECT 0, ({l_out}) / 2, ({l_out}) - (({l_out}) / 2), 2.0, {final_sig}, "
            f"CASE WHEN {c}n < {min_n} OR {c}inf = 1 OR {c}nz = 0 OR {c}go = 0 OR ({overflow_cond}) THEN 1 ELSE 0 END, "
            f"CASE WHEN {c}n < {min_n} OR {c}inf = 1 THEN NULL WHEN {c}nz = 0 OR {c}go = 0 THEN 0.0 WHEN ({overflow_cond}) THEN 1e999 ELSE NULL END "
            f"FROM (SELECT * FROM {p}sqrt ORDER BY {c}k ASC LIMIT 1) "
            f"UNION ALL "
            f"SELECT CASE WHEN {c}ph = 0 AND {c}k = 0 THEN 1 ELSE {c}ph END, "
            f"CASE WHEN {c}ph = 0 AND {c}k = 0 THEN {c}e2 WHEN {c}k > 0 THEN {c}k / 2 ELSE -((-{c}k) / 2) END, "
            f"{c}e2, "
            f"CASE WHEN {c}ph = 0 AND {c}k = 0 THEN 2.0 WHEN {c}k IN (1, -1) THEN 1.0 ELSE {c}pw * {c}pw END, "
            f"CASE WHEN {c}ph = 0 AND {c}k = 0 THEN {c}v WHEN {c}k > 0 AND ({c}k & 1) != 0 THEN {c}v * {c}pw WHEN {c}k < 0 AND ((-{c}k) & 1) != 0 THEN {c}v / {c}pw ELSE {c}v END, "
            f"{c}df, {c}sr "
            f"FROM {p}sc WHERE {c}df = 0 AND ({c}ph = 0 OR ({c}ph = 1 AND {c}k != 0))) "
            f"SELECT CASE WHEN {c}df = 1 THEN {c}sr ELSE {c}v END "
            f"FROM {p}sc WHERE {c}df = 1 OR ({c}ph = 1 AND {c}k = 0) LIMIT 1)"
        )

        # Fast paths before entering the recursive exact-rational CTE:
        # 1. COUNT(val) < min_n -> NULL (also guarantees SQLite treats the
        #    enclosing SELECT as an aggregate query even on empty tables).
        # 2. Any non-finite (+/-Inf) input -> NULL.
        # 3. Identical non-NULL value and storage class across the group -> 0.0
        #    (covers COUNT = 1 finite, constant/non-column-correlated
        #    expressions whose GROUP_CONCAT inside a scalar subquery would
        #    otherwise bind to the inner anchor instead of the outer group,
        #    and all-equal groups; mixed types like INT 2^63-1 vs REAL 2^63.0
        #    do not match MIN(typeof) = MAX(typeof) and fall through to exact
        #    multi-limb arithmetic).
        # 4. For VAR_POP/VAR_SAMP (not STDDEV, which needs exact isqrt to avoid
        #    double rounding): when every non-NULL input is an exact integer in
        #    [-32767, 32767] and COUNT <= 1024, both M2 = n*S2 - S1^2 <= 2^50
        #    and Q <= 2^20 are exact binary64 floats, so one IEEE division is
        #    guaranteed correctly rounded.
        inf_cnt = (
            f"SUM(CASE WHEN ({val_expr}) IS NOT NULL AND typeof({val_expr}) <> 'integer' "
            f"AND ((1.0 * ({val_expr})) - (1.0 * ({val_expr}))) IS NULL THEN 1 ELSE 0 END)"
        )
        const_group_when = (
            f"WHEN MIN(({val_expr}) COLLATE BINARY) = MAX(({val_expr}) COLLATE BINARY) "
            f"AND MIN(CASE WHEN ({val_expr}) IS NOT NULL THEN typeof({val_expr}) END) = "
            f"MAX(CASE WHEN ({val_expr}) IS NOT NULL THEN typeof({val_expr}) END) "
            f"THEN 0.0 "
        )
        if not is_stddev:
            q_cnt = (
                f"(COUNT({val_expr}) * (COUNT({val_expr}) - 1))"
                if is_sample
                else f"(COUNT({val_expr}) * COUNT({val_expr}))"
            )
            s1_int = (
                f"SUM(CASE WHEN typeof({val_expr}) = 'integer' "
                f"AND ({val_expr}) BETWEEN -32767 AND 32767 THEN ({val_expr}) ELSE 0 END)"
            )
            s2_int = (
                f"SUM(CASE WHEN typeof({val_expr}) = 'integer' "
                f"AND ({val_expr}) BETWEEN -32767 AND 32767 THEN ({val_expr}) * ({val_expr}) ELSE 0 END)"
            )
            non_small_int = (
                f"SUM(CASE WHEN ({val_expr}) IS NOT NULL "
                f"AND (typeof({val_expr}) <> 'integer' OR ({val_expr}) < -32767 OR ({val_expr}) > 32767) "
                f"THEN 1 ELSE 0 END)"
            )
            return (
                f"(CASE WHEN COUNT({val_expr}) < {min_n} THEN NULL "
                f"WHEN {inf_cnt} > 0 THEN NULL "
                f"{const_group_when}"
                f"WHEN {non_small_int} = 0 AND COUNT({val_expr}) <= 1024 "
                f"THEN CAST((COUNT({val_expr}) * {s2_int} - {s1_int} * {s1_int}) AS REAL) / CAST({q_cnt} AS REAL) "
                f"ELSE {body} END)"
            )
        return (
            f"(CASE WHEN COUNT({val_expr}) < {min_n} THEN NULL "
            f"WHEN {inf_cnt} > 0 THEN NULL "
            f"{const_group_when}"
            f"ELSE {body} END)"
        )

    def _sqlite_enclosing_select_context(
        self,
        sql: str,
        toks: Sequence[Any],
        fn_tok_idx: int,
    ) -> Optional[Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]]:
        """Extract ``(from_joins_sql, where_sql, resolved_group_by_items)`` for
        the ``SELECT`` branch directly enclosing token ``fn_tok_idx``.

        Each item in ``resolved_group_by_items`` is ``(expr_sql, collate_suffix)``
        where ``collate_suffix`` is e.g. ``" COLLATE NOCASE"`` or ``""``.
        ``from_joins_sql`` and ``where_sql`` are sliced verbatim from ``sql``
        (avoiding sqlglot dialect rewrites).
        Returns ``None`` if the enclosing branch cannot be parsed as a ``SELECT``.
        Returns ``(None, None, [])`` for a ``FROM``-less constant ``SELECT``.
        """
        # Locate the innermost enclosing paren scope [scope_lo, scope_hi) around
        # fn_tok_idx that actually starts a SELECT (or WITH ... SELECT) query,
        # skipping expression parens like COALESCE(VAR_POP(DISTINCT x), -1.0)
        # or (1 + VAR_POP(DISTINCT x)).
        scope_lo = 0
        scope_hi = len(toks)
        depth = 0
        for i in range(fn_tok_idx - 1, -1, -1):
            tt = toks[i].token_type
            if tt == SQLGlotTokenType.R_PAREN:
                depth += 1
            elif tt == SQLGlotTokenType.L_PAREN:
                if depth == 0:
                    cand_lo = i + 1
                    if cand_lo < len(toks) and toks[cand_lo].token_type in (
                        SQLGlotTokenType.SELECT,
                        SQLGlotTokenType.WITH,
                    ):
                        scope_lo = cand_lo
                        # Find the matching R_PAREN for this L_PAREN.
                        r_depth = 0
                        for j in range(i + 1, len(toks)):
                            jtt = toks[j].token_type
                            if jtt == SQLGlotTokenType.L_PAREN:
                                r_depth += 1
                            elif jtt == SQLGlotTokenType.R_PAREN:
                                if r_depth == 0:
                                    scope_hi = j
                                    break
                                r_depth -= 1
                        break
                else:
                    depth -= 1

        # Narrow to the specific SELECT branch within [scope_lo, scope_hi)
        # (handling leading WITH ... CTE headers and UNION/INTERSECT/EXCEPT).
        setop_types = (
            SQLGlotTokenType.UNION,
            SQLGlotTokenType.INTERSECT,
            SQLGlotTokenType.EXCEPT,
        )
        branch_lo = scope_lo
        branch_hi = scope_hi
        cur_depth = 0
        last_branch_start = scope_lo
        for i in range(scope_lo, scope_hi):
            tt = toks[i].token_type
            if tt == SQLGlotTokenType.L_PAREN:
                cur_depth += 1
                continue
            if tt == SQLGlotTokenType.R_PAREN:
                cur_depth = max(0, cur_depth - 1)
                continue
            if cur_depth != 0:
                continue
            if tt == SQLGlotTokenType.SELECT and i <= fn_tok_idx:
                last_branch_start = i
            elif tt in setop_types:
                if i < fn_tok_idx:
                    last_branch_start = i + 1
                elif i > fn_tok_idx:
                    branch_hi = i
                    break
        branch_lo = last_branch_start
        # Advance past ALL/DISTINCT right after UNION/INTERSECT/EXCEPT if needed.
        while branch_lo < fn_tok_idx and toks[branch_lo].token_type != SQLGlotTokenType.SELECT:
            branch_lo += 1
        if branch_lo >= branch_hi or toks[branch_lo].token_type != SQLGlotTokenType.SELECT:
            return None

        # Slice FROM ... JOIN ... and WHERE ... verbatim from sql at top-level
        # depth within [branch_lo, branch_hi) to avoid sqlglot dialect rewrites.
        from_idx: Optional[int] = None
        where_idx: Optional[int] = None
        post_where_idx: Optional[int] = None
        clause_stop_types = {
            SQLGlotTokenType.GROUP_BY,
            SQLGlotTokenType.HAVING,
            SQLGlotTokenType.WINDOW,
            SQLGlotTokenType.ORDER_BY,
            SQLGlotTokenType.LIMIT,
            SQLGlotTokenType.OFFSET,
            SQLGlotTokenType.FETCH,
            SQLGlotTokenType.VALUES,
            SQLGlotTokenType.UNION,
            SQLGlotTokenType.INTERSECT,
            SQLGlotTokenType.EXCEPT,
            SQLGlotTokenType.SEMICOLON,
        }
        c_depth = 0
        for i in range(branch_lo, branch_hi):
            tt = toks[i].token_type
            if tt == SQLGlotTokenType.L_PAREN:
                c_depth += 1
                continue
            if tt == SQLGlotTokenType.R_PAREN:
                c_depth = max(0, c_depth - 1)
                continue
            if c_depth != 0:
                continue
            if from_idx is None:
                if tt == SQLGlotTokenType.FROM:
                    from_idx = i
            elif where_idx is None:
                if tt == SQLGlotTokenType.WHERE:
                    where_idx = i
                elif tt in clause_stop_types or toks[i].text.upper() in ("GROUP", "ORDER", "WINDOW"):
                    post_where_idx = i
                    break
            else:
                if tt in clause_stop_types or toks[i].text.upper() in ("GROUP", "ORDER", "WINDOW"):
                    post_where_idx = i
                    break

        if from_idx is None:
            if any(
                toks[i].token_type == SQLGlotTokenType.WHERE for i in range(branch_lo, branch_hi)
            ):
                # ``SELECT BIT_XOR(DISTINCT c) WHERE <cond>``: the aggregate must see the
                # implicit input row only when <cond> holds (one NULL row otherwise).
                raise UnsupportedMaterializedViewError(
                    "A FROM-less SELECT with a WHERE clause and a DISTINCT/FILTER VAR_*/STDDEV_*/BIT_*/"
                    "BOOL_* aggregate is not supported on SQLite; add a FROM source."
                )
            return (None, None, [])

        branch_end_char = toks[branch_hi - 1].end + 1
        from_end_char = (
            toks[where_idx].start
            if where_idx is not None
            else (toks[post_where_idx].start if post_where_idx is not None else branch_end_char)
        )
        from_joins_sql = sql[toks[from_idx].end + 1 : from_end_char].strip()
        if not from_joins_sql:
            return (None, None, [])
        where_sql: Optional[str] = None
        if where_idx is not None:
            where_end_char = (
                toks[post_where_idx].start if post_where_idx is not None else branch_end_char
            )
            ws = sql[toks[where_idx].end + 1 : where_end_char].strip()
            where_sql = ws if ws else None

        branch_sql = sql[toks[branch_lo].start : branch_end_char].strip()
        try:
            ast_node = parse_sql_ast(branch_sql, dialect=Dialect.SQLITE)
        except sqlglot.errors.SqlglotError:
            return None
        if not isinstance(ast_node, sqlglot_exp.Select):
            return None

        # Collect CTE projected column names visible in the enclosing scope (if any)
        # so CTE sources report only their own columns, not shadowed base columns.
        cte_cols_map: Dict[str, Set[str]] = {}
        try:
            scope_sql = sql[toks[scope_lo].start : toks[scope_hi - 1].end + 1].strip()
            scope_ast: Any = parse_sql_ast(scope_sql, dialect=Dialect.SQLITE)
            with_node = scope_ast.args.get("with_") if hasattr(scope_ast, "args") else None
            if with_node is not None:
                for cte in list(with_node.expressions or ()):
                    cte_alias = cte.alias
                    if not cte_alias:
                        continue
                    cols_set: Set[str] = set()
                    t_al: Any = cte.args.get("alias")
                    if isinstance(t_al, sqlglot_exp.TableAlias) and t_al.columns:
                        cols_set.update(c.name.lower() for c in list(t_al.columns) if c.name)
                    elif isinstance(cte.this, sqlglot_exp.Select):
                        for ce in list(cte.this.expressions or ()):
                            cname = ce.alias or (ce.this.name if isinstance(ce, sqlglot_exp.Alias) else ce.name)
                            if cname:
                                cols_set.add(cname.lower())
                    elif isinstance(cte.this, sqlglot_exp.SetOperation) and isinstance(cte.this.this, sqlglot_exp.Select):
                        for ce in list(cte.this.this.expressions or ()):
                            cname = ce.alias or (ce.this.name if isinstance(ce, sqlglot_exp.Alias) else ce.name)
                            if cname:
                                cols_set.add(cname.lower())
                    cte_cols_map[cte_alias.lower()] = cols_set
        except sqlglot.errors.SqlglotError:
            pass

        # Collect column names exposed ONLY by tables/CTEs/derived tables in this
        # SELECT's own FROM/JOIN clause so a SELECT alias sharing an unreferenced
        # base table's column name still resolves in GROUP BY.
        base_cols_lower: Set[str] = set()
        # A derived-table ``*`` whose columns cannot be determined: a SELECT alias
        # might collide with a hidden source column, so no alias is substituted.
        unknown_source_cols: List[bool] = []

        def _collect_from_source_cols(src: Any) -> None:
            if src is None:
                return
            if isinstance(src, sqlglot_exp.Table):
                t_low = src.name.lower()
                if t_low in cte_cols_map:
                    base_cols_lower.update(cte_cols_map[t_low])
                    return
                ts = self._schemas_lower.get(t_low)
                if ts is None and src.db:
                    ts = self._schemas_lower.get(f"{src.db.lower()}.{t_low}")
                if ts is not None:
                    base_cols_lower.update(c.lower() for c in ts.columns)
                return
            if isinstance(src, sqlglot_exp.Subquery):
                t_al: Any = src.args.get("alias")
                if isinstance(t_al, sqlglot_exp.TableAlias) and t_al.columns:
                    base_cols_lower.update(c.name.lower() for c in list(t_al.columns) if c.name)
                    return
                sub_q = src.this
                if isinstance(sub_q, sqlglot_exp.SetOperation):
                    sub_q = sub_q.this
                if isinstance(sub_q, sqlglot_exp.Select):
                    for se in list(sub_q.expressions or ()):
                        if isinstance(se, sqlglot_exp.Star) or (
                            isinstance(se, sqlglot_exp.Column) and isinstance(se.this, sqlglot_exp.Star)
                        ):
                            # ``SELECT *`` / ``t.*``: the column set is the sources' columns.
                            star_before = len(base_cols_lower)
                            inner_from = sub_q.args.get("from_") or sub_q.args.get("from")
                            if inner_from is not None:
                                _collect_from_source_cols(inner_from.this)
                            for ij in list(sub_q.args.get("joins") or ()):
                                _collect_from_source_cols(ij)
                            if len(base_cols_lower) == star_before:
                                unknown_source_cols.append(True)
                            continue
                        cname = se.alias or (se.this.name if isinstance(se, sqlglot_exp.Alias) else se.name)
                        if cname:
                            base_cols_lower.add(cname.lower())
                return
            if isinstance(src, sqlglot_exp.Join):
                _collect_from_source_cols(src.this)
                return
            if isinstance(src, sqlglot_exp.Paren):
                _collect_from_source_cols(src.this)
                for sj in list(src.args.get("joins") or ()):
                    _collect_from_source_cols(sj)

        from_node = ast_node.args.get("from_") or ast_node.args.get("from")
        if from_node is not None:
            _collect_from_source_cols(from_node.this)
        for j_node in list(ast_node.args.get("joins") or ()):
            _collect_from_source_cols(j_node)

        sel_exprs = list(ast_node.expressions or ())
        select_pos_list: List[str] = []
        select_alias_map: Dict[str, str] = {}
        for se in sel_exprs:
            if isinstance(se, sqlglot_exp.Alias):
                raw_s = se.this.sql("sqlite")
                select_pos_list.append(raw_s)
                al_name = se.alias
                if al_name and al_name.lower() not in base_cols_lower and not unknown_source_cols:
                    select_alias_map[al_name.lower()] = raw_s
            else:
                select_pos_list.append(se.sql("sqlite"))

        def _subst_select_aliases(expr_node: Any) -> Any:
            if not select_alias_map:
                return expr_node

            def _tx(n: Any) -> Any:
                if (
                    isinstance(n, sqlglot_exp.Column)
                    and not n.table
                    and n.name.lower() in select_alias_map
                ):
                    try:
                        rep_ast = parse_sql_ast(select_alias_map[n.name.lower()], dialect=Dialect.SQLITE)
                        return sqlglot_exp.Paren(this=rep_ast)
                    except sqlglot.errors.SqlglotError:
                        return n
                return n

            cloned = expr_node.copy()
            # Avoid descending into nested subqueries.
            def _walk(cur: Any) -> Any:
                if isinstance(cur, (sqlglot_exp.Subquery, sqlglot_exp.Select)):
                    return cur
                if isinstance(cur, sqlglot_exp.Column):
                    return _tx(cur)
                if not hasattr(cur, "args"):
                    return cur
                for arg_k, arg_v in list(cur.args.items()):
                    if hasattr(arg_v, "args"):
                        new_v = _walk(arg_v)
                        if new_v is not arg_v:
                            cur.set(arg_k, new_v)
                    elif isinstance(arg_v, list):
                        new_list = [
                            _walk(item) if hasattr(item, "args") else item
                            for item in arg_v
                        ]
                        cur.set(arg_k, new_list)
                return cur

            return _walk(cloned)

        grp_items: List[Tuple[str, str]] = []
        group_node = ast_node.args.get("group")
        if group_node is not None:
            for ge in list(group_node.expressions or ()):
                coll_suffix = ""
                inner_ge = ge
                if isinstance(ge, sqlglot_exp.Collate) and ge.this is not None and ge.expression is not None:
                    coll_suffix = f" COLLATE {ge.expression.sql('sqlite')}"
                    inner_ge = ge.this
                if (
                    isinstance(inner_ge, sqlglot_exp.Literal)
                    and not inner_ge.args.get("is_string")
                    and str(inner_ge.this).isdigit()
                ):
                    pos_i = int(str(inner_ge.this))
                    if 1 <= pos_i <= len(select_pos_list):
                        resolved = select_pos_list[pos_i - 1]
                        if coll_suffix:
                            grp_items.append((f"({resolved}){coll_suffix}", coll_suffix))
                        else:
                            grp_items.append((resolved, ""))
                        continue
                resolved_node = _subst_select_aliases(inner_ge)
                resolved_sql = resolved_node.sql("sqlite")
                if coll_suffix:
                    grp_items.append((f"({resolved_sql}){coll_suffix}", coll_suffix))
                else:
                    grp_items.append((resolved_sql, ""))
        return (from_joins_sql, where_sql, grp_items)

    def _rewrite_sqlite_total_in_sql(self, sql: str, guard_in_subqueries: bool = True) -> str:
        if self.dialect == Dialect.SQLITE:
            # Prefix of every generated column/alias name; extended until it cannot
            # occur in the user's SQL, so a user column named ``__mv_g0`` (or an
            # alias ``__mv_u``) can never be shadowed by or collide with ours.
            mv_ = _fresh_internal_prefix([sql], read=_sqlglot_dialect(self.dialect))

            def _ctx_checked(
                cur_sql: str, cur_toks: Sequence[Any], fn_idx: int
            ) -> Optional[Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]]:
                """Enclosing-SELECT context for a lowering that builds a subquery."""
                return self._sqlite_enclosing_select_context(cur_sql, cur_toks, fn_idx)

            def _sq_var_expr(
                eff_arg: str,
                ctx: Optional[Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]],
                is_samp: bool,
                is_std: bool,
            ) -> str:
                del ctx
                return self._sqlite_exact_stat_sql(
                    eff_arg,
                    is_sample=is_samp,
                    is_stddev=is_std,
                    prefix=mv_,
                )

            def _sq_distinct_agg_expr(
                fn_up: str,
                eff_arg: str,
                ctx: Optional[Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]],
            ) -> str:
                is_samp = fn_up in ("VAR_SAMP", "VARIANCE_SAMP", "STDDEV_SAMP")
                is_std = fn_up in ("STDDEV_POP", "STDDEV", "STD", "STDDEV_SAMP")
                if ctx is None or ctx[0] is None:
                    if fn_up == "BIT_XOR":
                        return f"({eff_arg})"
                    if is_samp:
                        return "NULL"
                    return (
                        f"(CASE WHEN ({eff_arg}) IS NULL "
                        f"OR (typeof({eff_arg}) <> 'integer' AND ((1.0 * ({eff_arg})) - (1.0 * ({eff_arg}))) IS NULL) "
                        f"THEN NULL ELSE 0.0 END)"
                    )
                from_joins_sql, where_sql, grp_items = ctx
                inner_where_parts: List[str] = []
                if where_sql:
                    inner_where_parts.append(f"({where_sql})")
                inner_where_parts.append(f"({eff_arg}) IS NOT NULL")
                inner_where = " AND ".join(inner_where_parts)

                if fn_up == "BIT_XOR":
                    xor_tree = self._sqlite_bit_or_tree(
                        [f"((SUM((({mv_}u.{mv_}dv) >> {b}) & 1) & 1) << {b})" for b in range(64)]
                    )
                    agg_body = f"(CASE WHEN COUNT({mv_}u.{mv_}dv) = 0 THEN NULL ELSE {xor_tree} END)"
                    if grp_items:
                        g_sel = ", ".join(
                            f"({g_expr}) AS {mv_}g{i}" for i, (g_expr, _) in enumerate(grp_items)
                        )
                        g_grp = ", ".join(f"({g_expr})" for g_expr, _ in grp_items)
                        corr_where = " AND ".join(
                            f"({mv_}u.{mv_}g{i} IS ({g_expr}){g_coll})"
                            for i, (g_expr, g_coll) in enumerate(grp_items)
                        )
                        return (
                            f"(SELECT {agg_body} "
                            f"FROM (SELECT {g_sel}, ({eff_arg}) AS {mv_}dv "
                            f"FROM {from_joins_sql} WHERE {inner_where} "
                            f"GROUP BY {g_grp}, ({eff_arg})) AS {mv_}u "
                            f"WHERE {corr_where})"
                        )
                    # Wrap global scalar subquery in CASE WHEN COUNT(*) >= 0 so
                    # COUNT(*) always binds to the immediately enclosing SELECT
                    # (never an outer query) and still guarantees 1-row global
                    # aggregate semantics on an empty table.
                    return (
                        f"(CASE WHEN COUNT(*) >= 0 THEN (SELECT {agg_body} "
                        f"FROM (SELECT DISTINCT ({eff_arg}) AS {mv_}dv "
                        f"FROM {from_joins_sql} WHERE {inner_where}) AS {mv_}u) END)"
                    )

                var_body = self._sqlite_exact_stat_sql(
                    f"{mv_}u.{mv_}dv",
                    is_sample=is_samp,
                    is_stddev=is_std,
                    prefix=mv_,
                )
                if grp_items:
                    g_sel = ", ".join(
                        f"({g_expr}) AS {mv_}g{i}" for i, (g_expr, _) in enumerate(grp_items)
                    )
                    g_grp = ", ".join(f"({g_expr})" for g_expr, _ in grp_items)
                    corr_where = " AND ".join(
                        f"({mv_}u.{mv_}g{i} IS ({g_expr}){g_coll})"
                        for i, (g_expr, g_coll) in enumerate(grp_items)
                    )
                    return (
                        f"(SELECT {var_body} "
                        f"FROM (SELECT {g_sel}, ({eff_arg}) AS {mv_}dv "
                        f"FROM {from_joins_sql} WHERE {inner_where} "
                        f"GROUP BY {g_grp}, ({eff_arg})) AS {mv_}u "
                        f"WHERE {corr_where})"
                    )
                return (
                    f"(CASE WHEN COUNT(*) >= 0 THEN (SELECT {var_body} "
                    f"FROM (SELECT DISTINCT ({eff_arg}) AS {mv_}dv "
                    f"FROM {from_joins_sql} WHERE {inner_where}) AS {mv_}u) END)"
                )

            s_sq = sql
            # Each lowered call is replaced in ``s_sq`` by a placeholder
            # identifier (``{mv_}ph<i>_``) mapped to its fully expanded lowering,
            # so later iterations tokenize only the short placeholder text and
            # never the large lowered CTE trees. Slices of ``s_sq`` reused by a
            # later lowering (its argument, FILTER condition, FROM/WHERE/GROUP BY
            # context) are expanded first, token by token.
            placeholders: Dict[str, str] = {}
            ph_tok_types = (SQLGlotTokenType.VAR, SQLGlotTokenType.IDENTIFIER)

            def _expand_ph(text: str) -> str:
                if not placeholders:
                    return text
                parts: List[str] = []
                pos = 0
                for ptk in _tokenize_sql(text, read=_sqlglot_dialect(self.dialect)):
                    if ptk.token_type in ph_tok_types and ptk.text in placeholders:
                        parts.append(text[pos:ptk.start])
                        parts.append(placeholders[ptk.text])
                        pos = ptk.end + 1
                parts.append(text[pos:])
                return "".join(parts)

            def _expand_ctx(
                ctx: Optional[Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]],
            ) -> Optional[Tuple[Optional[str], Optional[str], List[Tuple[str, str]]]]:
                if ctx is None:
                    return None
                from_joins_sql, where_sql, grp_items = ctx
                return (
                    None if from_joins_sql is None else _expand_ph(from_joins_sql),
                    None if where_sql is None else _expand_ph(where_sql),
                    [(_expand_ph(g_expr), g_coll) for g_expr, g_coll in grp_items],
                )
            sq_fn_targets = {
                "VAR_POP", "VARIANCE", "VARIANCE_POP", "VAR_SAMP", "VARIANCE_SAMP",
                "STDDEV_POP", "STDDEV", "STD", "STDDEV_SAMP",
                "BIT_AND", "BIT_OR", "BIT_XOR", "BOOL_AND", "EVERY", "BOOL_OR",
            }
            while True:
                toks = _tokenize_sql(s_sq, read=_sqlglot_dialect(self.dialect))
                # Pick the deepest-nested (innermost-first, rightmost tie-break)
                # target call so inner FROM/WHERE subqueries are lowered before
                # outer calls slice and copy them.
                best: Optional[Tuple[int, int, str, int, int, Optional[str]]] = None
                p_depth = 0
                for idx in range(len(toks)):
                    tk = toks[idx]
                    tt = tk.token_type
                    if tt == SQLGlotTokenType.L_PAREN:
                        p_depth += 1
                        continue
                    if tt == SQLGlotTokenType.R_PAREN:
                        p_depth = max(0, p_depth - 1)
                        continue
                    if idx >= len(toks) - 2:
                        continue
                    fn_up = tk.text.upper()
                    if not (
                        fn_up in sq_fn_targets
                        and (idx == 0 or toks[idx - 1].token_type != SQLGlotTokenType.DOT)
                        and toks[idx + 1].token_type == SQLGlotTokenType.L_PAREN
                    ):
                        continue
                    # Skip CTE column-list headers like `WITH every(a, b) AS (...)`.
                    if idx > 0 and toks[idx - 1].token_type in (
                        SQLGlotTokenType.WITH,
                        SQLGlotTokenType.RECURSIVE,
                    ):
                        continue
                    depth = 0
                    rp_idx = -1
                    for j in range(idx + 1, len(toks)):
                        if toks[j].token_type == SQLGlotTokenType.L_PAREN:
                            depth += 1
                        elif toks[j].token_type == SQLGlotTokenType.R_PAREN:
                            depth -= 1
                            if depth == 0:
                                rp_idx = j
                                break
                    if rp_idx == -1:
                        continue
                    if (
                        rp_idx + 2 < len(toks)
                        and toks[rp_idx + 1].token_type == SQLGlotTokenType.ALIAS
                        and (
                            toks[rp_idx + 2].token_type == SQLGlotTokenType.L_PAREN
                            or toks[rp_idx + 2].text.upper() in ("MATERIALIZED", "NOT")
                        )
                    ):
                        continue

                    end_idx = rp_idx
                    filter_cond: Optional[str] = None
                    if (
                        rp_idx + 3 < len(toks)
                        and toks[rp_idx + 1].text.upper() == "FILTER"
                        and toks[rp_idx + 2].token_type == SQLGlotTokenType.L_PAREN
                        and toks[rp_idx + 3].token_type == SQLGlotTokenType.WHERE
                    ):
                        f_depth = 0
                        f_rp = -1
                        for fj in range(rp_idx + 2, len(toks)):
                            if toks[fj].token_type == SQLGlotTokenType.L_PAREN:
                                f_depth += 1
                            elif toks[fj].token_type == SQLGlotTokenType.R_PAREN:
                                f_depth -= 1
                                if f_depth == 0:
                                    f_rp = fj
                                    break
                        if f_rp != -1:
                            filter_cond = s_sq[toks[rp_idx + 3].end + 1 : toks[f_rp].start].strip()
                            end_idx = f_rp

                    # Leave window functions (OVER (...)) untouched.
                    # (inline ``OVER (...)`` and named ``OVER w``)
                    if end_idx + 1 < len(toks) and toks[end_idx + 1].text.upper() == "OVER":
                        raise UnsupportedMaterializedViewError(
                            f"{fn_up}(...) OVER (...) is not supported on SQLite: it has no {fn_up} "
                            "aggregate (matview emulates only the plain grouped/global aggregate forms), "
                            "so it cannot be used as a window function."
                        )

                    cand = (p_depth, idx, fn_up, rp_idx, end_idx, filter_cond)
                    if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                        best = cand

                if best is None:
                    break
                _, idx, fn_up, rp_idx, end_idx, filter_cond = best
                tk = toks[idx]
                is_distinct = (
                    idx + 2 < rp_idx
                    and toks[idx + 2].token_type == SQLGlotTokenType.DISTINCT
                )
                is_explicit_all = (
                    idx + 2 < rp_idx
                    and toks[idx + 2].token_type == SQLGlotTokenType.ALL
                )
                if is_distinct or is_explicit_all:
                    inner_arg = s_sq[toks[idx + 2].end + 1 : toks[rp_idx].start].strip()
                else:
                    inner_arg = s_sq[toks[idx + 1].end + 1 : toks[rp_idx].start].strip()
                inner_arg = _expand_ph(inner_arg)
                if filter_cond:
                    filter_cond = _expand_ph(filter_cond)
                eff_arg = (
                    f"(CASE WHEN ({filter_cond}) THEN ({inner_arg}) ELSE NULL END)"
                    if filter_cond
                    else inner_arg
                )

                if is_distinct and fn_up in (
                    "VAR_POP", "VARIANCE", "VARIANCE_POP", "VAR_SAMP", "VARIANCE_SAMP",
                    "STDDEV_POP", "STDDEV", "STD", "STDDEV_SAMP",
                    "BIT_XOR",
                ):
                    ctx = _expand_ctx(_ctx_checked(s_sq, toks, idx))
                    rep = _sq_distinct_agg_expr(fn_up, eff_arg, ctx)
                elif fn_up in ("VAR_POP", "VARIANCE", "VARIANCE_POP"):
                    ctx = _expand_ctx(_ctx_checked(s_sq, toks, idx))
                    rep = _sq_var_expr(eff_arg, ctx, False, False)
                elif fn_up in ("VAR_SAMP", "VARIANCE_SAMP"):
                    ctx = _expand_ctx(_ctx_checked(s_sq, toks, idx))
                    rep = _sq_var_expr(eff_arg, ctx, True, False)
                elif fn_up in ("STDDEV_POP", "STDDEV", "STD"):
                    ctx = _expand_ctx(_ctx_checked(s_sq, toks, idx))
                    rep = _sq_var_expr(eff_arg, ctx, False, True)
                elif fn_up == "STDDEV_SAMP":
                    ctx = _expand_ctx(_ctx_checked(s_sq, toks, idx))
                    rep = _sq_var_expr(eff_arg, ctx, True, True)
                elif fn_up == "BIT_AND":
                    rep = self._sqlite_bit_or_tree([f"(MIN((({eff_arg}) >> {b}) & 1) << {b})" for b in range(64)])
                elif fn_up == "BIT_OR":
                    rep = self._sqlite_bit_or_tree([f"(MAX((({eff_arg}) >> {b}) & 1) << {b})" for b in range(64)])
                elif fn_up == "BIT_XOR":
                    rep = self._sqlite_bit_or_tree([f"((SUM((({eff_arg}) >> {b}) & 1) & 1) << {b})" for b in range(64)])
                elif fn_up in ("BOOL_AND", "EVERY"):
                    rep = f"(CASE WHEN COUNT({eff_arg}) = 0 THEN NULL WHEN MIN(CASE WHEN ({eff_arg}) IS NULL THEN NULL WHEN ({eff_arg}) THEN 1 ELSE 0 END) = 1 THEN 1 ELSE 0 END)"
                else:
                    rep = f"(CASE WHEN COUNT({eff_arg}) = 0 THEN NULL WHEN MAX(CASE WHEN ({eff_arg}) IS NULL THEN NULL WHEN ({eff_arg}) THEN 1 ELSE 0 END) = 1 THEN 1 ELSE 0 END)"
                ph = f"{mv_}ph{len(placeholders)}_"
                placeholders[ph] = rep
                s_sq = s_sq[: tk.start] + ph + s_sq[toks[end_idx].end + 1 :]
            return _expand_ph(s_sq)

        # Non-SQLite dialects
        s = sql
        toks = _tokenize_sql(s, read=_sqlglot_dialect(self.dialect))
        idx = 0
        while idx < len(toks) - 2:
            tk = toks[idx]
            if tk.text.upper() == "TOTAL" and toks[idx + 1].token_type == SQLGlotTokenType.L_PAREN:
                depth = 0
                rp_idx = -1
                for j in range(idx + 1, len(toks)):
                    if toks[j].token_type == SQLGlotTokenType.L_PAREN:
                        depth += 1
                    elif toks[j].token_type == SQLGlotTokenType.R_PAREN:
                        depth -= 1
                        if depth == 0:
                            rp_idx = j
                            break
                if rp_idx != -1:
                    inner_arg = s[toks[idx + 1].end + 1 : toks[rp_idx].start].strip()
                    rep = f"COALESCE(1.0 * SUM({inner_arg}), 0.0)"
                    s = s[: tk.start] + rep + s[toks[rp_idx].end + 1 :]
                    toks = _tokenize_sql(s, read=_sqlglot_dialect(self.dialect))
                    idx = 0
                    continue
            idx += 1

        if self.dialect == Dialect.MYSQL:
            if self.engine_version.is_mariadb and guard_in_subqueries:
                s = guard_mariadb_in_subqueries(s, self._native_aggregate_names())
            # Full outer join lowering via sqlglot AST
            try:
                sel_ast = parse_sql_ast(s.strip(), dialect=Dialect.MYSQL)
            except sqlglot.errors.SqlglotError:
                sel_ast = None
            if (
                isinstance(sel_ast, sqlglot_exp.Select)
                and sel_ast.args.get("joins")
                and len(sel_ast.args["joins"]) == 1
                and not sel_ast.args.get("group")
                and not sel_ast.args.get("having")
                and not sel_ast.args.get("where")
            ):
                j0 = sel_ast.args["joins"][0]
                from_node = sel_ast.args.get("from_") or sel_ast.args.get("from")
                if j0.side.upper() == "FULL" and from_node and j0.args.get("on"):
                    from_t = from_node.this.sql("mysql")
                    j0_t = j0.this.sql("mysql")
                    on_s = j0.args["on"].sql("mysql")
                    sel_s = ", ".join(e.sql("mysql") for e in sel_ast.expressions)
                    lhs_col = j0.args["on"].expressions[0].sql("mysql") if j0.args["on"].expressions else j0.args["on"].sql("mysql").split("=")[0].strip()
                    s = (
                        f"SELECT {sel_s} FROM {from_t} LEFT JOIN {j0_t} ON {on_s} "
                        f"UNION ALL "
                        f"SELECT {sel_s} FROM {from_t} RIGHT JOIN {j0_t} ON {on_s} "
                        f"WHERE {lhs_col} IS NULL"
                    )
        return s

