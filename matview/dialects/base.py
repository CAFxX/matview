"""Shared dialect helpers, identifier quoting, storage type inference, and DDL creation."""

from __future__ import annotations

import functools
import hashlib
import re
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType

from .. import key_collation
from .._host import MixinHost
from ..engines import (
    AggFunc,
    Dialect,
    EngineSubdialect,
    MaintenanceStrategy,
    UnsupportedMaterializedViewError,
    _sqlglot_dialect,
)
from ..scope_resolver import BASE as SCOPE_BASE, CONFLICT as SCOPE_CONFLICT, ScopeResolver
from ..sqlite_expression import UnfaithfulReading
from ..sqlite_trigger_affinity import (
    AffinityUnresolved,
    Carried,
    CarriedColumn,
    EmptyListTest,
    ExpressionTooLarge,
    exact_comparisons,
)
from ..logical_ir import ColumnDef, JoinSpec, SelectItem, TableSchema, ViewSpec
from ..sql_frontend import (
    _find_top_level_token,
    _is_plain_ascii_identifier,
    _is_simple_column_expr,
    _is_untyped_null_expr,
    _is_word_or_ident_token,
    _parse_single_agg_expr,
    _sanitize_ident,
    _set_operation_arm_tree,
    _split_top_level,
    _sqlite_column_affinity,
    _sqlite_type_affinity,
    _strip_outer_ident_quotes,
    _tokenize_sql,
    _unquote_ident,
    _unwrap_outer_parens,
    _unwrap_pg_catalog_agg_node,
    parse_sql_ast,
    pg_collation_ref,
    pg_type_ref,
    quote_sql_identifier,
)
from ..sql_type_text import (
    collapse_type_spacing,
    collation_clause_name,
    drop_charset_clauses,
    find_type_word,
    has_quoted_identifier,
    parse_type_text,
    split_array_suffix,
    split_trailing_collate,
    trailing_collation_name,
    type_base_upper,
    type_head_word,
    type_text_words,
    unwrap_generic_array_type,
)


_ASCII_IDENT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _ascii_ident_runs(name: str) -> str:
    """`name` with each run of characters outside ``[A-Za-z0-9_]`` replaced by one ``_``."""
    out: List[str] = []
    in_run = False
    for ch in name:
        if ch in _ASCII_IDENT_CHARS:
            out.append(ch)
            in_run = False
        elif not in_run:
            out.append("_")
            in_run = True
    return "".join(out)


_APPROX_NUMERIC_WORDS = frozenset({"FLOAT", "FLOAT4", "FLOAT8", "DOUBLE", "REAL"})
_INTEGER_TYPE_WORDS = frozenset({
    "TINYINT", "UTINYINT", "SMALLINT", "USMALLINT", "MEDIUMINT", "UMEDIUMINT",
    "INTEGER", "INT", "UINT", "INT2", "INT4", "INT8", "BIGINT", "UBIGINT",
    "SMALLSERIAL", "SERIAL", "SERIAL2", "SERIAL4", "SERIAL8", "BIGSERIAL",
})
_BIGINT_TYPE_WORDS = frozenset({"BIGINT", "INT8", "BIGSERIAL", "SERIAL8"})
_DECIMAL_TYPE_WORDS = frozenset({"DECIMAL", "NUMERIC", "DEC", "FIXED"})
_DECIMAL_NUMERIC_WORDS = frozenset({"DECIMAL", "NUMERIC"})

_PG_INTEGER_TYPE_NAMES = frozenset({
    "SMALLINT", "INTEGER", "INT", "INT2", "INT4", "INT8", "BIGINT",
    "SMALLSERIAL", "SERIAL", "SERIAL2", "SERIAL4", "SERIAL8", "BIGSERIAL",
})
# Types a DISTINCT-aggregate value table cannot index (error 1170): its primary key
# holds the value whole. (TEXT is stored as VARCHAR(191) there instead.)
_MYSQL_UNINDEXABLE_ARGUMENT_TYPES = frozenset({"TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB", "TINYTEXT", "MEDIUMTEXT", "LONGTEXT"})
_MYSQL_INTEGER_TYPE_NAMES = frozenset({"TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT"})
_MYSQL_NUMERIC_MODIFIERS = frozenset({(), ("UNSIGNED",), ("ZEROFILL",), ("UNSIGNED", "ZEROFILL")})


def _simple_type_shape(
    type_text: str, dialect: Dialect
) -> Optional[Tuple[str, Tuple[str, ...], Optional[Tuple[int, ...]]]]:
    """``(NAME, (MODIFIER, ...), (int arg, ...) or None)`` for a type text of the
    shape ``<one bare word> [ ( <unsigned int> [, ...] ) ] [ <bare words> ]``:
    ``("INT", ("UNSIGNED",), (11,))`` for ``int(11) unsigned``. None for any other
    shape (qualified or quoted name, non-integer argument, array, COLLATE)."""
    tt = parse_type_text(type_text, dialect)
    if tt is None or not tt.plain_head or tt.qualified or tt.array_dims or tt.collation is not None:
        return None
    if tt.params is not None and (len(tt.head_words) != 1 or not tt.params_are_ints):
        return None
    words = tt.words
    params = None if tt.params is None else tuple(tt.param_int(i) or 0 for i in range(len(tt.params)))
    return words[0], words[1:], params


def _mysql_int_shape(type_text: str, names: FrozenSet[str]) -> Optional[Tuple[str, bool, bool]]:
    """``(NAME, unsigned, zerofill)`` for a MySQL integer type text
    ``<name> [ ( <width> ) ] [ UNSIGNED ] [ ZEROFILL ]`` whose name is in `names`."""
    shape = _simple_type_shape(type_text, Dialect.MYSQL)
    if shape is None or shape[0] not in names or shape[1] not in _MYSQL_NUMERIC_MODIFIERS:
        return None
    if shape[2] is not None and len(shape[2]) != 1:
        return None
    return shape[0], "UNSIGNED" in shape[1], "ZEROFILL" in shape[1]

# First MySQL release series whose GROUP BY / DISTINCT integer-key result types
# follow the temporary-table rule (INT below a display length of 10). Measured
# natively on 8.4, 9.7, 26.7 and 26.10 (test_native_result_types.py); older
# series keep the plain-projection typing.
_MYSQL_GROUP_KEY_TYPE_FROM = (8, 4)

_MYSQL_CHAR_TYPE_HEADS = frozenset({
    ("VARCHAR",), ("CHAR",), ("CHARACTER", "VARYING"), ("CHARACTER",), ("NVARCHAR",), ("NCHAR",),
})


def _mysql_int_like_shape(type_text: str) -> Optional[Tuple[str, bool, Optional[int]]]:
    """``(NAME, unsigned, width)`` for a MySQL type text ``<name> [ ( <n> ) ]
    [ UNSIGNED | ZEROFILL ...]`` (the shape of the integer, BOOL, YEAR and BIT
    types), or None for any other shape."""
    shape = _simple_type_shape(type_text, Dialect.MYSQL)
    if shape is None or any(w not in ("UNSIGNED", "ZEROFILL") for w in shape[1]):
        return None
    if shape[2] is not None and len(shape[2]) != 1:
        return None
    return shape[0], "UNSIGNED" in shape[1], (shape[2][0] if shape[2] is not None else None)


def _pg_collation_key(coll_clause: str) -> str:
    """A ``COLLATE <name>`` clause's name for equality checks: ``"C"`` for both
    ``COLLATE "C"`` and ``COLLATE pg_catalog."C"`` (an unquoted ``pg_catalog``
    qualifier is dropped). A clause of another shape keys as its whole text."""
    parts = collation_clause_name(coll_clause, Dialect.POSTGRES)
    if parts is None:
        return collapse_type_spacing(coll_clause, Dialect.POSTGRES)
    if len(parts) == 2 and not parts[0][2] and parts[0][1].upper() == "PG_CATALOG":
        parts = parts[1:]
    return ".".join(part[0] for part in parts)


def _plain_decimal_parts(number: str) -> Optional[Tuple[str, str]]:
    """``(integer digits, fraction digits)`` of a numeric-literal token value of the
    shape ``<digits>.<digits?>`` (no sign or exponent), else None."""
    int_part, dot, frac_part = number.partition(".")
    if dot != "." or not int_part.isdigit() or (frac_part != "" and not frac_part.isdigit()):
        return None
    return int_part, frac_part


def _group_by_position(group_expr: str, dialect: Dialect) -> Optional[int]:
    """The position of a ``GROUP BY <n>`` item (one unsigned integer literal token), or None."""
    toks = _raw_select_tokens(group_expr, dialect)
    if len(toks) != 1 or toks[0].token_type != SQLGlotTokenType.NUMBER or not toks[0].text.isdecimal():
        return None
    return int(toks[0].text)


def _integer_literal_value(value: str) -> Optional[int]:
    """The value of a numeric literal's text when it is an optionally signed
    run of decimal digits (``42``, ``-7``), else None (``1.5``, ``1e3``)."""
    digits = value[1:] if value[:1] in ("+", "-") else value
    return int(value) if digits.isdecimal() else None


@functools.lru_cache(maxsize=256)
def _raw_select_tokens(sql: str, dialect: Dialect) -> Tuple[Any, ...]:
    """The sqlglot tokens of a view's SELECT text (cached; never mutated)."""
    try:
        return tuple(_tokenize_sql(sql, read=dialect, commands=False))
    except sqlglot.errors.SqlglotError:
        return ()


class DialectBaseMixin(MixinHost):
    _PG_PSEUDOTYPE_BASE_NAMES: FrozenSet[str] = frozenset(
        {
            "RECORD",
            "_RECORD",
            "VOID",
            "ANY",
            "ANYELEMENT",
            "ANYARRAY",
            "ANYNONARRAY",
            "ANYENUM",
            "ANYRANGE",
            "ANYMULTIRANGE",
            "ANYCOMPATIBLE",
            "ANYCOMPATIBLEARRAY",
            "ANYCOMPATIBLENONARRAY",
            "ANYCOMPATIBLERANGE",
            "ANYCOMPATIBLEMULTIRANGE",
            "CSTRING",
            "INTERNAL",
            "TRIGGER",
            "EVENT_TRIGGER",
            "OPAQUE",
            "PG_DDL_COMMAND",
            "LANGUAGE_HANDLER",
            "FDW_HANDLER",
            "TABLE_AM_HANDLER",
            "INDEX_AM_HANDLER",
            "TSM_HANDLER",
        }
    )

    @classmethod
    def _is_pg_pseudotype(cls, data_type: Optional[str]) -> bool:
        """True when ``data_type`` names a PostgreSQL pseudo-type (such as
        ``record``, ``record[]``, ``_record``, or ``void``) that PostgreSQL
        forbids as a table or view column."""
        if not data_type:
            return False
        tt = parse_type_text(data_type.strip(), Dialect.POSTGRES)
        if tt is None or tt.modifiers or tt.array_sized or not tt.flat_params:
            return False
        parts = [t for t in tt.head_tokens if t.token_type != SQLGlotTokenType.DOT]
        if len(parts) == 2:
            # Optional pg_catalog. or "pg_catalog". schema prefix (quoted
            # "PG_CATALOG" is a distinct schema, not the built-in catalog).
            schema = parts.pop(0)
            if schema.token_type == SQLGlotTokenType.IDENTIFIER:
                if schema.text != "pg_catalog":
                    return False
            elif schema.text.upper() != "PG_CATALOG":
                return False
        if len(parts) != 1:
            return False
        name = parts[0].text
        if parts[0].token_type == SQLGlotTokenType.IDENTIFIER and name != name.lower():
            # Built-in PostgreSQL pseudo-types are all lowercase identifiers:
            # `"record"` / `"any"` / `"void"` name the pseudo-type, whereas
            # `"RECORD"` (uppercase quoted) is a distinct user identifier.
            return False
        return name.upper() in cls._PG_PSEUDOTYPE_BASE_NAMES

    def _bounded_ident(self, prefix: str, stem: str, suffix: str = "", max_len: int = 62) -> str:
        # PostgreSQL folds an unquoted name, so a generated object name never
        # carries an upper-case letter (the hash keeps "UP" and "up" apart).
        needs_sanitize = (
            not stem
            or any(ch not in _ASCII_IDENT_CHARS for ch in stem)
            or (self.dialect == Dialect.POSTGRES and any("A" <= ch <= "Z" for ch in stem))
        )
        safe_stem = _ascii_ident_runs(stem).strip("_").lower() if needs_sanitize else stem
        if needs_sanitize and not safe_stem:
            safe_stem = "v"
        full = f"{prefix}{safe_stem}{suffix}"
        if not needs_sanitize and len(full) <= max_len:
            return full
        # Hash the raw `stem` so sanitized identifiers (e.g. "sales summary" vs
        # "sales_summary" vs "Sales Summary") and truncated names never collide.
        h = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:8]
        avail = max_len - len(prefix) - len(suffix) - 9
        if avail >= 1:
            return f"{prefix}{safe_stem[:avail]}_{h}{suffix}"
        if len(prefix) + 8 + len(suffix) <= max_len:
            return f"{prefix}{h}{suffix}"
        full_h = hashlib.sha1(f"{prefix}{stem}{suffix}".encode("utf-8")).hexdigest()[:8]
        p_avail = max(1, max_len - len(suffix) - 9)
        return f"{prefix[:p_avail]}_{full_h}{suffix}"[:max_len]

    def _bound_helper_col(
        self, prefix: str, safe_id: str, suffix: str = "", max_len: Optional[int] = None
    ) -> str:
        """Keep a sanitized helper column name verbatim when it fits within the
        target engine's identifier limit (63 UTF-8 bytes on PostgreSQL, 64 on
        MySQL/MariaDB, unbounded on SQLite); hash the tail via ``_bounded_ident``
        only when it would overflow."""
        full = f"{prefix}{safe_id}{suffix}"
        if max_len is None:
            if self.dialect == Dialect.POSTGRES:
                max_len = 63
            elif self.dialect == Dialect.MYSQL:
                max_len = 64
            else:
                return full
        if len(full.encode("utf-8")) <= max_len:
            return full
        return self._bounded_ident(prefix, safe_id, suffix, max_len=max_len)

    def _backing_table_name(self) -> str:
        p = self.object_prefix if self.object_prefix else "__matview_"
        return self._bounded_ident(f"{p}store_", self.logical_view_name)

    def _bound_user_index_name(self, idx_name: str) -> str:
        """Keep a user-supplied index name verbatim when it fits within the
        target engine's identifier limit; otherwise hash-truncate deterministically."""
        if self.dialect == Dialect.POSTGRES:
            max_bytes = 63
            if len(idx_name.encode("utf-8")) <= max_bytes:
                return idx_name
            h = hashlib.sha1(idx_name.encode("utf-8")).hexdigest()[:8]
            suffix = f"_{h}"
            budget = max_bytes - len(suffix.encode("utf-8"))
            prefix_chars: List[str] = []
            used = 0
            for ch in idx_name:
                ch_b = len(ch.encode("utf-8"))
                if used + ch_b > budget:
                    break
                prefix_chars.append(ch)
                used += ch_b
            return "".join(prefix_chars) + suffix
        if self.dialect == Dialect.MYSQL:
            max_chars = 64
            if len(idx_name) <= max_chars:
                return idx_name
            h = hashlib.sha1(idx_name.encode("utf-8")).hexdigest()[:8]
            suffix = f"_{h}"
            return idx_name[: max_chars - len(suffix)] + suffix
        return idx_name

    # --- SQLite table options: WITHOUT ROWID / STRICT ------------------------------
    # A rowid table with a non-alias PRIMARY KEY stores each row twice (table b-tree and
    # PK index) and pays two b-tree writes per row; WITHOUT ROWID stores it once, in the
    # PK b-tree. It loses for wide rows (SQLite documents roughly 1/20 of a page) and
    # needs a PRIMARY KEY. No SQL matview generates reads the rowid of a matview-owned
    # table (docs/design-sqlite-strict.md), so the rule is structural and performance
    # driven. Measured (scripts/bench_bulk.py, sqlite3 3.46, 20k rows): grouped
    # aggregates -9% to -26% total statement time, join/projection views within noise;
    # a stand-alone row-width sweep shows WITHOUT ROWID winning to ~64 payload bytes,
    # even around 150 and losing from ~300.
    _SQLITE_WOR_MAX_ROW_BYTES = 128
    _SQLITE_UNBOUNDED_BYTES = 32  # TEXT / BLOB / ANY / unknown declared types
    _SQLITE_FIXED_TYPES = frozenset(
        {"INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "REAL", "DOUBLE", "FLOAT",
         "NUMERIC", "DECIMAL", "BOOLEAN", "DATE", "DATETIME", "TIMESTAMP"}
    )
    # Columns whose value type is fixed by construction (counters maintained by +/-1
    # arithmetic): the only INTEGER columns that may be STRICT without provenance.
    _SQLITE_STRICT_COUNTER_NAMES = frozenset({
        "__mv_row_count", "__mv_fold_dirty", "__mv_ref_cnt",
        "__mv_global_id", "__mv_branch_id", "__ref_cnt",
    })
    _SQLITE_STRICT_COUNTER_PREFIXES = ("__mv_cnt_", "__mv_acnt_", "__mv_tcnt_")
    _SQLITE_TABLE_CONSTRAINT_TOKENS = frozenset({
        SQLGlotTokenType.PRIMARY_KEY,
        SQLGlotTokenType.CONSTRAINT,
        SQLGlotTokenType.UNIQUE,
        SQLGlotTokenType.FOREIGN_KEY,
    })
    _SQLITE_TABLE_CONSTRAINT_WORDS = frozenset({
        "PRIMARY", "CONSTRAINT", "UNIQUE", "CHECK", "FOREIGN",
    })

    @classmethod
    def _is_sqlite_strict_counter_col(cls, name: str) -> bool:
        low = name.lower()
        return low in cls._SQLITE_STRICT_COUNTER_NAMES or any(
            low.startswith(pref) for pref in cls._SQLITE_STRICT_COUNTER_PREFIXES
        )

    @classmethod
    def _sqlite_parse_col_def_line(
        cls, line_s: str
    ) -> Optional[Tuple[str, str, str, bool, str, List[Any]]]:
        """Parse one SQLite column definition into
        ``(raw_ident_sql, name, base_type, has_type_args, rest_sql, tail_tokens)``."""
        toks = _tokenize_sql(line_s, read="sqlite")
        if len(toks) < 2:
            return None
        first = toks[0]
        if first.token_type in cls._SQLITE_TABLE_CONSTRAINT_TOKENS or (
            first.token_type != SQLGlotTokenType.IDENTIFIER
            and first.text.upper() in cls._SQLITE_TABLE_CONSTRAINT_WORDS
        ):
            return None
        type_tok = toks[1]
        type_words = type_tok.text.split()
        # SQLite type names are identifiers (`UUID4`, `my_type`), not only letters.
        if not (type_words and all(w.isidentifier() for w in type_words)):
            return None
        raw_ident_sql = line_s[first.start : first.end + 1]
        name = first.text
        base = " ".join(w.upper() for w in type_words)
        rest = line_s[type_tok.end + 1 :]
        has_type_args = False
        tail_idx = 2
        if len(toks) > 2 and toks[2].token_type == SQLGlotTokenType.L_PAREN:
            depth = 0
            for i in range(2, len(toks)):
                if toks[i].token_type == SQLGlotTokenType.L_PAREN:
                    depth += 1
                elif toks[i].token_type == SQLGlotTokenType.R_PAREN:
                    depth -= 1
                    if depth == 0:
                        has_type_args = True
                        tail_idx = i + 1
                        break
        return raw_ident_sql, name, base, has_type_args, rest, toks[tail_idx:]

    @staticmethod
    def _extract_table_pk_cols(line_s: str, *, dialect: Dialect) -> Optional[List[str]]:
        """If ``line_s`` is a table-level ``PRIMARY KEY (...)`` constraint, return its column names."""
        toks = _tokenize_sql(line_s, read=_sqlglot_dialect(dialect))
        if not toks:
            return None
        lp_idx: Optional[int] = None
        if toks[0].token_type == SQLGlotTokenType.PRIMARY_KEY and len(toks) > 1 and toks[1].token_type == SQLGlotTokenType.L_PAREN:
            lp_idx = 1
        elif (
            len(toks) >= 3
            and toks[0].token_type != SQLGlotTokenType.IDENTIFIER
            and toks[0].text.upper() == "PRIMARY"
            and toks[1].token_type != SQLGlotTokenType.IDENTIFIER
            and toks[1].text.upper() == "KEY"
            and toks[2].token_type == SQLGlotTokenType.L_PAREN
        ):
            lp_idx = 2
        if lp_idx is None:
            return None
        depth = 0
        rp_idx: Optional[int] = None
        for i in range(lp_idx, len(toks)):
            if toks[i].token_type == SQLGlotTokenType.L_PAREN:
                depth += 1
            elif toks[i].token_type == SQLGlotTokenType.R_PAREN:
                depth -= 1
                if depth == 0:
                    rp_idx = i
                    break
        if rp_idx is None:
            return None
        inner = line_s[toks[lp_idx].end + 1 : toks[rp_idx].start]
        return [
            _strip_outer_ident_quotes(c.strip())
            for c in _split_top_level(inner, ",", dialect=dialect)
            if c.strip()
        ]

    @staticmethod
    def _tokens_contain_primary_key(toks: Sequence[Any]) -> bool:
        for i, tok in enumerate(toks):
            if tok.token_type == SQLGlotTokenType.PRIMARY_KEY:
                return True
            if (
                i + 1 < len(toks)
                and tok.token_type != SQLGlotTokenType.IDENTIFIER
                and tok.text.upper() == "PRIMARY"
                and toks[i + 1].token_type != SQLGlotTokenType.IDENTIFIER
                and toks[i + 1].text.upper() == "KEY"
            ):
                return True
        return False

    @classmethod
    def _sqlite_parse_col_defs(
        cls, col_defs_sql: Sequence[str]
    ) -> Tuple[List[Tuple[str, str, str]], List[str], bool]:
        """(columns as (name, declared base type, rest), primary key columns, has AUTOINCREMENT)."""
        cols: List[Tuple[str, str, str]] = []
        pks: List[str] = []
        autoinc = False
        for line in col_defs_sql:
            line_s = line.strip()
            pk_cols = cls._extract_table_pk_cols(line_s, dialect=Dialect.SQLITE)
            if pk_cols is not None:
                pks = pk_cols
                continue
            toks = _tokenize_sql(line_s, read="sqlite")
            if not toks:
                continue
            if toks[0].token_type in cls._SQLITE_TABLE_CONSTRAINT_TOKENS or (
                toks[0].token_type != SQLGlotTokenType.IDENTIFIER
                and toks[0].text.upper() in cls._SQLITE_TABLE_CONSTRAINT_WORDS
            ):
                continue
            if any(
                t.token_type == SQLGlotTokenType.AUTO_INCREMENT
                or (t.token_type != SQLGlotTokenType.IDENTIFIER and t.text.upper() == "AUTOINCREMENT")
                for t in toks
            ):
                autoinc = True
            parsed = cls._sqlite_parse_col_def_line(line_s)
            if parsed is None:
                continue
            _raw_ident, name, base, _has_args, rest, tail_toks = parsed
            cols.append((name, base, rest))
            if not pks and cls._tokens_contain_primary_key(tail_toks):
                pks = [name]
        return cols, pks, autoinc

    def _sqlite_row_width_estimate(self, cols: Sequence[Tuple[str, str, str]]) -> int:
        width = 0
        for _name, base, rest in cols:
            if base in self._SQLITE_FIXED_TYPES:
                width += 8
                continue
            rtoks = _tokenize_sql(rest, read="sqlite")
            if (
                base in ("VARCHAR", "CHAR")
                and len(rtoks) >= 2
                and rtoks[0].token_type == SQLGlotTokenType.L_PAREN
                and rtoks[1].token_type == SQLGlotTokenType.NUMBER
                and rtoks[1].text.isdigit()
            ):
                width += min(int(rtoks[1].text), 4 * self._SQLITE_UNBOUNDED_BYTES)
            else:
                width += self._SQLITE_UNBOUNDED_BYTES
        return width

    def _sqlite_rowid_reason(
        self,
        cols: Sequence[Tuple[str, str, str]],
        pks: Sequence[str],
        autoinc: bool,
        pk_cols: Optional[Sequence[str]] = None,
    ) -> str:
        """Why the table keeps its rowid, or "" when it can be WITHOUT ROWID: it needs a NOT NULL
        PRIMARY KEY that is not already the rowid (a single `INTEGER PRIMARY KEY` is the rowid, so
        there is no second b-tree to save), no AUTOINCREMENT and narrow rows."""
        if pk_cols:
            pks = list(pk_cols)
        if not pks:
            return "it has no PRIMARY KEY"
        if autoinc:
            return "it uses AUTOINCREMENT"
        by_name = {c[0].lower(): c for c in cols}
        pk_defs = [by_name.get(p.lower()) for p in pks]
        if any(d is None or "NOT NULL" not in d[2].upper() for d in pk_defs):
            return "a PRIMARY KEY column is nullable"
        first = pk_defs[0]
        if len(pks) == 1 and first is not None and first[1] == "INTEGER":
            return "its INTEGER PRIMARY KEY already is the rowid"
        width = self._sqlite_row_width_estimate(cols)
        if width > self._SQLITE_WOR_MAX_ROW_BYTES:
            return (
                f"its rows are wide (estimated {width} bytes > {self._SQLITE_WOR_MAX_ROW_BYTES}: "
                f"WITHOUT ROWID loses on wide rows)"
            )
        return ""

    def _sqlite_strict_columns(
        self, col_defs_sql: Sequence[str], cols: Sequence[Tuple[str, str, str]]
    ) -> Tuple[Optional[List[str]], List[str]]:
        """STRICT column definitions, or (None, reasons) when any column's value type is not provable.

        STRICT raises on a wrong-typed value, and an error inside a maintenance trigger aborts
        the user's DML, so a column is only declared with a STRICT type when the plan fixes the
        type of every value it will ever hold: BLOB (no affinity, any value) -> ANY (same
        semantics); maintained counters and COUNT outputs -> INTEGER; `__mv_pk` -> TEXT. Accumulators
        (`__mv_sum_*`, `__mv_m2_*`, ...) are NOT provable: SQLite lets a REAL or INTEGER source column
        hold TEXT, which a SUM/AVG then folds into the accumulator, so a STRICT REAL/INTEGER accumulator
        would reject the user's legal write. Such a table stays non-STRICT (announced). A column that has the
        affinity of a column of the view (declared by ``_sqlite_declare_result_columns``) is STRICT only over STRICT sources
        (``_sqlite_strict_result_types``: the base column holds nothing but that type); over any other table a STRICT ANY would
        lose the affinity a filter on the view needs and a STRICT TEXT would reject a legal write, so that table is not STRICT."""
        provable_ints = {n.lower() for n in getattr(self, "_sqlite_provable_int_cols", ())}
        strict_results = self._sqlite_strict_result_types
        by_name = {c[0]: c for c in cols}
        out: List[str] = []
        reasons: List[str] = []
        for line in col_defs_sql:
            line_s = line.strip()
            parsed = self._sqlite_parse_col_def_line(line_s)
            if parsed is None:
                toks = _tokenize_sql(line_s, read="sqlite")
                is_table_constraint = bool(toks) and (
                    toks[0].token_type in self._SQLITE_TABLE_CONSTRAINT_TOKENS
                    or (
                        toks[0].token_type != SQLGlotTokenType.IDENTIFIER
                        and toks[0].text.upper() in self._SQLITE_TABLE_CONSTRAINT_WORDS
                    )
                )
                if not is_table_constraint:
                    # Fail closed: a column line whose type is not understood is never declared STRICT.
                    reasons.append(line_s)
                out.append(line)  # PRIMARY KEY (...) and other table constraints
                continue
            if parsed[1] not in by_name:
                out.append(line)
                continue
            raw_ident_sql, name, base, has_type_args, rest, _tail_toks = parsed
            low = name.lower()
            new_t = None
            if base == "BLOB" and not has_type_args:
                new_t = "ANY"
            elif base in ("INT", "INTEGER", "BIGINT") and (
                self._is_sqlite_strict_counter_col(name) or low in provable_ints
            ):
                new_t = "INTEGER"
            elif base == "TEXT" and low == "__mv_pk":
                new_t = "TEXT"
            elif low in strict_results and base in ("INT", "INTEGER", "TEXT", "REAL"):
                new_t = strict_results[low]
            if new_t is None:
                reasons.append(f"{name} {base}")
                out.append(line)
                continue
            out.append(f"{raw_ident_sql} {new_t}{rest}")
        return (None, reasons) if reasons else (out, [])

    def _create_table_ddl(
        self,
        table_name: str,
        col_defs_sql: List[str],
        is_backing_store: bool = False,
        pk_cols: Optional[Sequence[str]] = None,
        is_auxiliary_store: bool = False,
    ) -> str:
        fillfactor_tail = ""
        if (is_backing_store or is_auxiliary_store) and self.dialect == Dialect.POSTGRES and self.pg_fillfactor is not None:
            fillfactor_tail = f" WITH (fillfactor = {self.pg_fillfactor})"

        table_options: List[str] = []
        if self.dialect == Dialect.MYSQL:
            # Never the session's default_storage_engine: a non-transactional store would keep what a rolled-back
            # writer's triggers wrote.
            table_options.append("ENGINE=InnoDB")
        elif self.dialect == Dialect.SQLITE:
            if is_backing_store:
                col_defs_sql = self._sqlite_declare_result_columns(col_defs_sql)
            cols, pks, autoinc = self._sqlite_parse_col_defs(col_defs_sql)
            rowid_reason = self._sqlite_rowid_reason(cols, pks, autoinc, pk_cols)
            if not self.sqlite_without_rowid and not rowid_reason:
                rowid_reason = "WITHOUT ROWID was disabled (sqlite_without_rowid=False / --no-sqlite-without-rowid)"
            notes = dict(self._sqlite_table_shape_notes)
            if rowid_reason:
                notes[table_name] = f"{table_name} keeps its rowid: {rowid_reason}."
            else:
                table_options.append("WITHOUT ROWID")
                if any(c[1] in ("TEXT", "BLOB", "ANY") for c in cols):
                    notes[table_name + "#wor"] = (
                        f"{table_name} is WITHOUT ROWID on an estimated row width ({self._SQLITE_UNBOUNDED_BYTES} bytes "
                        f"per TEXT/BLOB column, real value sizes are not known); if those values are hundreds of "
                        f"bytes or more it is slower this way: opt out with sqlite_without_rowid=False / "
                        f"--no-sqlite-without-rowid."
                    )
            if self.sqlite_strict_backing:
                if self.engine_version is not None and not self.engine_version.at_least((3, 37)):
                    notes[table_name + "#strict"] = (
                        f"{table_name} is not STRICT: STRICT tables need SQLite 3.37 or newer "
                        f"(target is {self.engine_version.label})."
                    )
                    strict_cols = None
                    reasons: List[str] = []
                else:
                    strict_cols, reasons = self._sqlite_strict_columns(col_defs_sql, cols)
                    if strict_cols is None:
                        notes[table_name + "#strict"] = (
                            f"{table_name} is not STRICT although strict backing tables were requested: the value "
                            f"type of column(s) {', '.join(reasons)} is not fixed by the plan (a column with the affinity of a "
                            f"column of a base table that is not STRICT can hold any storage class, and STRICT ANY "
                            f"would drop that affinity from every filter on the view; an accumulator "
                            f"can fold TEXT stored in a numeric source column)."
                        )
                if strict_cols is not None:
                    col_defs_sql = strict_cols
                    table_options.append("STRICT")
            self._sqlite_table_shape_notes = notes
            self._sqlite_provable_int_cols = frozenset()
            self._sqlite_strict_result_types = {}

        if self.dialect == Dialect.MYSQL:
            pk_cols_lower = {
                _unquote_ident(c, dialect=self.dialect).lower()
                for c in (pk_cols or ())
            }
            for line in col_defs_sql:
                table_pks = self._extract_table_pk_cols(line.strip(), dialect=Dialect.MYSQL)
                if table_pks is not None:
                    for part in table_pks:
                        pk_cols_lower.add(_unquote_ident(part, dialect=self.dialect).lower())
            normalized_defs: List[str] = []
            for line in col_defs_sql:
                toks = _tokenize_sql(line, read="mysql")
                if (
                    len(toks) >= 2
                    and toks[0].token_type not in self._SQLITE_TABLE_CONSTRAINT_TOKENS
                    and (
                        toks[0].token_type == SQLGlotTokenType.IDENTIFIER
                        or toks[0].text.upper() not in self._SQLITE_TABLE_CONSTRAINT_WORDS
                    )
                    and toks[1].token_type != SQLGlotTokenType.IDENTIFIER
                    and toks[1].text.upper() == "TIMESTAMP"
                ):
                    fsp_s: Optional[str] = None
                    head_end = toks[1].end + 1
                    tail_toks = toks[2:]
                    if (
                        len(toks) >= 5
                        and toks[2].token_type == SQLGlotTokenType.L_PAREN
                        and toks[3].token_type == SQLGlotTokenType.NUMBER
                        and toks[3].text.isdigit()
                        and toks[4].token_type == SQLGlotTokenType.R_PAREN
                    ):
                        fsp_s = toks[3].text
                        head_end = toks[4].end + 1
                        tail_toks = toks[5:]
                    head = line[:head_end]
                    tail = line[head_end:]
                    is_generated = any(
                        (t.token_type != SQLGlotTokenType.IDENTIFIER and t.text.upper() == "GENERATED")
                        or (
                            i + 1 < len(tail_toks)
                            and t.token_type != SQLGlotTokenType.IDENTIFIER
                            and t.text.upper() == "AS"
                            and tail_toks[i + 1].token_type == SQLGlotTokenType.L_PAREN
                        )
                        for i, t in enumerate(tail_toks)
                    )
                    has_default = any(
                        t.token_type == SQLGlotTokenType.DEFAULT
                        or (t.token_type != SQLGlotTokenType.IDENTIFIER and t.text.upper() == "DEFAULT")
                        for t in tail_toks
                    )
                    has_on_update = any(
                        i + 1 < len(tail_toks)
                        and t.token_type != SQLGlotTokenType.IDENTIFIER
                        and t.text.upper() == "ON"
                        and tail_toks[i + 1].token_type != SQLGlotTokenType.IDENTIFIER
                        and tail_toks[i + 1].text.upper() == "UPDATE"
                        for i, t in enumerate(tail_toks)
                    )
                    if not is_generated and not has_default and not has_on_update:
                        col_low = toks[0].text.lower()
                        is_pk_col = col_low in pk_cols_lower or self._tokens_contain_primary_key(tail_toks)
                        cur_ts = (
                            f"CURRENT_TIMESTAMP({fsp_s})"
                            if fsp_s and int(fsp_s) > 0
                            else "CURRENT_TIMESTAMP"
                        )
                        not_null_pair: Optional[Tuple[Any, Any]] = None
                        for i in range(len(tail_toks) - 1):
                            if (
                                (tail_toks[i].token_type == SQLGlotTokenType.NOT or (tail_toks[i].token_type != SQLGlotTokenType.IDENTIFIER and tail_toks[i].text.upper() == "NOT"))
                                and (tail_toks[i + 1].token_type == SQLGlotTokenType.NULL or (tail_toks[i + 1].token_type != SQLGlotTokenType.IDENTIFIER and tail_toks[i + 1].text.upper() == "NULL"))
                            ):
                                not_null_pair = (tail_toks[i], tail_toks[i + 1])
                                break
                        if not_null_pair is not None:
                            t_not, t_null = not_null_pair
                            line = f"{line[:t_not.start]}NOT NULL DEFAULT {cur_ts}{line[t_null.end + 1:]}"
                        elif is_pk_col:
                            line = f"{head} NOT NULL DEFAULT {cur_ts}{tail}"
                        elif not any(
                            t.token_type == SQLGlotTokenType.NULL
                            or (t.token_type != SQLGlotTokenType.IDENTIFIER and t.text.upper() == "NULL")
                            for t in tail_toks
                        ):
                            line = f"{head} NULL DEFAULT NULL{tail}"
                normalized_defs.append(line)
            col_defs_sql = normalized_defs

        cols_joined = ",\n    ".join(col_defs_sql)
        options_tail = (" " + ", ".join(table_options)) if table_options else ""
        return f"CREATE TABLE {table_name} (\n    {cols_joined}\n){fillfactor_tail}{options_tail};"


    def _is_known_single_ident(self, raw: str) -> bool:
        low = raw.lower()
        if low in self._schemas_lower:
            return True
        for ts in self._schemas_lower.values():
            for c_name in ts.columns:
                if c_name.lower() == low:
                    return True
        for it in self.view.select_items:
            if it.alias and it.alias.lower() == low:
                return True
        for j in self.view.joins:
            if j.alias and j.alias.lower() == low:
                return True
        if low in (
            (self.logical_view_name or "").lower(),
            (self.db_view_name or "").lower(),
        ):
            return True
        return False

    #: First word of the MariaDB column types a bare ``OLD.<col>`` / ``NEW.<col>`` of which, projected
    #: through a derived table (``(SELECT OLD.c AS c FROM DUAL) AS j``) in an UPDATE trigger, kills
    #: mysqld (intermittently on 12.3.3, where it may fail with ERROR 1416 instead): the TEXT and BLOB
    #: families (``LONG [VARCHAR|VARBINARY]`` are MEDIUMTEXT/MEDIUMBLOB), JSON and the spatial types,
    #: whatever the column's CHARACTER SET / COLLATE suffix. Probed on 10.11.19, 11.8.9 and 12.3.3: no
    #: release is free of it. Every other type was probed alive.
    #: ``NULL`` is what a live introspection (SQLAlchemy) reports for a type it cannot reflect: the spatial
    #: types, INET4 and INET6. It cannot tell them apart, and the wrap keeps all of them unchanged.
    _MARIADB_TRIGGER_ROW_CRASH_TYPES = frozenset({
        "TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT", "LONG", "TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB", "JSON",
        "GEOMETRY", "POINT", "LINESTRING", "POLYGON", "MULTIPOINT", "MULTILINESTRING", "MULTIPOLYGON",
        "GEOMETRYCOLLECTION", "NULL",
    })

    def _mariadb_trigger_row_needs_wrap(self, data_type: str) -> bool:
        """Whether a column declared ``data_type`` must not be a bare trigger-row reference in a derived table.

        Decided on the parsed type's head word, so the length, character set, collation and
        other suffixes do not matter. A type text that does not parse is wrapped: the wrap
        is value-preserving, a crash of the server is not recoverable."""
        tt = parse_type_text(data_type, self.dialect)
        return tt is None or tt.head_words[0] in self._MARIADB_TRIGGER_ROW_CRASH_TYPES

    def _trigger_row_derived_table(self, ts: TableSchema, record_prefix: str, alias: str) -> str:
        """The single-row derived table ``(SELECT <prefix>.<col> AS <col>, ...) AS <alias>``
        that presents the trigger row (``OLD``/``NEW``) of ``ts`` as a table.

        On SQLite the columns of the row have no affinity (a trigger row reference has none), so
        a join condition over the row is compared as the original compares it by rewriting
        the condition (``sqlite_trigger_affinity``), not by what the derived table is made of.

        On MariaDB a column of a type in `_MARIADB_TRIGGER_ROW_CRASH_TYPES` is projected as
        ``COALESCE(<prefix>.<col>, NULL)``, which returns the value, its type, charset,
        collation and NULL unchanged but keeps the bare column reference (the server crash
        trigger) out of the derived table; every other column is projected as is. Not
        gated on the server version: no release probed is free of the defect."""
        mariadb = self.dialect == Dialect.MYSQL and self.subdialect == EngineSubdialect.MARIADB
        items = []
        for name, col in ts.columns.items():
            ref = f"{record_prefix}.{self._q(name)}"
            if mariadb and self._mariadb_trigger_row_needs_wrap(col.data_type):
                ref = f"COALESCE({ref}, NULL)"
            items.append(f"{ref} AS {self._q(name)}")
        from_dual = " FROM DUAL" if self.dialect == Dialect.MYSQL else ""
        return f"(SELECT {', '.join(items)}{from_dual}) AS {alias}"

    def _engine_trigger_sources(self) -> Dict[str, str]:
        """Key -> relation SQL of each table the engine reports the view names
        (partitions are covered through their parent), when matview's own
        reading of the definition names other tables
        (``ViewSpec.dependency_mismatch``); empty otherwise. A key is
        ``schema.name``: unique, and used only in generated object names."""
        if not self.view.dependency_mismatch:
            return {}
        quote = "`" if self.dialect == Dialect.MYSQL else '"'

        def q(ident: str) -> str:
            return quote + ident.replace(quote, quote * 2) + quote

        out: Dict[str, str] = {}
        for schema, name, kind in self.view.engine_tables:
            if kind == "partition":
                continue
            # SQLite: a trigger's table and the tables its body names are unqualified (main only).
            out[f"{schema}.{name}"] = q(name) if self.dialect == Dialect.SQLITE else f"{q(schema)}.{q(name)}"
        return out

    def _trigger_sources(self) -> Tuple[str, ...]:
        """The tables the maintenance triggers go on: the view's referenced
        tables, or, when the engine reports others, the engine's (keys of
        ``_engine_trigger_sources``, which ``_q_source`` resolves)."""
        engine = self._engine_trigger_sources()
        return tuple(engine) if engine else tuple(self.view.referenced_tables)

    def _q_source(self, table: str) -> str:
        """``table``, a base table the view reads, quoted for relation position
        (``FROM``/``JOIN``): on PostgreSQL schema-qualified with the schema it
        resolved in at registration, so generated code reads the table the view
        read whatever is created later in an earlier schema of the search_path
        (see `name_binding`). A key of ``_engine_trigger_sources`` is the
        engine's relation."""
        engine = self._engine_trigger_sources().get(table)
        if engine is not None:
            return engine
        ts = self.schemas.get(table) or self._schemas_lower.get(table.lower())
        if self.dialect == Dialect.POSTGRES and ts is not None and ts.db_schema:
            return '"' + ts.db_schema.replace('"', '""') + '".' + self._q(table)
        return self._q(table)

    def _q(self, ident: str) -> str:
        s = ident.strip()
        if not s:
            return s
        # Preserve literal dots inside already-quoted single identifiers (e.g.
        # `"my.orders"`, `` `a.b` ``) and known unquoted table/column/view names
        # from the schema instead of splitting them as `schema.table`.
        is_quoted = (
            (s.startswith('"') and s.endswith('"') and len(s) >= 2)
            or (s.startswith("`") and s.endswith("`") and len(s) >= 2)
            or (s.startswith("[") and s.endswith("]") and len(s) >= 2)
        )
        if is_quoted:
            try:
                if len(_split_top_level(s, ".", dialect=self.dialect)) == 1:
                    return quote_sql_identifier(s, self.dialect, allow_qualified=False)
            except sqlglot.errors.SqlglotError:
                pass
        if "." in s and self._is_known_single_ident(s):
            return quote_sql_identifier(s, self.dialect, allow_qualified=False)
        return quote_sql_identifier(s, self.dialect)

    def _lookup_col_def(self, expr: Optional[str]) -> Optional[ColumnDef]:
        found = self._lookup_column(expr)
        return None if found is None else found[1]

    def _lookup_column(self, expr: Optional[str]) -> Optional[Tuple[TableSchema, ColumnDef]]:
        """The column a simple column expression names, with the schema of the table that has it (equal definitions in
        two tables are two columns: a property of the table, such as STRICT, belongs to the table)."""
        if not expr:
            return None
        s = expr.strip()
        if not _is_simple_column_expr(s, dialect=self.dialect):
            return None
        parts = _split_top_level(s, ".", dialect=self.dialect)
        if len(parts) >= 2:
            prefix, col_part = parts[-2], parts[-1]
            prefix_clean = _unquote_ident(prefix, dialect=self.dialect).lower()
            col_clean = _unquote_ident(col_part, dialect=self.dialect).lower()
            known_qual = False
            for j in self.view.joins:
                if j.alias.lower() == prefix_clean:
                    known_qual = True
                    ts = self._schemas_lower.get(j.table_name.lower())
                    if ts:
                        for c_def in ts.columns.values():
                            if c_def.name.lower() == col_clean:
                                return ts, c_def
            if not known_qual:
                for j in self.view.joins:
                    if j.table_name.lower() == prefix_clean:
                        known_qual = True
                        ts = self._schemas_lower.get(j.table_name.lower())
                        if ts:
                            for c_def in ts.columns.values():
                                if c_def.name.lower() == col_clean:
                                    return ts, c_def
            if not known_qual:
                ts = self._schemas_lower.get(prefix_clean)
                if ts:
                    known_qual = True
                    for c_def in ts.columns.values():
                        if c_def.name.lower() == col_clean:
                            return ts, c_def
            return None

        col_clean = (
            s.lower()
            if ("." in s and not (s.startswith('"') or s.startswith("`") or s.startswith("[")))
            else _unquote_ident(s, dialect=self.dialect).lower()
        )
        if self.primary_schema:
            for c_def in self.primary_schema.columns.values():
                if c_def.name.lower() == col_clean:
                    return self.primary_schema, c_def
        for t_name in self.view.referenced_tables:
            ts = self._schemas_lower.get(t_name.lower())
            if ts:
                for c_def in ts.columns.values():
                    if c_def.name.lower() == col_clean:
                        return ts, c_def
        return None

    def _is_simple_col_ref(self, expr: str) -> bool:
        return self._lookup_col_def(expr) is not None

    def _col_def(self, expr: str) -> ColumnDef:
        c = self._lookup_col_def(expr)
        assert c is not None
        return c

    def _int_type(self) -> str:
        return "BIGINT"

    def _float_type(self) -> str:
        if self.dialect == Dialect.POSTGRES:
            return "DOUBLE PRECISION"
        elif self.dialect == Dialect.MYSQL:
            return "DOUBLE"
        return "REAL"

    def _lookup_source_col_def(self, expr: Optional[str]) -> Optional[ColumnDef]:
        """Resolve a column expression directly or through CTE/subquery projections."""
        if not expr:
            return None
        try:
            node = parse_sql_ast(expr, dialect=self.dialect)
        except (sqlglot.errors.SqlglotError, AttributeError, TypeError, ValueError):
            node = None
        if isinstance(node, sqlglot_exp.Column):
            # A column of a multi-branch set operation (CTE or derived table)
            # has the common type of all its branches, not the first one's.
            try:
                setop_t = self._setop_derived_col_type(
                    parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect), node.name,
                    node.table or None,
                )
            except sqlglot.errors.SqlglotError:
                setop_t = None
            if setop_t is not None:
                return ColumnDef(name=node.name, data_type=setop_t)
            resolved = self._resolve_cte_column_expression(node)
            if resolved is not None:
                if isinstance(resolved, sqlglot_exp.Column):
                    return self._lookup_col_def(resolved.sql())
                # Derived/CTE expression shadows any same-named base column.
                return None
        return self._lookup_col_def(expr)

    def _sum_result_storage_type(self, item: SelectItem) -> str:
        """Preserve the engine's native SUM result type for direct numeric columns."""
        source = self._lookup_source_col_def(item.arg_expr) if item.arg_expr else None
        source_type = source.data_type.strip().upper() if source else ""
        if self.dialect == Dialect.SQLITE:
            # SQLite SUM returns INTEGER when every input is an integer and REAL
            # as soon as one input is not, whatever the declared column type
            # (an INTEGER/NUMERIC column can store REAL values). A column with
            # INTEGER/NUMERIC affinity would turn an integral REAL sum such as
            # 10.0 into INTEGER 10, so only a REAL-affinity source (whose values
            # are always REAL) keeps REAL; everything else is stored without
            # affinity (declared BLOB), preserving the native storage class.
            if source is not None and _sqlite_type_affinity(source_type) == "REAL":
                return "REAL"
            return "BLOB"
        if not source_type and self.dialect == Dialect.POSTGRES and item.arg_expr:
            # An expression argument (SUM(a * b), SUM(CASE ... THEN 1 ELSE 0
            # END)) has the native type of the expression; classify it like a
            # column of that type.
            source_type = (self._infer_ast_expr_storage_type(item.arg_expr) or "").upper()
        if not source_type:
            exact_type = self._exact_numeric_precision_scale(item.arg_expr or "")
            if exact_type is not None:
                if self.dialect == Dialect.MYSQL:
                    return f"DECIMAL(65, {exact_type[1]})"
                if self.dialect == Dialect.POSTGRES:
                    return "NUMERIC"
                return "NUMERIC"
            return self._float_type()

        is_container_or_interval = any(
            token in source_type for token in ("[", "]", "ARRAY", "RANGE", "INTERVAL")
        )
        # Classify the source spelling: a quoted PostgreSQL name is case-sensitive.
        type_text = source.data_type.strip() if source is not None else source_type
        words = type_text_words(type_text, self.dialect)
        is_approximate = (not is_container_or_interval) and bool(words & _APPROX_NUMERIC_WORDS)
        is_integer = (not is_container_or_interval) and (not is_approximate) and bool(
            words & _INTEGER_TYPE_WORDS
        )
        is_exact_decimal = (not is_container_or_interval) and bool(words & _DECIMAL_TYPE_WORDS)

        if self.dialect == Dialect.MYSQL:
            # MySQL SUM returns DECIMAL for exact-value arguments (integers
            # included) and DOUBLE for approximate-value arguments.
            if is_approximate:
                return "DOUBLE"
            if is_integer or is_exact_decimal:
                found = find_type_word(type_text, self.dialect, _DECIMAL_NUMERIC_WORDS)
                params = found[1] if found is not None else None
                scale = params[1] if params is not None and len(params) == 2 else 0
                return f"DECIMAL(65, {scale})"
        elif self.dialect == Dialect.POSTGRES:
            # PostgreSQL widens smallint/integer SUM to bigint and bigint /
            # numeric SUM to numeric; approximate SUM retains its input family.
            if is_exact_decimal or bool(words & _BIGINT_TYPE_WORDS):
                return "NUMERIC"
            if is_integer:
                return "BIGINT"
            if words & {"REAL", "FLOAT4"}:
                return "REAL"
            if is_approximate:
                return "DOUBLE PRECISION"
        else:
            if is_integer:
                return "INTEGER"
            if is_exact_decimal:
                return "NUMERIC"
            if is_approximate:
                return "REAL"
        return self._float_type()

    def _statistical_result_storage_type(self, item: SelectItem) -> str:
        """Match native VAR/STDDEV result types for exact versus approximate inputs."""
        source = self._lookup_source_col_def(item.arg_expr) if item.arg_expr else None
        source_type = source.data_type.strip().upper() if source else ""
        is_exact_numeric = bool(
            (
                source_type
                and any(token in source_type for token in ("INT", "DECIMAL", "NUMERIC", "SERIAL"))
                and not any(token in source_type for token in ("FLOAT", "DOUBLE", "REAL"))
            )
            or (
                not source_type
                and self._exact_numeric_precision_scale(item.arg_expr or "") is not None
            )
        )
        if self.dialect == Dialect.POSTGRES:
            # PostgreSQL statistical aggregates over integer/numeric inputs
            # return NUMERIC; floating inputs return DOUBLE PRECISION.
            return "NUMERIC" if is_exact_numeric else "DOUBLE PRECISION"
        if self.dialect == Dialect.MYSQL:
            # MySQL VAR_POP / STDDEV_* return DOUBLE for both exact and
            # approximate numeric argument families.
            return "DOUBLE"
        return "REAL"


    def _max_decimal_scale(self) -> int:
        if (
            self.subdialect == EngineSubdialect.MARIADB
            and self.engine_version.version >= (10, 2, 1)
        ):
            return 38
        return 30

    def _numeric_precision_scale_from_type(self, data_type: str) -> Optional[Tuple[int, int]]:
        upper = data_type.strip().upper()
        if any(token in upper for token in ("[", "]", "ARRAY", "RANGE", "INTERVAL")):
            return None
        words = type_text_words(data_type, self.dialect)
        if words & _APPROX_NUMERIC_WORDS:
            return None
        decimal = find_type_word(data_type, self.dialect, _DECIMAL_TYPE_WORDS)
        if decimal is not None:
            params = decimal[1]
            if params is None or len(params) not in (1, 2):
                return 10, 0
            return params[0], (params[1] if len(params) == 2 else 0)
        if words & {"TINYINT", "UTINYINT"}:
            return 3, 0
        if words & {"SMALLINT", "USMALLINT", "INT2", "SMALLSERIAL", "SERIAL2"}:
            return 5, 0
        if words & {"MEDIUMINT", "UMEDIUMINT"}:
            return 7, 0
        if words & _BIGINT_TYPE_WORDS or "UBIGINT" in words:
            return (20 if words & {"UNSIGNED", "UBIGINT", "BIGSERIAL", "SERIAL8"} else 19), 0
        if words & {"INTEGER", "INT", "UINT", "INT4", "SERIAL4"}:
            return 10, 0
        if "SERIAL" in words:
            return (20 if self.dialect == Dialect.MYSQL else 10), 0
        tt = parse_type_text(upper, self.dialect)
        if tt is not None and tt.params is None and not tt.array_dims and tt.collation is None and tt.words in (
            ("SIGNED",), ("UNSIGNED",), ("SIGNED", "INTEGER"), ("UNSIGNED", "INTEGER")
        ):
            return (20 if tt.words[0] == "UNSIGNED" else 19), 0
        return None

    def _resolve_cte_column_expression(self, column: Any) -> Optional[Any]:
        """Resolve a projected CTE column through chained CTEs to its source expression."""
        if not isinstance(column, sqlglot_exp.Column):
            return None
        try:
            query_ast = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None

        cte_queries: Dict[str, Any] = {}
        cte_hdr_cols: Dict[str, List[str]] = {}
        for cte in query_ast.find_all(sqlglot_exp.CTE):
            cte_name = cte.alias
            if cte_name:
                cte_low = cte_name.lower()
                cte_queries[cte_low] = cte.this
                tbl_alias = cte.args.get("alias")
                if isinstance(tbl_alias, sqlglot_exp.TableAlias) and tbl_alias.columns:
                    cte_hdr_cols[cte_low] = [c.name.lower() for c in tbl_alias.columns]

        def unwrap_select(query: Any) -> Any:
            while isinstance(query, sqlglot_exp.Subquery) and query.this is not None:
                query = query.this
            while isinstance(query, sqlglot_exp.SetOperation):
                query = query.this
            return query

        def select_table_aliases(select: Any) -> Dict[str, str]:
            aliases: Dict[str, str] = {}
            from_clause = select.args.get("from_") if hasattr(select, "args") else None
            source = getattr(from_clause, "this", None)
            if isinstance(source, sqlglot_exp.Table) and source.name:
                sname = source.name.lower()
                aliases[sname] = sname
                if source.alias:
                    aliases[source.alias.lower()] = sname
            for j in (select.args.get("joins") or ()):
                j_tbl = getattr(j, "this", None)
                if isinstance(j_tbl, sqlglot_exp.Table) and j_tbl.name:
                    jname = j_tbl.name.lower()
                    aliases[jname] = jname
                    if j_tbl.alias:
                        aliases[j_tbl.alias.lower()] = jname
            return aliases

        def source_cte_name(select: Any) -> Optional[str]:
            from_clause = select.args.get("from_") if hasattr(select, "args") else None
            source = getattr(from_clause, "this", None)
            if isinstance(source, sqlglot_exp.Table):
                return source.name.lower()
            return None

        def bind_select_sources(node: Any, inner_aliases: Dict[str, str], default_src: Optional[str]) -> Any:
            if isinstance(node, sqlglot_exp.Column):
                raw_up = node.table.lower() if node.table else default_src
                actual_up = inner_aliases.get(raw_up, raw_up) if raw_up else None
                if actual_up:
                    return sqlglot_exp.column(node.name, table=actual_up)
                return node
            copied = node.copy()
            for col_n in list(copied.find_all(sqlglot_exp.Column)):
                raw_up = col_n.table.lower() if col_n.table else default_src
                actual_up = inner_aliases.get(raw_up, raw_up) if raw_up else None
                if actual_up:
                    col_n.replace(sqlglot_exp.column(col_n.name, table=actual_up))
            return copied

        def _is_star_proj(proj: Any) -> bool:
            return isinstance(proj, sqlglot_exp.Star) or (
                isinstance(proj, sqlglot_exp.Column) and isinstance(proj.this, sqlglot_exp.Star)
            )

        def _set_operation_arms(node: Any) -> List[Any]:
            while isinstance(node, sqlglot_exp.Subquery) and node.this is not None:
                node = node.this
            if isinstance(node, sqlglot_exp.SetOperation):
                return _set_operation_arms(node.this) + _set_operation_arms(node.expression)
            return [node]

        def _arm_references_relation(arm: sqlglot_exp.Select, rel_low: str) -> bool:
            from_c = arm.args.get("from_")
            src = getattr(from_c, "this", None)
            if isinstance(src, sqlglot_exp.Table) and (src.name or "").lower() == rel_low:
                return True
            for j in (arm.args.get("joins") or ()):
                jt = getattr(j, "this", None)
                if isinstance(jt, sqlglot_exp.Table) and (jt.name or "").lower() == rel_low:
                    return True
            return False

        def _resolve_query_column(
            query: Any,
            name: str,
            *,
            owner_cte: Optional[str],
            hdr_cols: Optional[List[str]],
            seen: set[Tuple[str, str]],
        ) -> Optional[Any]:
            arms = _set_operation_arms(query)
            if not arms or not all(isinstance(a, sqlglot_exp.Select) for a in arms):
                return None
            # For recursive CTEs, exclude self-referencing recursive arms so
            # anchor-branch types are inferred without infinite recursion.
            if owner_cte is not None and len(arms) > 1:
                non_rec = [a for a in arms if not _arm_references_relation(a, owner_cte)]
                if non_rec:
                    arms = non_rec
            col_idx: Optional[int] = None
            target_low = name.lower()
            if hdr_cols is not None:
                if target_low in hdr_cols:
                    col_idx = hdr_cols.index(target_low)
            else:
                for i_p, proj in enumerate(arms[0].expressions):
                    if _is_star_proj(proj):
                        return None
                    out_n = proj.alias
                    if not out_n and isinstance(proj, sqlglot_exp.Column):
                        out_n = proj.name
                    if out_n and out_n.lower() == target_low:
                        col_idx = i_p
                        break
            if col_idx is None:
                return None

            arm_exprs: List[Any] = []
            for arm in arms:
                # Fail closed if any arm has fewer expressions or a wildcard
                # before/at col_idx (otherwise a float arm could be silently skipped).
                if col_idx >= len(arm.expressions):
                    return None
                if any(_is_star_proj(p) for p in arm.expressions[: col_idx + 1]):
                    return None
                proj = arm.expressions[col_idx]
                arm_e = proj.this if isinstance(proj, sqlglot_exp.Alias) else proj
                arm_aliases = select_table_aliases(arm)
                arm_default = source_cte_name(arm)
                if len(arms) == 1 and isinstance(arm_e, sqlglot_exp.Column):
                    raw_up = arm_e.table.lower() if arm_e.table else arm_default
                    actual_up = arm_aliases.get(raw_up, raw_up) if raw_up else None
                    resolved = resolve(actual_up, arm_e.name, seen)
                    if resolved is not None:
                        return resolved
                arm_exprs.append(bind_select_sources(arm_e, arm_aliases, arm_default))
            if not arm_exprs:
                return None
            if len(arm_exprs) == 1:
                return arm_exprs[0]
            return sqlglot_exp.Coalesce(this=arm_exprs[0], expressions=arm_exprs[1:])

        root_select = unwrap_select(query_ast)
        if not isinstance(root_select, sqlglot_exp.Select):
            return None

        def resolve(relation: Optional[str], name: str, seen: set[Tuple[str, str]]) -> Optional[Any]:
            if not relation:
                return None
            relation = relation.lower()
            key = (relation, name.lower())
            if key in seen:
                return None
            cte_query = cte_queries.get(relation)
            if cte_query is None:
                return None
            next_seen = set(seen)
            next_seen.add(key)
            return _resolve_query_column(
                cte_query,
                name,
                owner_cte=relation,
                hdr_cols=cte_hdr_cols.get(relation),
                seen=next_seen,
            )

        root_aliases = select_table_aliases(root_select)
        raw_root_rel = column.table.lower() if column.table else source_cte_name(root_select)
        root_relation = root_aliases.get(raw_root_rel, raw_root_rel) if raw_root_rel else None
        resolved_cte = resolve(root_relation, column.name, set())
        if resolved_cte is not None:
            return resolved_cte

        # Resolve projected columns of derived tables (FROM/JOIN subqueries)
        # using the exact same positional SetOperation and alias-binding rules.
        from_clause = root_select.args.get("from_")
        sub_sources: List[sqlglot_exp.Subquery] = []
        derived = getattr(from_clause, "this", None)
        if isinstance(derived, sqlglot_exp.Subquery):
            sub_sources.append(derived)
        for j in (root_select.args.get("joins") or ()):
            jt = getattr(j, "this", None)
            if isinstance(jt, sqlglot_exp.Subquery):
                sub_sources.append(jt)
        for sub_src in sub_sources:
            derived_alias = sub_src.alias
            if not column.table or (derived_alias and derived_alias.lower() == column.table.lower()):
                sub_hdr: Optional[List[str]] = None
                ta = sub_src.args.get("alias")
                if isinstance(ta, sqlglot_exp.TableAlias) and ta.columns:
                    sub_hdr = [c.name.lower() for c in ta.columns]
                res_sub = _resolve_query_column(
                    sub_src.this,
                    column.name,
                    owner_cte=None,
                    hdr_cols=sub_hdr,
                    seen=set(),
                )
                if res_sub is not None:
                    return res_sub
        return None

    def _exact_numeric_precision_scale(self, expr: str) -> Optional[Tuple[int, int]]:
        """Infer exact numeric precision/scale for SUM/AVG/window arguments conservatively."""
        if not expr or not expr.strip():
            return None

        div_inc = (
            self.engine_version.mariadb_div_precision_increment
            if self.dialect == Dialect.MYSQL
            else 4
        )
        universal_int_fn_names = {
            "LENGTH",
            "CHAR_LENGTH",
            "CHARACTER_LENGTH",
            "OCTET_LENGTH",
            "BIT_LENGTH",
            "STRPOS",
            "STR_POSITION",
            "POSITION",
            "ASCII",
        }
        # Note: TIME_TO_SEC is intentionally excluded because MariaDB returns
        # DOUBLE (fractional microseconds) for TIME_TO_SEC().
        mysql_int_fn_names = {
            "INSTR",
            "LOCATE",
            "ORD",
            "YEAR",
            "MONTH",
            "DAY",
            "DAYOFMONTH",
            "DAY_OF_MONTH",
            "DAYOFWEEK",
            "DAY_OF_WEEK",
            "DAYOFYEAR",
            "DAY_OF_YEAR",
            "HOUR",
            "MINUTE",
            "SECOND",
            "MICROSECOND",
            "WEEK",
            "WEEKDAY",
            "YEARWEEK",
            "QUARTER",
            "DATEDIFF",
            "TO_DAYS",
            "TO_SECONDS",
            "TIMESTAMPDIFF",
            "PERIOD_DIFF",
            "BIT_COUNT",
        }

        def merge_types(values: Sequence[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
            if not values:
                return None
            scale = min(self._max_decimal_scale(), max(value[1] for value in values))
            integer_digits = max(value[0] - value[1] for value in values)
            return min(65, max(scale, integer_digits + scale)), scale

        def _extract_literal_int(node: Any) -> Optional[int]:
            cur = node
            neg = False
            while cur is not None:
                c_kind = cur.__class__.__name__
                if c_kind == "Paren":
                    cur = cur.this
                elif c_kind == "Neg":
                    neg = not neg
                    cur = cur.this
                elif c_kind in ("Pos", "Positive"):
                    cur = cur.this
                else:
                    break
            if cur is None or cur.__class__.__name__ != "Literal" or cur.args.get("is_string"):
                return None
            try:
                v = int(str(cur.this))
            except (TypeError, ValueError):
                return None
            return -v if neg else v

        def _infer_agg_node(
            fn_node: Any,
            *,
            in_window: bool,
            seen_cols: FrozenSet[Tuple[str, str]],
            depth: int,
        ) -> Optional[Tuple[int, int]]:
            unwrapped = _unwrap_pg_catalog_agg_node(fn_node, self.dialect)
            if unwrapped is not None:
                fn_node = unwrapped
            if isinstance(fn_node, sqlglot_exp.Filter) and fn_node.this is not None:
                fn_node = fn_node.this
            f_kind = fn_node.__class__.__name__
            if f_kind in ("Count", "RowNumber", "Rank", "DenseRank", "Ntile"):
                return 19, 0
            if f_kind in ("PercentRank", "CumeDist"):
                return None
            if f_kind in ("Lag", "Lead", "FirstValue", "LastValue", "NthValue"):
                arg = fn_node.this
                inner = infer(arg, seen_cols=seen_cols, depth=depth + 1) if arg is not None else None
                if inner is None:
                    return None
                if f_kind in ("Lag", "Lead"):
                    default_node = fn_node.args.get("default")
                    if default_node is not None and not isinstance(default_node, sqlglot_exp.Null):
                        def_t = infer(default_node, seen_cols=seen_cols, depth=depth + 1)
                        if def_t is None:
                            return None
                        return merge_types([inner, def_t])
                return inner
            if f_kind in ("Sum", "Avg", "Min", "Max"):
                arg = fn_node.this
                if isinstance(arg, sqlglot_exp.Distinct):
                    exprs = arg.expressions
                    arg = exprs[0] if exprs else None
                inner = infer(arg, seen_cols=seen_cols, depth=depth + 1) if arg is not None else None
                if inner is None:
                    return None
                if f_kind == "Sum":
                    return (65 if in_window else min(65, inner[0] + 22)), inner[1]
                if f_kind == "Avg":
                    scale = min(self._max_decimal_scale(), inner[1] + div_inc)
                    prec = 65 if in_window else min(65, max(scale, inner[0] + div_inc))
                    return prec, scale
                return inner
            if f_kind in ("BitwiseAndAgg", "BitwiseOrAgg", "BitwiseXorAgg"):
                # On MySQL 8+, BIT_AND/BIT_OR/BIT_XOR over binary strings
                # (VARBINARY/BINARY/BLOB) return VARBINARY, and SUM(VARBINARY)
                # converts to DOUBLE; require an exact numeric argument on all engines.
                arg = fn_node.this
                inner = infer(arg, seen_cols=seen_cols, depth=depth + 1) if arg is not None else None
                if inner is None:
                    return None
                if self.dialect == Dialect.MYSQL:
                    return 20, 0
                if inner[1] == 0:
                    return inner[0], 0
                return None
            return None

        def infer(
            node: Any,
            *,
            seen_cols: FrozenSet[Tuple[str, str]] = frozenset(),
            depth: int = 0,
        ) -> Optional[Tuple[int, int]]:
            if node is None or depth >= 16:
                return None
            kind = node.__class__.__name__
            if kind == "Column":
                col_key = ((node.table or "").lower(), (node.name or "").lower())
                # A multi-branch set-operation column: its common type.
                setop_def = self._lookup_source_col_def(node.sql())
                if setop_def is not None:
                    return self._numeric_precision_scale_from_type(setop_def.data_type)
                if col_key not in seen_cols:
                    cte_expression = self._resolve_cte_column_expression(node)
                    if cte_expression is not None:
                        return infer(
                            cte_expression,
                            seen_cols=seen_cols | {col_key},
                            depth=depth + 1,
                        )
                column = self._lookup_col_def(node.sql())
                if column:
                    return self._numeric_precision_scale_from_type(column.data_type)
                return None
            if kind in ("Subquery", "Select"):
                # A scalar subquery: the exact type of its single projection,
                # resolved in the subquery's own scope.
                inner = node.this if kind == "Subquery" else node
                if not isinstance(inner, sqlglot_exp.Select) or len(inner.expressions) != 1:
                    return None
                proj = inner.expressions[0]
                if isinstance(proj, sqlglot_exp.Alias):
                    proj = proj.this
                scoped = self._scope_qualified_expr(proj)
                return infer(scoped, seen_cols=seen_cols, depth=depth + 1) if scoped is not None else None
            if kind == "Literal":
                if node.args.get("is_string"):
                    return None
                value = str(node.this)
                if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", value):
                    return None
                whole, dot, fraction = value.partition(".")
                scale = len(fraction) if dot else 0
                precision = max(1, len((whole + fraction).lstrip("0")), scale)
                return precision, min(self._max_decimal_scale(), scale)
            if kind == "Window":
                return (
                    _infer_agg_node(
                        node.this,
                        in_window=True,
                        seen_cols=seen_cols,
                        depth=depth,
                    )
                    if node.this is not None
                    else None
                )
            if (
                kind in ("Count", "Sum", "Avg", "Min", "Max", "BitwiseAndAgg", "BitwiseOrAgg", "BitwiseXorAgg", "Filter", "Dot")
                and not node.find(sqlglot_exp.Window)
            ):
                res = _infer_agg_node(
                    node,
                    in_window=False,
                    seen_cols=seen_cols,
                    depth=depth,
                )
                if res is not None:
                    return res
            if kind in ("Paren", "Neg", "Pos", "Positive", "Abs"):
                return infer(node.this, seen_cols=seen_cols, depth=depth + 1)
            if self.dialect == Dialect.MYSQL:
                if kind == "Or":
                    # Guard PIPES_AS_CONCAT even when `||` sits inside a CTE/subquery.
                    if "||" not in expr and "||" not in (self.view.raw_select_sql or ""):
                        return 1, 0
                    return None
                if kind in (
                    "EQ",
                    "NEQ",
                    "NullSafeEQ",
                    "LT",
                    "LTE",
                    "GT",
                    "GTE",
                    "Is",
                    "In",
                    "Between",
                    "Like",
                    "ILike",
                    "And",
                    "Xor",
                    "Not",
                    "Exists",
                    "Boolean",
                ):
                    return 1, 0
            if kind == "BitwiseCount":
                # MySQL 8+ BIT_COUNT(binary_str) can exceed 99 bits (e.g. UUID 128 bits).
                return (19, 0) if self.dialect == Dialect.MYSQL else None
            if kind == "BitwiseNot":
                inner = infer(node.this, seen_cols=seen_cols, depth=depth + 1)
                if inner is None:
                    return None
                if self.dialect == Dialect.MYSQL:
                    return 20, 0
                return (inner[0], 0) if inner[1] == 0 else None
            if kind in ("BitwiseAnd", "BitwiseOr", "BitwiseXor", "BitwiseLeftShift", "BitwiseRightShift"):
                left = infer(node.this, seen_cols=seen_cols, depth=depth + 1)
                right = infer(node.expression, seen_cols=seen_cols, depth=depth + 1)
                if left is None or right is None:
                    return None
                if self.dialect == Dialect.MYSQL:
                    return 20, 0
                if left[1] == 0 and right[1] == 0:
                    return (
                        (left[0], 0)
                        if kind in ("BitwiseLeftShift", "BitwiseRightShift")
                        else (max(left[0], right[0]), 0)
                    )
                return None
            if kind in ("Floor", "Ceil", "Ceiling", "Sign"):
                if node.this is None:
                    return None
                value = infer(node.this, seen_cols=seen_cols, depth=depth + 1)
                if value is None:
                    return None
                if self.dialect == Dialect.POSTGRES:
                    # PostgreSQL FLOOR/CEIL/SIGN only stay exact NUMERIC for
                    # NUMERIC/DECIMAL inputs; integer inputs coerce to DOUBLE PRECISION.
                    arg_t = self._infer_ast_expr_storage_type(node.this.sql(_sqlglot_dialect(self.dialect)))
                    if arg_t != "NUMERIC":
                        return None
                    return min(65, max(1, value[0] - value[1] + 1)), 0
                if self.dialect == Dialect.MYSQL:
                    return min(65, max(1, value[0] - value[1] + 1)), 0
                return value
            if kind == "Cast":
                target = node.args.get("to")
                return self._numeric_precision_scale_from_type(target.sql()) if target is not None else None
            if kind in ("Add", "Sub", "Mul", "Div", "Mod", "IntDiv"):
                left = infer(node.this, seen_cols=seen_cols, depth=depth + 1)
                right = infer(node.expression, seen_cols=seen_cols, depth=depth + 1)
                if left is None or right is None:
                    return None
                p1, s1 = left
                p2, s2 = right
                if kind == "IntDiv":
                    # MySQL/MariaDB integer division (DIV) produces an exact
                    # integer (scale 0) even for DECIMAL operands.
                    return min(65, max(19, p1 - s1)), 0
                if kind == "Mod":
                    # MySQL/MariaDB MOD keeps the larger scale and the larger
                    # integer part (DECIMAL(12,3) % 2 is DECIMAL(12,3)).
                    scale = max(s1, s2)
                    precision = max(p1 - s1, p2 - s2) + scale
                elif kind in ("Add", "Sub"):
                    scale = max(s1, s2)
                    precision = max(p1 - s1, p2 - s2) + scale + 1
                elif kind == "Mul":
                    scale, precision = s1 + s2, p1 + p2
                elif kind == "Div" and self.dialect == Dialect.POSTGRES and s1 == 0 and s2 == 0:
                    lt_s = self._infer_ast_expr_storage_type(node.this.sql(_sqlglot_dialect(self.dialect)))
                    rt_s = self._infer_ast_expr_storage_type(node.expression.sql(_sqlglot_dialect(self.dialect)))
                    if lt_s in ("SMALLINT", "INTEGER", "BIGINT") and rt_s in ("SMALLINT", "INTEGER", "BIGINT"):
                        return max(p1, p2), 0
                    scale = s1 + div_inc
                    precision = (p1 - s1) + s2 + scale
                else:
                    scale = s1 + div_inc
                    precision = (p1 - s1) + s2 + scale
                scale = min(self._max_decimal_scale(), scale)
                return min(65, max(scale, precision)), scale
            if kind == "Nullif":
                if self.dialect == Dialect.POSTGRES:
                    # PostgreSQL NULLIF(a, b) resolves via the `=` operator:
                    # int = int keeps a's exact type; int = numeric promotes to
                    # numeric; exact = float promotes to double precision (None here);
                    # NULLIF(NULL, b) takes b's type.
                    if isinstance(node.this, sqlglot_exp.Null):
                        if node.expression is None or isinstance(node.expression, sqlglot_exp.Null):
                            return None
                        return infer(node.expression, seen_cols=seen_cols, depth=depth + 1)
                    left = infer(node.this, seen_cols=seen_cols, depth=depth + 1)
                    if left is None:
                        return None
                    if node.expression is None or isinstance(node.expression, sqlglot_exp.Null):
                        return left
                    right = infer(node.expression, seen_cols=seen_cols, depth=depth + 1)
                    if right is None:
                        return None
                    return merge_types([left, right])
                if isinstance(node.this, sqlglot_exp.Null):
                    return None
                return infer(node.this, seen_cols=seen_cols, depth=depth + 1)
            if kind in ("Coalesce", "IfNull", "Greatest", "Least"):
                values = []
                for child in node.iter_expressions():
                    if isinstance(child, sqlglot_exp.Null):
                        continue
                    inferred = infer(child, seen_cols=seen_cols, depth=depth + 1)
                    if inferred is None:
                        return None
                    values.append(inferred)
                return merge_types(values) if values else None
            if kind == "If":
                branches = []
                for branch_key in ("true", "false"):
                    branch_node = node.args.get(branch_key)
                    if branch_node is None or isinstance(branch_node, sqlglot_exp.Null):
                        continue
                    inferred = infer(branch_node, seen_cols=seen_cols, depth=depth + 1)
                    if inferred is None:
                        return None
                    branches.append(inferred)
                return merge_types(branches) if branches else None
            if kind == "Case":
                branches = []
                for branch in node.args.get("ifs") or ():
                    value = branch.args.get("true")
                    if value is not None and not isinstance(value, sqlglot_exp.Null):
                        inferred = infer(value, seen_cols=seen_cols, depth=depth + 1)
                        if inferred is None:
                            return None
                        branches.append(inferred)
                default = node.args.get("default")
                if default is not None and not isinstance(default, sqlglot_exp.Null):
                    inferred = infer(default, seen_cols=seen_cols, depth=depth + 1)
                    if inferred is None:
                        return None
                    branches.append(inferred)
                return merge_types(branches) if branches else None
            if kind in ("Round", "Trunc"):
                if node.this is None:
                    return None
                value = infer(node.this, seen_cols=seen_cols, depth=depth + 1)
                if value is None:
                    return None
                scale_node = node.args.get("decimals") or node.expression
                if self.dialect == Dialect.POSTGRES:
                    # PostgreSQL 1-arg ROUND/TRUNC(int) coerces to DOUBLE PRECISION;
                    # 2-arg ROUND/TRUNC(x, n) requires NUMERIC and returns NUMERIC.
                    if scale_node is None:
                        arg_t = self._infer_ast_expr_storage_type(node.this.sql(_sqlglot_dialect(self.dialect)))
                        if arg_t != "NUMERIC":
                            return None
                        return min(65, max(1, value[0] - value[1] + 1)), 0
                if scale_node is None:
                    return min(65, max(1, value[0] - value[1] + 1)), 0
                lit_scale = _extract_literal_int(scale_node)
                if lit_scale is None:
                    return value
                requested_scale = max(0, lit_scale)
                if self.dialect == Dialect.MYSQL:
                    # MySQL/MariaDB ROUND/TRUNCATE never increase scale beyond
                    # the input's scale (e.g. ROUND(DECIMAL(10, 2), 5) keeps
                    # scale 2, ROUND(INT, 2) keeps scale 0, ROUND(d, -1) is 0).
                    requested_scale = min(requested_scale, value[1])
                requested_scale = min(self._max_decimal_scale(), requested_scale)
                return min(65, max(requested_scale, value[0] - value[1] + requested_scale + 1)), requested_scale
            if isinstance(node, sqlglot_exp.Func):
                fn_name = (
                    node.name.upper()
                    if isinstance(node, sqlglot_exp.Anonymous)
                    else (node.sql_name() or kind).upper()
                )
                if fn_name in universal_int_fn_names:
                    return (10, 0) if self.dialect == Dialect.POSTGRES else (19, 0)
                if self.dialect == Dialect.MYSQL and fn_name in mysql_int_fn_names:
                    return 19, 0
            return None

        try:
            return infer(parse_sql_ast(expr, dialect=self.dialect))
        except (sqlglot.errors.SqlglotError, AttributeError, TypeError, ValueError):
            return None

    def _avg_result_storage_type_for_expr(self, expr: str) -> str:
        exact_type = self._exact_numeric_precision_scale(expr)
        if exact_type is None:
            return self._float_type()
        if self.dialect == Dialect.POSTGRES:
            return "NUMERIC"
        if self.dialect == Dialect.MYSQL:
            precision, scale = exact_type
            div_inc = self.engine_version.mariadb_div_precision_increment
            result_scale = min(self._max_decimal_scale(), max(div_inc, scale + div_inc))
            result_precision = min(65, precision + div_inc)
            return f"DECIMAL({max(result_precision, result_scale)}, {result_scale})"
        return self._float_type()

    def _avg_result_storage_type(self, item: SelectItem) -> str:
        """Match the native AVG result family and fixed-point precision/scale."""
        return self._avg_result_storage_type_for_expr(item.arg_expr or "")

    _PG_INTEGER_TYPE_RE = re.compile(
        r"(?:SMALLINT|INTEGER|INT|INT2|INT4|INT8|BIGINT|SMALLSERIAL|SERIAL|SERIAL2|SERIAL4|SERIAL8|BIGSERIAL)"
    )

    def _avg_native_sum_scale(self, item: SelectItem) -> Optional[int]:
        """Return the native SUM scale when AVG(x) == SUM(x)/COUNT(x) exactly.

        The engine's AVG for these argument types is, by implementation, the
        engine's exact division of the exact running sum by the non-NULL count:

        * PostgreSQL ``int2``/``int4``/``int8``: ``int8_avg``/``numeric_poly_avg``
          return ``numeric_div(sum::numeric, count::numeric)``; an integer sum
          always has display scale 0.
        * MySQL/MariaDB integer and fixed-point ``DECIMAL(p, s)``:
          ``Item_sum_avg`` returns ``my_decimal_div(sum, count,
          div_precision_increment)`` over an exact DECIMAL sum of scale ``s``,
          which is what the ``/`` operator computes for the same operands.

        For these types the materialized AVG can therefore be derived from the
        SUM and non-NULL COUNT maintained in the same backing row, inside the
        same row-locked statement, with a result identical to the native AVG.
        ``None`` means no such guarantee exists (PostgreSQL ``numeric`` has a
        data-dependent display scale and NaN, approximate types depend on the
        native accumulation order, DISTINCT and UNION-derived projections have
        different maintenance, and expression result types are inferred only
        approximately); those keep the native per-group recomputation.
        """
        if item.agg_func != AggFunc.AVG or item.is_distinct or not item.arg_expr:
            return None
        if getattr(self, "_alg_mode", "single") != "single":
            return None
        source = self._lookup_source_col_def(item.arg_expr)
        if source is None:
            return None
        if self.dialect == Dialect.POSTGRES:
            shape = _simple_type_shape(source.data_type, Dialect.POSTGRES)
            return 0 if shape is not None and shape[0] in _PG_INTEGER_TYPE_NAMES and shape[1:] == ((), None) else None
        if self.dialect == Dialect.MYSQL:
            if _mysql_int_shape(source.data_type, _MYSQL_INTEGER_TYPE_NAMES) is not None:
                return 0
            shape = _simple_type_shape(source.data_type, Dialect.MYSQL)
            if (
                shape is not None
                and shape[0] in _DECIMAL_TYPE_WORDS
                and shape[1] in _MYSQL_NUMERIC_MODIFIERS
                and (shape[2] is None or len(shape[2]) in (1, 2))
            ):
                return shape[2][1] if shape[2] is not None and len(shape[2]) == 2 else 0
        return None

    def _avg_from_sum_count_sql(self, item: SelectItem, sum_sql: str, cnt_sql: str) -> str:
        """Division expression deriving AVG from a maintained SUM and COUNT.

        Callers must guard ``cnt_sql = 0`` (the result is NULL for an empty
        group). On PostgreSQL/MySQL this is only used for arguments accepted by
        `_avg_native_sum_scale`, and reproduces the native AVG value and scale.
        """
        if self.dialect == Dialect.POSTGRES:
            return f"(({sum_sql})::NUMERIC / ({cnt_sql})::NUMERIC)"
        if self.dialect == Dialect.MYSQL:
            scale = self._avg_native_sum_scale(item)
            assert scale is not None, "MySQL AVG derivation requires an exact native sum scale"
            # Normalize the stored sum to the native SUM scale so the decimal
            # division sees the same operands as Item_sum_avg.
            return f"(CAST(({sum_sql}) AS DECIMAL(65, {scale})) / ({cnt_sql}))"
        return f"(1.0 * {sum_sql}) / {cnt_sql}"

    def _requires_native_avg_recompute(self, item: SelectItem) -> bool:
        """Use the engine aggregate for AVG on engines with native exact semantics.

        A SUM/COUNT maintenance fold is not equivalent for every exact input:
        PostgreSQL integer division can truncate, numeric display scale is
        data-dependent, and derived UNION projections can have a native result
        type that is lost by the fold. Recomputing the affected group preserves
        the source view's exact precision/scale and approximate rounding
        semantics for those inputs.

        Where `_avg_native_sum_scale` proves the fold exact, AVG is derived from
        the SUM/COUNT columns of the same backing row instead. This is required
        for concurrency correctness, not only speed: a recomputation subquery
        reads the base table through the statement snapshot, which under READ
        COMMITTED predates acquiring the group row lock, so it can miss a
        concurrently committed writer's rows and store a stale AVG next to a
        correct SUM/COUNT. The derived value is computed from the locked row
        itself and is therefore serialized with every other group writer.
        """
        return (
            self.dialect in (Dialect.POSTGRES, Dialect.MYSQL)
            and item.agg_func == AggFunc.AVG
            and self._avg_native_sum_scale(item) is None
        )

    def _var_accum_type(
        self, item: Optional[SelectItem] = None, *, squared: bool = False
    ) -> str:
        if self.dialect == Dialect.POSTGRES:
            return "NUMERIC"
        elif self.dialect == Dialect.MYSQL:
            scale = 12
            if item is not None and item.arg_expr:
                exact_type = self._exact_numeric_precision_scale(item.arg_expr)
                if exact_type is not None:
                    scale = max(scale, exact_type[1])
            if squared:
                scale = min(self._max_decimal_scale(), max(12, scale * 2))
            return f"DECIMAL(65, {scale})"
        return "REAL"

    def _var_sq_sql(self, expr: str) -> str:
        if self.dialect == Dialect.POSTGRES:
            return f"((1.0 * ({expr})::NUMERIC) * ({expr})::NUMERIC)"
        return f"(1.0 * ({expr}) * ({expr}))"

    def _normalize_dialect_type(self, dt: str) -> str:
        s = dt.strip()
        u = s.upper()
        if self.dialect == Dialect.POSTGRES:
            generic_inner = unwrap_generic_array_type(s, Dialect.POSTGRES)
            if generic_inner is not None:
                inner = generic_inner
                norm_inner = self._normalize_dialect_type(inner)
                if inner.strip().upper() == "CHARACTER VARYING":
                    norm_inner = "CHARACTER VARYING"
                return f"{norm_inner}[]"
            elem_raw, brackets = split_array_suffix(s, Dialect.POSTGRES)
            if brackets:
                if elem_raw.upper() in ("CHARACTER VARYING", "VARCHAR"):
                    return f"{elem_raw}{brackets}"
                return f"{self._normalize_dialect_type(elem_raw)}{brackets}"
            if u == "DOUBLE":
                return "DOUBLE PRECISION"
            if u == "CHARACTER VARYING":
                return "VARCHAR(255)"
            if u in ("SMALLSERIAL", "SERIAL2"):
                return "SMALLINT"
            if u in ("SERIAL", "SERIAL4"):
                return "INTEGER"
            if u in ("BIGSERIAL", "SERIAL8"):
                return "BIGINT"
        if self.dialect == Dialect.MYSQL:
            if u == "DOUBLE PRECISION":
                return "DOUBLE"
            if u in ("VARCHAR", "CHAR", "CHARACTER VARYING", "CHARACTER", "TEXT"):
                return "VARCHAR(191)"
        return dt

    def _mysql_has_timestamp_minmax_groupby(self) -> bool:
        """Return True on MySQL/MariaDB when the view groups rows and computes
        MIN/MAX over a TIMESTAMP[(fsp)] expression.

        MySQL 8.4/9.x's internal TempTable hash-aggregation path raises Error 1292
        ("Incorrect datetime value: '0000-00-00 00:00:00[.0000]'") during
        strict-mode INSERT ... SELECT ... GROUP BY when a group holds NULLs for
        MIN/MAX over a TIMESTAMP column. Adding SQL_BIG_RESULT selects sort-based
        streaming GROUP BY, avoiding the broken TempTable path while remaining
        standard, DST-exact syntax on both MySQL and MariaDB.
        """
        if self.dialect != Dialect.MYSQL:
            return False
        has_grp = bool(self._effective_group_by_exprs or self.view.group_by_cols)
        raw_tokens = _raw_select_tokens(self.view.raw_select_sql or "", self.dialect)
        if not has_grp and not any(tok.token_type == SQLGlotTokenType.GROUP_BY for tok in raw_tokens):
            return False
        items = list(self._working_select_items) or list(self.view.select_items)
        for it in items:
            if it.is_aggregate and it.agg_func in (AggFunc.MIN, AggFunc.MAX):
                dt = self._infer_expr_storage_type_or_none(it) or ""
                if type_head_word(dt, Dialect.MYSQL) == "TIMESTAMP":
                    return True
        if self.strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC and any(
            _is_word_or_ident_token(tok)
            and tok.token_type != SQLGlotTokenType.IDENTIFIER
            and tok.text.upper() in ("MIN", "MAX")
            and nxt.token_type == SQLGlotTokenType.L_PAREN
            for tok, nxt in zip(raw_tokens, raw_tokens[1:])
        ):
            for tbl in self.view.referenced_tables:
                ts = self._schemas_lower.get(tbl.lower())
                if ts is None:
                    continue
                for col in ts.columns.values():
                    if type_head_word(col.data_type, Dialect.MYSQL) == "TIMESTAMP":
                        return True
        return False

    def _mysql_groupby_select_keyword(self) -> str:
        return "SELECT SQL_BIG_RESULT" if self._mysql_has_timestamp_minmax_groupby() else "SELECT"

    def _mysql_inject_big_result_if_needed(self, sql: str) -> str:
        if not self._mysql_has_timestamp_minmax_groupby():
            return sql
        tok_sel = _find_top_level_token(sql, (SQLGlotTokenType.SELECT,), dialect=self.dialect)
        if tok_sel is None:
            return sql
        after_select = tok_sel.end + 1  # a token's ``end`` is its last character
        tail = sql[after_select:]
        tail_toks = _tokenize_sql(tail, read=_sqlglot_dialect(self.dialect))
        if (
            tail_toks
            and tail_toks[0].token_type != SQLGlotTokenType.IDENTIFIER
            and tail_toks[0].text.upper() == "SQL_BIG_RESULT"
        ):
            return sql
        return f"{sql[:after_select]} SQL_BIG_RESULT{tail}"

    def _mysql_apply_locking_read(self, sql: str) -> str:
        """Append ``LOCK IN SHARE MODE`` to every table-reading ``SELECT`` scope
        inside ``sql`` on MySQL/MariaDB.

        Under MySQL/MariaDB ``READ COMMITTED`` (and ``REPEATABLE READ`` when an
        earlier read opened a snapshot), a trigger recomputation query without
        an explicit locking read evaluates against a stale read view that
        predates the backing-row lock (e.g. opened by an outer
        ``INSERT ... SELECT``, ``UPDATE ... (SELECT ...)``, or ``JOIN``
        partner read). InnoDB also does not propagate an outer
        ``LOCK IN SHARE MODE`` into materialized derived tables or CTEs, so
        every inner table-reading ``SELECT`` scope must carry its own
        ``LOCK IN SHARE MODE``.

        Unparenthesized set-operation arms (``UNION``/``INTERSECT``/``EXCEPT``)
        are wrapped as ``(SELECT ... LOCK IN SHARE MODE)`` while keeping any
        set-operation-level ``ORDER BY``/``LIMIT`` outside the arm parentheses.
        MySQL 8.0.19+ ``TABLE tbl`` set-operation arms are rewritten to
        ``(SELECT * FROM tbl LOCK IN SHARE MODE)``. Scopes with no ``FROM``,
        unquoted pure ``FROM DUAL``, ``JSON_TABLE(...)`` (MySQL 8.4 error 3569),
        existing or enclosing set-operation locking clauses, ``INTO``, or
        references to ``self.watermark_catalog_table`` are left unmodified.
        """
        if self.dialect != Dialect.MYSQL or not sql or not sql.strip():
            return sql
        toks = _tokenize_sql(sql, read="mysql")
        if not toks:
            return sql
        n = len(toks)
        depths: List[int] = [0] * n
        open_to_close: Dict[int, int] = {}
        enclosing_open: List[int] = [-1] * n
        paren_stack: List[int] = []
        cur_d = 0
        for idx, tk in enumerate(toks):
            if tk.token_type == SQLGlotTokenType.L_PAREN:
                enclosing_open[idx] = paren_stack[-1] if paren_stack else -1
                depths[idx] = cur_d
                paren_stack.append(idx)
                cur_d += 1
            elif tk.token_type == SQLGlotTokenType.R_PAREN:
                if paren_stack:
                    op_idx = paren_stack.pop()
                    open_to_close[op_idx] = idx
                cur_d = max(0, cur_d - 1)
                depths[idx] = cur_d
                enclosing_open[idx] = paren_stack[-1] if paren_stack else -1
            else:
                depths[idx] = cur_d
                enclosing_open[idx] = paren_stack[-1] if paren_stack else -1

        setop_types = (
            SQLGlotTokenType.UNION,
            SQLGlotTokenType.INTERSECT,
            SQLGlotTokenType.EXCEPT,
        )
        setop_tail_types = (
            SQLGlotTokenType.ORDER_BY,
            SQLGlotTokenType.LIMIT,
            SQLGlotTokenType.OFFSET,
            SQLGlotTokenType.FETCH,
        )
        from_terminators = (
            SQLGlotTokenType.WHERE,
            SQLGlotTokenType.GROUP_BY,
            SQLGlotTokenType.HAVING,
            SQLGlotTokenType.WINDOW,
            SQLGlotTokenType.ORDER_BY,
            SQLGlotTokenType.LIMIT,
            SQLGlotTokenType.OFFSET,
            SQLGlotTokenType.FETCH,
            SQLGlotTokenType.FOR,
            SQLGlotTokenType.LOCK,
            SQLGlotTokenType.INTO,
        )
        wm_cat_parts: Tuple[str, ...] = ()
        if self.watermark_catalog_table:
            wm_cat_parts = tuple(
                p.strip("`\" ").lower()
                for p in self.watermark_catalog_table.split(".")
                if p.strip("`\" ")
            )

        def _is_locking_or_into_at(pos: int) -> bool:
            if pos >= n:
                return False
            tt = toks[pos].token_type
            if tt in (SQLGlotTokenType.LOCK, SQLGlotTokenType.INTO):
                return True
            if (
                tt == SQLGlotTokenType.FOR
                and pos + 1 < n
                and toks[pos + 1].text.upper() in ("UPDATE", "SHARE", "KEY", "NO")
            ):
                return True
            return False

        def _is_preceded_by_setop(pos: int, d: int) -> bool:
            p = pos - 1
            while p >= 0 and depths[p] == d and toks[p].text.upper() in ("ALL", "DISTINCT"):
                p -= 1
            return p >= 0 and depths[p] == d and toks[p].token_type in setop_types

        def _chain_has_outer_lock_or_into(start_pos: int, chain_d: int) -> bool:
            k = start_pos
            while k < n:
                if depths[k] < chain_d:
                    break
                if depths[k] > chain_d:
                    k += 1
                    continue
                if toks[k].token_type == SQLGlotTokenType.SEMICOLON:
                    break
                if toks[k].token_type == SQLGlotTokenType.L_PAREN and k in open_to_close:
                    k = open_to_close[k] + 1
                    continue
                if _is_locking_or_into_at(k):
                    return True
                k += 1
            return False

        def _matches_wm_cat_at(pos: int) -> bool:
            if not wm_cat_parts:
                return False
            if len(wm_cat_parts) == 1:
                return toks[pos].text.strip("`\" ").lower() == wm_cat_parts[0]
            # Match schema.table (with DOT tokens between parts)
            if pos + 2 * len(wm_cat_parts) - 2 >= n:
                return False
            for part_idx, want in enumerate(wm_cat_parts):
                t_pos = pos + 2 * part_idx
                if toks[t_pos].text.strip("`\" ").lower() != want:
                    return False
                if part_idx > 0 and toks[t_pos - 1].token_type != SQLGlotTokenType.DOT:
                    return False
            return True

        # Collect (start_offset, end_offset, sort_key, replacement_text) edits; apply back-to-front.
        edits: List[Tuple[int, int, int, str]] = []
        for i, tk in enumerate(toks):
            d = depths[i]

            # Handle MySQL 8.0.19+ explicit TABLE <tbl> set-operation arms or statements.
            if tk.token_type == SQLGlotTokenType.TABLE:
                prev_tok = toks[i - 1] if i > 0 else None
                at_query_start = (
                    prev_tok is None
                    or prev_tok.token_type in (SQLGlotTokenType.L_PAREN, SQLGlotTokenType.SEMICOLON)
                    or _is_preceded_by_setop(i, d)
                )
                if not at_query_start or i + 1 >= n:
                    continue
                tbl_start = i + 1
                tbl_end_idx = tbl_start
                while (
                    tbl_end_idx + 2 < n
                    and toks[tbl_end_idx + 1].token_type == SQLGlotTokenType.DOT
                    and depths[tbl_end_idx + 1] == d
                ):
                    tbl_end_idx += 2
                if _matches_wm_cat_at(tbl_start):
                    continue
                preceded_setop = _is_preceded_by_setop(i, d)
                after_idx = tbl_end_idx + 1
                followed_setop = (
                    after_idx < n
                    and depths[after_idx] == d
                    and toks[after_idx].token_type in setop_types
                )
                # Check enclosing parenthesized set-op arm or trailing set-op lock/INTO
                if preceded_setop or followed_setop:
                    if _chain_has_outer_lock_or_into(after_idx, d):
                        continue
                else:
                    if after_idx < n and depths[after_idx] == d and _is_locking_or_into_at(after_idx):
                        continue
                    encl = enclosing_open[i]
                    if encl >= 0 and encl in open_to_close:
                        encl_d = depths[encl]
                        encl_close = open_to_close[encl]
                        encl_is_setop = _is_preceded_by_setop(encl, encl_d) or (
                            encl_close + 1 < n
                            and depths[encl_close + 1] == encl_d
                            and toks[encl_close + 1].token_type in setop_types
                        )
                        if encl_is_setop and _chain_has_outer_lock_or_into(encl_close + 1, encl_d):
                            continue
                tbl_sql = sql[toks[tbl_start].start : toks[tbl_end_idx].end + 1]
                if preceded_setop or followed_setop:
                    edits.append(
                        (tk.start, toks[tbl_end_idx].end + 1, 0, f"(SELECT * FROM {tbl_sql} LOCK IN SHARE MODE)")
                    )
                    continue
                # A standalone (or parenthesized) ``TABLE t ORDER BY ... LIMIT ...``: the
                # locking clause must follow the trailing ORDER BY/LIMIT/OFFSET tail, so
                # rewrite only ``TABLE t`` and insert the lock after that tail (edits of
                # nested scopes inside the tail stay independent).
                tail_end = toks[tbl_end_idx].end + 1
                k_t = tbl_end_idx + 1
                while (
                    k_t < n
                    and depths[k_t] >= d
                    and toks[k_t].token_type not in (SQLGlotTokenType.SEMICOLON, *setop_types)
                ):
                    if depths[k_t] == d and _is_locking_or_into_at(k_t):
                        break
                    tail_end = toks[k_t].end + 1
                    k_t += 1
                if k_t < n and depths[k_t] == d and _is_locking_or_into_at(k_t):
                    continue
                edits.append((tk.start, toks[tbl_end_idx].end + 1, 0, f"SELECT * FROM {tbl_sql}"))
                edits.append((tail_end, tail_end, 1, " LOCK IN SHARE MODE"))
                continue

            if tk.token_type != SQLGlotTokenType.SELECT:
                continue

            preceded_by_setop = _is_preceded_by_setop(i, d)
            followed_by_setop = False
            has_from = False
            in_from_clause = False
            from_idx = -1
            from_is_dual = False
            has_join_or_comma = False
            has_json_table = False
            has_lock = False
            has_into = False
            reads_wm_cat = False

            j = i + 1
            while j < n:
                if depths[j] < d:
                    break
                if depths[j] > d:
                    j += 1
                    continue
                tt = toks[j].token_type
                raw_tok_up = sql[toks[j].start : toks[j].end + 1].upper()
                if tt == SQLGlotTokenType.SEMICOLON:
                    break
                if tt in setop_types:
                    followed_by_setop = True
                    break
                if preceded_by_setop and tt in setop_tail_types:
                    break
                if tt == SQLGlotTokenType.FROM:
                    has_from = True
                    in_from_clause = True
                    from_idx = j
                elif tt in from_terminators:
                    in_from_clause = False
                if in_from_clause:
                    if tt in (SQLGlotTokenType.JOIN, SQLGlotTokenType.COMMA):
                        has_join_or_comma = True
                    # Only treat unquoted JSON_TABLE(...) function call as a JSON_TABLE
                    # source (not quoted `json_table` table/alias/column names).
                    if (
                        raw_tok_up == "JSON_TABLE"
                        and j + 1 < n
                        and toks[j + 1].token_type == SQLGlotTokenType.L_PAREN
                        and (
                            j == 0
                            or toks[j - 1].token_type
                            not in (SQLGlotTokenType.DOT, SQLGlotTokenType.ALIAS)
                        )
                    ):
                        has_json_table = True
                    # Only treat unquoted bare DUAL (not `dual` or schema.dual) as dummy DUAL.
                    if (
                        j == from_idx + 1
                        and raw_tok_up == "DUAL"
                        and not (j + 1 < n and toks[j + 1].token_type == SQLGlotTokenType.DOT)
                    ):
                        from_is_dual = True
                    if _matches_wm_cat_at(j):
                        reads_wm_cat = True
                if tt == SQLGlotTokenType.LOCK:
                    has_lock = True
                elif (
                    tt == SQLGlotTokenType.FOR
                    and j + 1 < n
                    and toks[j + 1].text.upper() in ("UPDATE", "SHARE", "KEY", "NO")
                ):
                    has_lock = True
                elif tt == SQLGlotTokenType.INTO:
                    has_into = True
                j += 1

            if (
                not has_from
                or (from_is_dual and not has_join_or_comma)
                or has_json_table
                or has_lock
                or has_into
                or reads_wm_cat
            ):
                continue

            # If this SELECT is a set-operation arm (either unparenthesized at
            # depth d, or wrapped directly inside (...) adjacent to a set
            # operator at depth d - 1), skip if an outer locking clause or INTO
            # governs the compound query.
            if preceded_by_setop or followed_by_setop:
                if _chain_has_outer_lock_or_into(j, d):
                    continue
            else:
                encl = enclosing_open[i]
                if encl >= 0 and encl in open_to_close and encl + 1 == i:
                    encl_d = depths[encl]
                    encl_close = open_to_close[encl]
                    encl_is_setop = _is_preceded_by_setop(encl, encl_d) or (
                        encl_close + 1 < n
                        and depths[encl_close + 1] == encl_d
                        and toks[encl_close + 1].token_type in setop_types
                    )
                    if encl_is_setop and _chain_has_outer_lock_or_into(encl_close + 1, encl_d):
                        continue

            end_pos = toks[j - 1].end + 1
            if preceded_by_setop or followed_by_setop:
                edits.append((tk.start, tk.start, 0, "("))
                edits.append((end_pos, end_pos, 1, " LOCK IN SHARE MODE)"))
            else:
                edits.append((end_pos, end_pos, 1, " LOCK IN SHARE MODE"))

        if not edits:
            return sql
        out = sql
        for start_p, end_p, _ord, txt in sorted(edits, key=lambda e: (e[0], e[2]), reverse=True):
            out = out[:start_p] + txt + out[end_p:]
        return out

    def _infer_cte_or_subquery_col_type(
        self,
        col_name: str,
        *,
        _seen_ctes: Optional[frozenset[str]] = None,
        _outer_only: bool = False,
    ) -> Optional[str]:
        raw_col = col_name.strip()
        if not raw_col or not _is_simple_column_expr(raw_col, dialect=self.dialect):
            return None
        qual_low: Optional[str] = None
        if "." in raw_col:
            q_part, c_part = raw_col.rsplit(".", 1)
            qual_low = _unquote_ident(q_part, dialect=self.dialect).strip().lower() or None
            ident = _unquote_ident(c_part, dialect=self.dialect).strip()
        else:
            ident = _unquote_ident(raw_col, dialect=self.dialect).strip()
        if not ident:
            return None
        seen_ctes: frozenset[str] = _seen_ctes or frozenset()
        active_ctes_attr = "_active_cte_type_infer"
        active_ctes: Set[str] = getattr(self, active_ctes_attr, set())
        try:
            q_ast = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None

        cte_by_name: Dict[str, sqlglot_exp.CTE] = {}
        cte_order: List[Tuple[str, sqlglot_exp.CTE]] = []
        for cte in q_ast.find_all(sqlglot_exp.CTE):
            cname = (cte.alias_or_name or "").lower()
            if cname:
                cte_by_name[cname] = cte
                cte_order.append((cname, cte))

        def _branch_scoped_ctx(br_select: sqlglot_exp.Select) -> Any:
            from_node = br_select.args.get("from_") or br_select.args.get("from")
            br_tables: List[sqlglot_exp.Table] = []
            if from_node is not None and isinstance(from_node.this, sqlglot_exp.Table):
                br_tables.append(from_node.this)
            for jn in br_select.args.get("joins") or ():
                if isinstance(jn.this, sqlglot_exp.Table):
                    br_tables.append(jn.this)
            if not br_tables:
                return self
            primary_t = br_tables[0]
            ts_primary = self._schemas_lower.get(primary_t.name.lower())
            if ts_primary is None:
                return self
            br_joins = tuple(
                JoinSpec(
                    join_type="FROM" if idx == 0 else "JOIN",
                    table_name=t.name,
                    alias=t.alias or t.name,
                )
                for idx, t in enumerate(br_tables)
            )
            br_view = ViewSpec(
                view_name=self.view.view_name,
                raw_select_sql=br_select.sql(_sqlglot_dialect(self.dialect)),
                base_table=primary_t.name,
                joins=br_joins,
                referenced_tables=tuple(t.name for t in br_tables),
                select_items=(),
                native_scalar_types=self.view.native_scalar_types,
                native_aggregates=self.view.native_aggregates,
                engine_read_columns=self.view.engine_read_columns,
            )
            return self.with_ir(primary_schema=ts_primary, view=br_view)

        def _branch_table_alias_map(br_select: sqlglot_exp.Select) -> Dict[str, str]:
            out_map: Dict[str, str] = {}
            from_node = br_select.args.get("from_") or br_select.args.get("from")
            if from_node is not None and isinstance(from_node.this, sqlglot_exp.Table):
                t = from_node.this
                out_map[(t.alias_or_name or t.name).lower()] = t.name.lower()
            for jn in br_select.args.get("joins") or ():
                if isinstance(jn.this, sqlglot_exp.Table):
                    t = jn.this
                    out_map[(t.alias_or_name or t.name).lower()] = t.name.lower()
            return out_map

        def _infer_alias_expr_type(inner: Any, br_ctx: Any) -> Optional[str]:
            if isinstance(inner, sqlglot_exp.Count):
                return self._int_type()
            if isinstance(inner, sqlglot_exp.Window):
                win_sql = inner.sql(_sqlglot_dialect(self.dialect))
                win_t = br_ctx._window_aggregate_storage_type(win_sql)
                if win_t is not None:
                    return win_t
                ast_t = br_ctx._infer_ast_expr_storage_type(win_sql)
                if ast_t is not None:
                    return ast_t
                win_fn = inner.this
                while isinstance(win_fn, sqlglot_exp.Expr):
                    if isinstance(
                        win_fn,
                        (sqlglot_exp.Filter, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls),
                    ) and isinstance(win_fn.this, sqlglot_exp.Expr):
                        win_fn = win_fn.this
                        continue
                    unwrapped_win = _unwrap_pg_catalog_agg_node(win_fn, self.dialect)
                    if unwrapped_win is not None and unwrapped_win is not win_fn:
                        win_fn = unwrapped_win
                        continue
                    break
                win_fn_name = (
                    str(win_fn.name).upper()
                    if isinstance(win_fn, sqlglot_exp.Anonymous)
                    else (win_fn.__class__.__name__ if win_fn is not None else "")
                )
                if win_fn is not None and win_fn_name in ("Ntile", "NTILE") and self.dialect == Dialect.POSTGRES:
                    return "INTEGER"
                if win_fn is not None and win_fn_name in (
                    "RowNumber",
                    "Rank",
                    "DenseRank",
                    "Ntile",
                    "Count",
                    "ROW_NUMBER",
                    "RANK",
                    "DENSE_RANK",
                    "NTILE",
                    "COUNT",
                ):
                    return self._int_type()
                return None
            if isinstance(inner, sqlglot_exp.Sum):
                arg_expr = inner.this.sql() if inner.this is not None else ""
                sum_item = SelectItem(
                    raw_expr=inner.sql(),
                    alias=ident,
                    is_aggregate=True,
                    agg_func=AggFunc.SUM,
                    arg_expr=arg_expr,
                )
                return br_ctx._sum_result_storage_type(sum_item)
            if isinstance(inner, (sqlglot_exp.Min, sqlglot_exp.Max)):
                if self.dialect == Dialect.SQLITE:
                    return "BLOB"
                agg_item = _parse_single_agg_expr(
                    inner.sql(_sqlglot_dialect(self.dialect)), ident, dialect=self.dialect
                )
                if agg_item is not None and agg_item.agg_func is not None:
                    return br_ctx._infer_expr_storage_type_or_none(agg_item) or br_ctx._infer_expr_storage_type(agg_item)
                c_arg = br_ctx._lookup_col_def(
                    inner.this.sql().strip() if isinstance(inner.this, sqlglot_exp.Expr) else None
                )
                if c_arg:
                    return br_ctx._minmax_result_type(
                        self._normalize_dialect_type(c_arg.data_type),
                        inner.this.sql(_sqlglot_dialect(self.dialect)) if isinstance(inner.this, sqlglot_exp.Expr) else None,
                    )
                return self._float_type()
            if isinstance(inner, sqlglot_exp.Avg):
                arg_expr = inner.this.sql() if inner.this is not None else ""
                return br_ctx._avg_result_storage_type_for_expr(arg_expr)
            if isinstance(inner, (sqlglot_exp.AggFunc, sqlglot_exp.Anonymous)) and not isinstance(inner, sqlglot_exp.Count):
                agg_item = _parse_single_agg_expr(
                    inner.sql(_sqlglot_dialect(self.dialect)), ident, dialect=self.dialect
                )
                if agg_item is not None and agg_item.agg_func is not None:
                    return br_ctx._infer_expr_storage_type_or_none(agg_item) or br_ctx._infer_expr_storage_type(agg_item)
            if isinstance(inner, (sqlglot_exp.AggFunc, sqlglot_exp.Func, sqlglot_exp.Anonymous)):
                fn_up = (inner.sql_name().upper() if hasattr(inner, "sql_name") else "") or inner.name.upper()
                if fn_up == "NTILE" and self.dialect == Dialect.POSTGRES:
                    return "INTEGER"
                if fn_up in ("COUNT", "ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "BIT_AND", "BIT_OR", "BIT_XOR", "BITWISEANDAGG", "BITWISEORAGG", "BITWISEXORAGG", "BOOL_AND", "BOOL_OR", "LOGICALAND", "LOGICALOR"):
                    return self._int_type()
                if fn_up in ("SUM", "TOTAL", "AVG", "VAR_POP", "VARIANCE", "VARIANCE_POP", "VARIANCEPOP", "VAR_SAMP", "VARSAMP", "STDDEV_POP", "STDDEV", "STD", "STDDEV_SAMP", "STDDEVSAMP"):
                    return self._float_type()
            return None

        def _infer_relation_branches_col_type(
            root_query: Any,
            header_cols: Optional[List[str]] = None,
            owner_cte_name: Optional[str] = None,
        ) -> Optional[str]:
            if owner_cte_name and (owner_cte_name in seen_ctes or owner_cte_name in active_ctes):
                return None
            all_arms, arm_tree = _set_operation_arm_tree(root_query)
            branches: List[sqlglot_exp.Select] = []
            branch_arm_ids: List[int] = []
            for arm_i, arm_node in enumerate(all_arms):
                if isinstance(arm_node, sqlglot_exp.Select):
                    branches.append(arm_node)
                    branch_arm_ids.append(arm_i)
            if not branches:
                return None
            inner_query = branches[0]
            col_pos: Optional[int] = None
            if header_cols and ident.lower() in header_cols:
                col_pos = header_cols.index(ident.lower())
            if col_pos is None:
                for p_i, proj in enumerate(inner_query.expressions):
                    c_name = proj.alias or (proj.this.name if isinstance(proj, sqlglot_exp.Alias) else proj.name)
                    if c_name.lower() == ident.lower():
                        col_pos = p_i
                        break
            if col_pos is None:
                return None

            next_seen = seen_ctes | ({owner_cte_name} if owner_cte_name else set())
            added_active: Optional[str] = None
            if owner_cte_name and owner_cte_name not in active_ctes:
                if not hasattr(self, active_ctes_attr):
                    setattr(self, active_ctes_attr, active_ctes)
                active_ctes.add(owner_cte_name)
                added_active = owner_cte_name
            try:
                b_types: List[str] = []
                b_exp_colls: List[Optional[str]] = []
                b_ids: List[int] = []
                has_null_b = False
                has_unmodelled_b = False
                has_str_lit_b = False
                sg_d = _sqlglot_dialect(self.dialect)
                for br_i, br in enumerate(branches):
                    if col_pos >= len(br.expressions):
                        continue
                    br_alias_map = _branch_table_alias_map(br)
                    # Skip recursive self-reference branches of WITH RECURSIVE CTEs;
                    # SQL types recursive CTE columns from the non-recursive anchor branch(es).
                    if owner_cte_name and owner_cte_name in br_alias_map.values():
                        continue
                    proj_e = br.expressions[col_pos]
                    src_e = proj_e.this if isinstance(proj_e, sqlglot_exp.Alias) else proj_e
                    while isinstance(src_e, sqlglot_exp.Paren):
                        src_e = src_e.this
                    if isinstance(src_e, sqlglot_exp.Null):
                        has_null_b = True
                        continue
                    if isinstance(src_e, sqlglot_exp.Literal):
                        if self.dialect == Dialect.POSTGRES and src_e.args.get("is_string"):
                            has_str_lit_b = True
                        else:
                            b_types.append(self._literal_storage_type(src_e))
                            b_exp_colls.append(None)
                            b_ids.append(branch_arm_ids[br_i])
                        continue
                    br_ctx = _branch_scoped_ctx(br)
                    br_expr_sql = src_e.sql(sg_d).strip()
                    exp_c = br_ctx._infer_pg_explicit_expr_collation(br_expr_sql) if self.dialect == Dialect.POSTGRES else None
                    # First handle aggregates/windows inside the branch projection.
                    agg_t = _infer_alias_expr_type(src_e, br_ctx)
                    if agg_t is not None:
                        b_types.append(agg_t)
                        b_exp_colls.append(exp_c)
                        b_ids.append(branch_arm_ids[br_i])
                        continue
                    if isinstance(src_e, sqlglot_exp.Column) and not isinstance(src_e.this, sqlglot_exp.Star):
                        # The column's own scope chain first (scope_resolver); a provably
                        # ambiguous column (conflicting types, e.g. a USING/NATURAL merged
                        # column of differently typed tables) is refused, never guessed.
                        scoped = ScopeResolver(q_ast, self._schemas_lower).resolve(src_e)
                        if scoped.status == SCOPE_CONFLICT:
                            raise UnsupportedMaterializedViewError(
                                f"The type of set-operation column {ident} cannot be derived: its arm reads "
                                f"{src_e.sql(sg_d)}, which resolves to columns of different types ({scoped.reason}); "
                                "cast the arm to an explicit type."
                            )
                        c_src = (
                            scoped.column
                            if scoped.status == SCOPE_BASE and scoped.column is not None
                            else br_ctx._lookup_col_def(br_expr_sql) or br_ctx._lookup_col_def(src_e.name)
                        )
                        if c_src is not None:
                            b_types.append(c_src.data_type)
                            b_exp_colls.append(exp_c)
                            b_ids.append(branch_arm_ids[br_i])
                            continue
                        # Column may come from an earlier CTE referenced in this branch's FROM/JOIN.
                        ref_cte: Optional[str] = None
                        if src_e.table:
                            cand_t = br_alias_map.get(src_e.table.lower(), src_e.table.lower())
                            if cand_t in cte_by_name and cand_t not in next_seen:
                                ref_cte = cand_t
                        else:
                            for t_name in br_alias_map.values():
                                if t_name in cte_by_name and t_name not in next_seen:
                                    ref_cte = t_name
                                    break
                        if ref_cte is not None:
                            cte_ref_t = self._infer_cte_or_subquery_col_type(
                                f"{ref_cte}.{src_e.name}", _seen_ctes=next_seen
                            )
                            if cte_ref_t is not None:
                                b_types.append(cte_ref_t)
                                b_exp_colls.append(exp_c)
                                b_ids.append(branch_arm_ids[br_i])
                                continue
                    # Fallback to AST expression inference within this branch's scope
                    # (guarded against CTE recursion via active_ctes).
                    if br_expr_sql and not (
                        isinstance(src_e, sqlglot_exp.Column) and src_e.name.lower() == ident.lower()
                    ):
                        ast_t = br_ctx._infer_ast_expr_storage_type(br_expr_sql)
                        if ast_t is not None:
                            if self.dialect == Dialect.POSTGRES and br_ctx._pg_type_supports_collation(ast_t):
                                c_coll = br_ctx._infer_pg_expr_collation(br_expr_sql)
                                if c_coll:
                                    ast_t = f"{split_trailing_collate(ast_t, Dialect.POSTGRES)[0]}{c_coll}"
                            b_types.append(ast_t)
                            b_exp_colls.append(exp_c)
                            b_ids.append(branch_arm_ids[br_i])
                            continue
                    if (
                        self.dialect == Dialect.POSTGRES
                        and not isinstance(src_e, sqlglot_exp.Column)
                        and not re.match(r"\s*ROW\s*\(", br_expr_sql, flags=re.IGNORECASE)
                        and self._pg_explicit_cast_target(br_expr_sql) is None
                    ):
                        has_unmodelled_b = True
                if self.dialect == Dialect.POSTGRES and has_unmodelled_b and not b_types and not has_str_lit_b and not has_null_b:
                    raise UnsupportedMaterializedViewError(
                        f"A PostgreSQL set-operation column ({ident}) whose arms all have result types the "
                        "compiler does not model (for example a jsonb/bytea/interval-valued expression) cannot be "
                        "typed without asking the server; cast the arms to an explicit type."
                    )
                if not b_types and has_str_lit_b:
                    b_types.append("TEXT")
                    b_exp_colls.append(None)
                    b_ids.append(branch_arm_ids[0])
                if b_types:
                    if len(branches) > 1:
                        return self._common_storage_type(
                            b_types,
                            has_null=has_null_b or (self.dialect == Dialect.POSTGRES and has_str_lit_b),
                            explicit_colls=b_exp_colls if self.dialect == Dialect.POSTGRES else None,
                            arm_ids=b_ids,
                            arm_tree=arm_tree,
                        )
                    t0 = b_types[0]
                    if self.dialect == Dialect.POSTGRES:
                        tp0, ct0 = self._pg_split_type_and_collation(t0)
                        if re.sub(r"\s+", " ", tp0.upper()).strip() in ("CHARACTER VARYING", "VARCHAR"):
                            return f"VARCHAR{ct0}"
                    return self._normalize_dialect_type(t0)
                return None
            finally:
                if added_active is not None:
                    active_ctes.discard(added_active)

        def _cte_hdr_cols(cte_node: sqlglot_exp.CTE) -> Optional[List[str]]:
            table_alias = cte_node.args.get("alias")
            if isinstance(table_alias, sqlglot_exp.TableAlias) and table_alias.columns:
                return [c.name.lower() for c in table_alias.columns]
            return None

        # 1. Resolve against the outermost query's FROM / JOIN relations FIRST so
        #    qualifiers (u1.v vs u2.v), nested CTEs (u2 over u1), and outer derived
        #    subqueries shadowing inner CTE columns (COUNT(*) AS txt over u.txt) all
        #    follow SQL lexical scoping.
        outer_select = q_ast
        while isinstance(outer_select, sqlglot_exp.Subquery):
            outer_select = outer_select.this
        if isinstance(outer_select, sqlglot_exp.Select):
            outer_rels: List[Tuple[Optional[str], Any]] = []
            from_node = outer_select.args.get("from_") or outer_select.args.get("from")
            if from_node is not None and from_node.this is not None:
                outer_rels.append(((from_node.this.alias or getattr(from_node.this, "name", "") or "").lower() or None, from_node.this))
            for jn in outer_select.args.get("joins") or ():
                if jn.this is not None:
                    outer_rels.append(((jn.this.alias or getattr(jn.this, "name", "") or "").lower() or None, jn.this))
            for rel_alias, rel_node in outer_rels:
                if qual_low is not None and rel_alias != qual_low:
                    continue
                if isinstance(rel_node, sqlglot_exp.Subquery):
                    table_alias = rel_node.args.get("alias")
                    hdr_cols = (
                        [c.name.lower() for c in table_alias.columns]
                        if isinstance(table_alias, sqlglot_exp.TableAlias) and table_alias.columns
                        else None
                    )
                    res = _infer_relation_branches_col_type(rel_node.this, hdr_cols)
                    if res is not None:
                        return res
                elif isinstance(rel_node, sqlglot_exp.Table):
                    t_low = rel_node.name.lower()
                    if t_low in cte_by_name:
                        cte_n = cte_by_name[t_low]
                        res = _infer_relation_branches_col_type(
                            cte_n.this, _cte_hdr_cols(cte_n), owner_cte_name=t_low
                        )
                        if res is not None:
                            return res

        if _outer_only:
            return None

        # 2. If qualified with an explicit CTE or subquery name (e.g. from a nested
        #    branch lookup `u1.v`), match that named CTE/subquery directly.
        if qual_low is not None:
            if qual_low in cte_by_name:
                cte_n = cte_by_name[qual_low]
                res = _infer_relation_branches_col_type(
                    cte_n.this, _cte_hdr_cols(cte_n), owner_cte_name=qual_low
                )
                if res is not None:
                    return res
            for subq in q_ast.find_all(sqlglot_exp.Subquery):
                if (subq.alias or "").lower() == qual_low:
                    table_alias = subq.args.get("alias")
                    hdr_cols = (
                        [c.name.lower() for c in table_alias.columns]
                        if isinstance(table_alias, sqlglot_exp.TableAlias) and table_alias.columns
                        else None
                    )
                    res = _infer_relation_branches_col_type(subq.this, hdr_cols)
                    if res is not None:
                        return res

        # 3. Fallback: check set-operation CTEs (in reverse declaration order so later
        #    CTEs win over earlier ones) and set-operation subqueries before generic aliases.
        for cname, cte_n in reversed(cte_order):
            cte_body = cte_n.this
            while isinstance(cte_body, sqlglot_exp.Subquery):
                cte_body = cte_body.this
            if isinstance(cte_body, sqlglot_exp.SetOperation):
                res = _infer_relation_branches_col_type(
                    cte_n.this, _cte_hdr_cols(cte_n), owner_cte_name=cname
                )
                if res is not None:
                    return res

        for subq in q_ast.find_all(sqlglot_exp.Subquery):
            sub_body = subq.this
            while isinstance(sub_body, sqlglot_exp.Subquery):
                sub_body = sub_body.this
            if isinstance(sub_body, sqlglot_exp.SetOperation):
                table_alias = subq.args.get("alias")
                hdr_cols = (
                    [c.name.lower() for c in table_alias.columns]
                    if isinstance(table_alias, sqlglot_exp.TableAlias) and table_alias.columns
                    else None
                )
                res = _infer_relation_branches_col_type(subq.this, hdr_cols)
                if res is not None:
                    return res

        for alias_node in q_ast.find_all(sqlglot_exp.Alias):
            if alias_node.alias.lower() == ident.lower():
                inner = alias_node.this
                agg_t = _infer_alias_expr_type(inner, self)
                if agg_t is not None:
                    return agg_t
                if isinstance(inner, sqlglot_exp.Column) and not isinstance(inner.this, sqlglot_exp.Star):
                    c_def = self._lookup_col_def(inner.name)
                    if c_def:
                        return self._normalize_dialect_type(c_def.data_type)

        for cname, cte_n in reversed(cte_order):
            res = _infer_relation_branches_col_type(
                cte_n.this, _cte_hdr_cols(cte_n), owner_cte_name=cname
            )
            if res is not None:
                return res

        if "." in col_name:
            c_base = self._lookup_col_def(ident)
            if c_base:
                return self._normalize_dialect_type(c_base.data_type)

        return None

    def _scoped_base_column(self, root: Any, col: Any) -> Optional[ColumnDef]:
        """The declared base-table column ``col`` (a node of ``root``) resolves
        to through its own scope chain (scope_resolver.ScopeResolver); a column
        the resolver cannot prove falls back to the unscoped name lookup ONLY
        when it is not provably ambiguous (never for a conflicting type)."""
        res = ScopeResolver(root, self._schemas_lower).resolve(col)
        if res.status == SCOPE_BASE and res.column is not None:
            return res.column
        if res.status == SCOPE_CONFLICT:
            return None
        return self._lookup_col_def(col.sql().strip()) or self._lookup_col_def(col.name)

    def _scope_sources(self, select: Any) -> List[Tuple[str, Optional[str]]]:
        """(name or alias, base table name | None) of a SELECT's FROM/JOIN
        sources. None marks a derived table, a CTE or anything else whose
        columns are not declared base-table columns."""
        root = select
        while root.parent is not None:
            root = root.parent
        cte_names = {c.alias.lower() for c in root.find_all(sqlglot_exp.CTE) if c.alias}
        out: List[Tuple[str, Optional[str]]] = []
        from_clause = select.args.get("from_") or select.args.get("from")
        srcs: List[Any] = [getattr(from_clause, "this", None)] if from_clause is not None else []
        srcs += [getattr(j, "this", None) for j in (select.args.get("joins") or ())]
        for src in srcs:
            if src is None:
                continue
            if isinstance(src, sqlglot_exp.Table) and src.name:
                t_name = src.name.lower()
                base = None if t_name in cte_names else (t_name if t_name in self._schemas_lower else None)
                out.append(((src.alias or src.name).lower(), base))
                if src.alias:
                    out.append((src.name.lower(), base))
            else:
                alias = getattr(src, "alias", "") or ""
                out.append((alias.lower(), None))
        return out

    _OUTER_REFERENCE = "\x00outer"

    def _resolve_scoped_column(self, col: Any) -> Optional[str]:
        """Base table of a column reference, resolved through its scope
        chain: the innermost SELECT's own sources first, then each enclosing
        SELECT (correlated references). None (unknown) when the column comes
        from a derived table or CTE, or cannot be resolved unambiguously."""
        name = col.name.lower()
        qual = (col.table or "").lower()
        sel = col.parent
        while sel is not None:
            if isinstance(sel, sqlglot_exp.Select):
                sources = self._scope_sources(sel)
                if qual:
                    hits = [base for (n, base) in sources if n == qual]
                    if hits:
                        return hits[0]
                else:
                    if any(base is None for (_, base) in sources):
                        # A derived/CTE source may define this column.
                        return None
                    owners = {
                        base for (_, base) in sources
                        if base is not None and any(
                            c.lower() == name for c in self._schemas_lower[base].columns
                        )
                    }
                    if len(owners) == 1:
                        return owners.pop()
                    if len(owners) > 1:
                        return None
            sel = sel.parent
        # Not defined by any enclosing scope seen here: an outer reference
        # beyond this (sub)tree (a scalar subquery typed on its own); keep
        # the reference as written.
        return self._OUTER_REFERENCE

    def _scope_qualified_expr(self, expr: Any) -> Optional[Any]:
        """``expr`` (inside its query tree) with every column qualified by
        the base table its scope resolves it to, or None when any column is
        unknown (fail closed: the caller treats the expression as of unknown
        type, never as the type of a same-named column of an outer table)."""
        repl: Dict[int, Any] = {}
        for col in expr.find_all(sqlglot_exp.Column):
            if isinstance(col.this, sqlglot_exp.Star):
                return None
            base = self._resolve_scoped_column(col)
            if base is None:
                return None
            repl[id(col)] = (
                col.copy() if base == self._OUTER_REFERENCE else sqlglot_exp.column(col.name, table=base)
            )
        cp = expr.copy()
        orig = list(expr.find_all(sqlglot_exp.Column))
        for o, c in zip(orig, list(cp.find_all(sqlglot_exp.Column))):
            new = repl[id(o)]
            if c is cp:
                cp = new
            else:
                c.replace(new)
        return cp

    def _setop_derived_col_type(self, q_ast: Any, ident: str, qualifier: Optional[str] = None) -> Optional[str]:
        """Common storage type of column ``ident`` of a multi-branch set
        operation defined in a CTE or a derived table (subquery in FROM).
        None when no such set operation defines it, or when a branch's
        projection cannot be typed (the caller then falls back)."""
        # Re-entrancy guard: typing a branch expression may resolve columns
        # of the same set operation again (a recursive CTE refers to itself).
        if getattr(self, "_setop_typing_active", False):
            return None
        sources: List[Tuple[Any, Any]] = []
        for cte in q_ast.find_all(sqlglot_exp.CTE):
            with_node = cte.parent
            if isinstance(with_node, sqlglot_exp.With) and with_node.args.get("recursive"):
                # A recursive CTE's type is its non-recursive term's (typed
                # by the existing CTE path), not a union of both terms.
                continue
            sources.append((cte.this, cte.args.get("alias")))
        for sub in q_ast.find_all(sqlglot_exp.Subquery):
            if isinstance(sub.parent, sqlglot_exp.SetOperation):
                continue
            sources.append((sub.this, sub.args.get("alias")))
        if qualifier:
            # q.x: only the relation named q defines it.
            q_low = qualifier.lower()
            sources = [
                (b_, a_) for (b_, a_) in sources
                if isinstance(a_, sqlglot_exp.TableAlias) and (a_.name or "").lower() == q_low
            ]
        found: List[Optional[str]] = []
        for body, table_alias in sources:
            while isinstance(body, sqlglot_exp.Subquery):
                body = body.this
            if not isinstance(body, sqlglot_exp.SetOperation):
                continue
            branches: List[sqlglot_exp.Select] = []
            stack: List[Any] = [body]
            while stack:
                cur_q = stack.pop()
                if isinstance(cur_q, sqlglot_exp.Subquery):
                    stack.append(cur_q.this)
                elif isinstance(cur_q, sqlglot_exp.SetOperation):
                    stack.append(cur_q.expression)
                    stack.append(cur_q.this)
                elif isinstance(cur_q, sqlglot_exp.Select):
                    branches.append(cur_q)
                else:
                    return None
            if len(branches) < 2:
                continue
            col_pos: Optional[int] = None
            if isinstance(table_alias, sqlglot_exp.TableAlias) and table_alias.columns:
                hdr_cols = [c.name.lower() for c in table_alias.columns]
                if ident.lower() in hdr_cols:
                    col_pos = hdr_cols.index(ident.lower())
            if col_pos is None:
                first_branch: sqlglot_exp.Select = branches[0]
                for p_i, proj in enumerate(first_branch.expressions):
                    c_name = proj.alias or (proj.this.name if isinstance(proj, sqlglot_exp.Alias) else proj.name)
                    if c_name.lower() == ident.lower():
                        col_pos = p_i
                        break
            if col_pos is None:
                continue
            b_types: List[str] = []
            has_null = False
            has_str_lit = False
            for br in branches:
                if col_pos >= len(br.expressions):
                    return None
                proj_e = br.expressions[col_pos]
                src_e = proj_e.this if isinstance(proj_e, sqlglot_exp.Alias) else proj_e
                while isinstance(src_e, sqlglot_exp.Paren):
                    src_e = src_e.this
                if isinstance(src_e, sqlglot_exp.Null):
                    has_null = True
                    continue
                if isinstance(src_e, sqlglot_exp.Literal):
                    if self.dialect == Dialect.POSTGRES and src_e.args.get("is_string"):
                        # An unknown-type literal: it takes the type of the
                        # typed branches (TEXT only when none is typed).
                        has_str_lit = True
                    else:
                        b_types.append(self._literal_storage_type(src_e))
                    continue
                if isinstance(src_e, sqlglot_exp.Column):
                    # Resolved in the branch's own scope (a bare name must not
                    # take the type of the same-named column of another table).
                    c_src = self._scoped_base_column(q_ast, src_e)
                    if c_src is None:
                        return None
                    b_types.append(c_src.data_type)
                    continue
                if src_e.find(sqlglot_exp.AggFunc) is not None or src_e.find(sqlglot_exp.Select) is not None:
                    return None
                self._setop_typing_active = True
                try:
                    e_t = self._infer_expr_storage_type(
                        SelectItem(raw_expr=src_e.sql(_sqlglot_dialect(self.dialect)), alias="", is_aggregate=False)
                    )
                finally:
                    self._setop_typing_active = False
                if not e_t:
                    return None
                b_types.append(e_t)
            if not b_types and has_str_lit:
                b_types.append("TEXT")
            if not b_types:
                return None
            found.append(self._common_storage_type(b_types, has_null=has_null))
        distinct = set(found)
        # Unqualified and defined differently by several relations: not
        # resolvable here (the caller falls back).
        return found[0] if len(distinct) == 1 else None

    # MariaDB integer column display lengths (sign included when signed); the
    # declared display width (INT(5)) does not change arithmetic lengths.
    _MARIADB_INT_DIGITS = {
        "BOOLEAN": (3, 3), "BOOL": (3, 3),
        "TINYINT": (3, 3), "SMALLINT": (5, 5), "MEDIUMINT": (8, 8),
        "INT": (10, 10), "INTEGER": (10, 10), "BIGINT": (19, 20),
    }
    _MYSQL_INT_RANK = {
        "BOOLEAN": 1, "BOOL": 1,
        "TINYINT": 1, "SMALLINT": 2, "MEDIUMINT": 3, "INT": 4, "INTEGER": 4, "BIGINT": 5,
    }
    # Integer-family type names accepted for a MySQL/MariaDB column shape (BOOL is TINYINT(1)).
    _MYSQL_INT_COLUMN_NAMES = _MYSQL_INTEGER_TYPE_NAMES | frozenset({"BOOLEAN", "BOOL"})

    def _mysql_int_expr_shape(
        self,
        root: Any,
        *,
        is_mariadb: bool,
        include_cond: bool = False,
    ) -> Optional[Tuple[str, int, int, bool, int]]:
        """Exact MySQL 8.4/9.7 and MariaDB display-length & signedness model for
        integer expressions (arithmetic, unary minus, ABS, DIV, CAST, NULL
        propagation, and conditional functions COALESCE/IFNULL/IF/CASE/GREATEST/LEAST).

        Returns ``(kind, digits_or_prec, max_length, unsigned, rank)`` where
        ``kind`` is ``"INT"``, ``"DOUBLE"``, or ``"DECIMAL"``, or ``None`` when
        ``root`` is outside the modeled subset (or is a bare column/literal).
        """
        sql_dialect = _sqlglot_dialect(self.dialect)

        def strip_parens(node: Any) -> Any:
            while node is not None and node.__class__.__name__ == "Paren":
                node = node.this
            return node

        def shape_from_dtype(dt: str) -> Optional[Tuple[str, int, int, bool, int]]:
            int_shape = _mysql_int_shape(dt, self._MYSQL_INT_COLUMN_NAMES)
            if int_shape is None:
                return None
            base_t = int_shape[0]
            is_u = int_shape[1] or int_shape[2]  # ZEROFILL implies UNSIGNED
            signed_d, unsigned_d = self._MARIADB_INT_DIGITS[base_t]
            d = unsigned_d if is_u else signed_d
            ml = d if is_u else d + 1
            return ("INT", d, ml, is_u, self._MYSQL_INT_RANK[base_t])

        active_cols: Set[Tuple[str, str]] = set()

        cte_names_lower: Set[str] = set()
        if self.view.has_cte and self.view.raw_select_sql:
            try:
                _q_ast = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
                for _cte in _q_ast.find_all(sqlglot_exp.CTE):
                    _cn = (_cte.alias_or_name or "").lower()
                    if _cn:
                        cte_names_lower.add(_cn)
            except sqlglot.errors.SqlglotError:
                pass
        base_table_aliases_lower: Set[str] = set()
        for _j in self.view.joins:
            if _j.table_name.lower() in self._schemas_lower and _j.table_name.lower() not in cte_names_lower:
                base_table_aliases_lower.add(_j.table_name.lower())
                if _j.alias and _j.alias.lower() not in cte_names_lower:
                    base_table_aliases_lower.add(_j.alias.lower())

        # Internal tuple: (kind, digits_or_prec, max_length, unsigned, rank)
        # rank: 1=TINY/BOOL, 2=SMALL, 3=MEDIUM, 4=INT, 5=BIGINT/expr/literal, 0=NULL/DOUBLE/DECIMAL
        def shape(node: Any) -> Optional[Tuple[str, int, int, bool, int]]:
            node = strip_parens(node)
            if node is None:
                return None
            kind = node.__class__.__name__
            if kind == "Null":
                return ("NULL", 0, 0, False, 0)
            if kind == "Column":
                tbl_low = (node.table or "").lower()
                col_key = (tbl_low, (node.name or "").lower())
                # If qualified with a non-CTE base-table name/alias (e.g. `t.bu`
                # in `WITH c AS (SELECT id, b AS bu FROM t) SELECT t.bu DIV 1
                # FROM t JOIN c ON c.id = t.id`), bind directly to that base
                # table before consulting CTE column inference.
                if tbl_low and tbl_low in base_table_aliases_lower:
                    c_def_q = self._lookup_col_def(node.sql(dialect=sql_dialect))
                    if c_def_q is not None:
                        return shape_from_dtype(c_def_q.data_type)
                if col_key not in active_cols:
                    resolved_cte = self._resolve_cte_column_expression(node)
                    if resolved_cte is not None and not isinstance(resolved_cte, sqlglot_exp.Column):
                        active_cols.add(col_key)
                        try:
                            return shape(resolved_cte)
                        finally:
                            active_cols.discard(col_key)
                    cte_t = (
                        self._infer_cte_or_subquery_col_type(node.sql(dialect=sql_dialect))
                        or (None if node.table else self._infer_cte_or_subquery_col_type(node.name))
                    )
                    if cte_t is not None:
                        return shape_from_dtype(cte_t)
                c_def = self._lookup_col_def(node.sql(dialect=sql_dialect))
                if c_def is None and not node.table:
                    c_def = self._lookup_col_def(node.name)
                if c_def is None:
                    return None
                return shape_from_dtype(c_def.data_type)
            if kind == "Literal":
                text = str(node.this)
                if node.args.get("is_string"):
                    return None
                if text.isdigit():
                    val = int(text)
                    if val >= (1 << 64):
                        return ("DECIMAL", len(text), len(text) + 1, False, 0)
                    is_u = val >= (1 << 63)
                    d = len(text)
                    # Positive signed integer literals reserve +1 sign char in
                    # MySQL conditional functions (e.g. COALESCE(s, 123456789) -> len=10 -> BIGINT).
                    return ("INT", d, d if is_u else d + 1, is_u, 5)
                return None
            if kind == "Cast":
                target = node.args.get("to")
                if target is None:
                    return None
                cast_tt = parse_type_text(target.sql(dialect=sql_dialect), self.dialect)
                t_up = (
                    " ".join(cast_tt.words)
                    if cast_tt is not None and cast_tt.params is None and cast_tt.collation is None and not cast_tt.array_dims
                    else ""
                )
                if t_up in ("UNSIGNED", "UNSIGNED INTEGER", "UBIGINT", "BIGINT UNSIGNED"):
                    d = 20 if is_mariadb else 21
                    return ("INT", d, d, True, 5)
                if t_up in ("SIGNED", "SIGNED INTEGER", "BIGINT"):
                    d = 19 if is_mariadb else 20
                    return ("INT", d, d + 1, False, 5)
                return None
            if kind == "Neg":
                inner = strip_parens(node.this)
                if inner is None:
                    return None
                if inner.__class__.__name__ == "Literal" and not inner.args.get("is_string") and str(inner.this).isdigit():
                    text = str(inner.this)
                    d = len(text)
                    if int(text) > (1 << 63):
                        return ("DECIMAL", d, d + 1, False, 0)
                    return ("INT", d, d + 1, False, 5)
                if inner.__class__.__name__ == "Neg":
                    inner2 = strip_parens(inner.this)
                    if (
                        inner2 is not None
                        and inner2.__class__.__name__ == "Literal"
                        and not inner2.args.get("is_string")
                        and str(inner2.this).isdigit()
                    ):
                        d = len(str(inner2.this))
                        if is_mariadb:
                            return ("INT", d, d + 1, False, 5)
                        # MySQL folds double-negated literals like `-(-1)` to DECIMAL.
                        return ("DECIMAL", d, d + 1, False, 0)
                x = shape(inner)
                if x is None:
                    return None
                if x[0] == "NULL":
                    return ("NULL", 0, 0, False, 0)
                if x[0] == "DOUBLE":
                    return ("DOUBLE", 0, 0, False, 0)
                if x[0] == "DECIMAL":
                    prec = min(65, x[1] + (1 if is_mariadb else 0))
                    return ("DECIMAL", prec, prec + 1, False, 0)
                _, d, ml_in, u, _ = x
                if is_mariadb:
                    # On MariaDB each unary negation of a signed expression adds +1 display width.
                    ml = (d + 1) if u else (ml_in + 1)
                    d_out = d if u else (ml - 1)
                    return ("INT", d_out, ml, False, 5)
                return ("INT", d, d + 1, False, 5)
            if kind == "Abs":
                x = shape(node.this)
                if x is None:
                    return None
                if x[0] in ("NULL", "DOUBLE", "DECIMAL"):
                    return x
                _, d, ml, u, _ = x
                return ("INT", d, ml, u, 5)
            if kind in ("Add", "Sub", "Mul", "Mod"):
                a, b = shape(node.this), shape(node.expression)
                if a is None or b is None:
                    return None
                if a[0] in ("NULL", "DOUBLE") or b[0] in ("NULL", "DOUBLE"):
                    return ("DOUBLE", 0, 0, False, 0)
                if a[0] == "DECIMAL" or b[0] == "DECIMAL":
                    if kind == "Mul":
                        prec = min(65, a[1] + b[1])
                    elif kind == "Mod":
                        prec = min(65, max(a[1], b[1]))
                    else:
                        prec = min(65, max(a[1], b[1]) + 1)
                    return ("DECIMAL", prec, prec + 1, False, 0)
                if a[0] != "INT" or b[0] != "INT":
                    return None
                _, da, _mla, ua, _ = a
                _, db, _mlb, ub, _ = b
                if kind == "Mul":
                    d = da + db
                    u = ua or ub
                    return ("INT", d, d if u else d + 1, u, 5)
                if kind == "Mod":
                    u = ua
                    d_mod = max(da, db)
                    if is_mariadb:
                        return ("INT", d_mod, d_mod if u else d_mod + 1, u, 5)
                    # MySQL Item_func_mod always reserves +1 char for sign even when unsigned.
                    ml = d_mod + 1
                    return ("INT", ml if u else d_mod, ml, u, 5)
                d = max(da, db) + 1
                u = ua or ub
                return ("INT", d, d if u else d + 1, u, 5)
            if kind == "IntDiv":
                a, b = shape(node.this), shape(node.expression)
                if a is None:
                    return None
                # Allow decimal literal divisor (e.g. `s DIV 1.5`, `su DIV 1.0000`).
                if b is None:
                    rhs = strip_parens(node.expression)
                    if (
                        rhs is not None
                        and rhs.__class__.__name__ == "Literal"
                        and not rhs.args.get("is_string")
                        and _plain_decimal_parts(str(rhs.this)) is not None
                    ):
                        int_part, frac_part = _plain_decimal_parts(str(rhs.this)) or ("", "")
                        b = ("DECIMAL", len(int_part), len(frac_part), False, 0)
                    else:
                        return None
                if a[0] not in ("INT", "NULL") or b[0] not in ("INT", "NULL", "DECIMAL"):
                    return None
                rhs_scale = b[2] if (b[0] == "DECIMAL" and not is_mariadb) else 0
                if a[0] == "NULL":
                    da, ua = 1 + rhs_scale, False
                    ub = b[3] if b[0] == "INT" else False
                    u = ua or ub
                    return ("INT", da, da, u, 5)
                _, da, _mla, ua, _ = a
                da_eff = da + rhs_scale
                ub = b[3] if b[0] == "INT" else False
                u = ua or ub
                ml = da_eff if (is_mariadb or u) else da_eff + 1
                return ("INT", da_eff, ml, u, 5)
            if include_cond:
                cond_args: Optional[List[Any]] = None
                if kind in ("Coalesce", "IfNull", "Greatest", "Least"):
                    cond_args = [node.this, *list(node.expressions or ())]
                elif kind == "If":
                    cond_args = [node.args.get("true"), node.args.get("false")]
                elif kind == "Case":
                    cond_args = [w.args.get("true") for w in (node.args.get("ifs") or ())]
                    if node.args.get("default") is not None:
                        cond_args.append(node.args.get("default"))
                if cond_args is not None:
                    branch_shapes = [shape(arg) for arg in cond_args if arg is not None]
                    if any(s is None for s in branch_shapes):
                        return None
                    non_null = [s for s in branch_shapes if s is not None and s[0] != "NULL"]
                    if not non_null:
                        return None
                    if any(s[0] == "DOUBLE" for s in non_null):
                        return ("DOUBLE", 0, 0, False, 0)
                    if any(s[0] == "DECIMAL" for s in non_null):
                        prec = min(65, max(s[1] for s in non_null))
                        return ("DECIMAL", prec, prec + 1, False, 0)
                    if any(s[0] != "INT" for s in non_null):
                        return None
                    has_signed = any(not s[3] for s in non_null)
                    has_unsigned = any(s[3] for s in non_null)
                    if has_signed and has_unsigned:
                        if is_mariadb or any(s[3] and s[4] >= 5 for s in non_null):
                            prec = min(65, max(s[1] for s in non_null))
                            return ("DECIMAL", prec, prec + 1, False, 0)
                        ml = max(s[2] for s in non_null)
                        d = max(0, ml - 1)
                        max_rank = min(
                            5,
                            max(
                                max(s[4] for s in non_null if not s[3]),
                                max(s[4] for s in non_null if s[3]) + 1,
                            ),
                        )
                        return ("INT", d, ml, False, max_rank)
                    u = has_unsigned
                    ml = max(s[2] for s in non_null)
                    d = ml if u else max(0, ml - 1)
                    max_rank = max(s[4] for s in non_null)
                    return ("INT", d, ml, u, max_rank)
            return None

        top = strip_parens(root)
        if top is None:
            return None
        allowed_top = ("Add", "Sub", "Mul", "Mod", "IntDiv", "Neg", "Abs")
        if include_cond:
            allowed_top = (*allowed_top, "Coalesce", "IfNull", "If", "Case", "Greatest", "Least")
        if top.__class__.__name__ not in allowed_top:
            return None
        res = shape(top)
        if res is None or res[0] == "NULL":
            return None
        return res

    def _mysql_group_key_narrow_integer_type(self, expr: str) -> Optional[str]:
        """MySQL's result type of an integer expression used as a GROUP BY or
        SELECT DISTINCT key.

        MySQL 8.4 and later (``_MYSQL_GROUP_KEY_TYPE_FROM``) type an
        integer expression as BIGINT in a plain projection, but the same
        expression as a GROUP BY / SELECT DISTINCT key is INT [UNSIGNED] when
        its display length is below 10 characters (the temporary-table field
        rule) and BIGINT [UNSIGNED] otherwise; arithmetic
        with a NULL literal yields DOUBLE; and conditional functions mixing
        signed values with 64-bit unsigned expressions promote to DECIMAL. The
        group key is matched by AST against the GROUP BY list (also through a
        select alias or an ordinal, normalizing redundant parens and table
        qualifiers).

        The result is plan dependent in the engine itself (BIGINT when a
        matching generated-column index serves the GROUP BY, see TODO.md and
        README "Engine exclusions"); the reader follows the plan without one,
        and a registration diagnostic flags matching indexed generated columns.
        """
        if (
            self.dialect != Dialect.MYSQL
            or self.subdialect == EngineSubdialect.MARIADB
            or tuple(self.engine_version.version[:2]) < _MYSQL_GROUP_KEY_TYPE_FROM
            or not (self.view.group_by_cols or self.view.has_top_level_distinct)
        ):
            return None

        sql_dialect = _sqlglot_dialect(self.dialect)
        single_table_aliases: Set[str] = set()
        if len(self.view.joins) <= 1:
            if self.view.base_table:
                single_table_aliases.add(self.view.base_table.lower())
            for j in self.view.joins:
                single_table_aliases.add(j.table_name.lower())
                if j.alias:
                    single_table_aliases.add(j.alias.lower())

        def strip_parens(node: Any) -> Any:
            while node.__class__.__name__ == "Paren":
                node = node.this
            return node

        def canon_node(node: Any) -> Any:
            """Normalize redundant parens around leaves and single-table qualifiers
            without altering operator precedence."""
            node = strip_parens(node)

            def _norm_col(n: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
                if isinstance(n, sqlglot_exp.Column):
                    tbl = (n.table or "").lower()
                    if tbl and tbl in single_table_aliases:
                        return sqlglot_exp.Column(this=sqlglot_exp.Identifier(this=n.name.lower(), quoted=False))
                    return sqlglot_exp.Column(
                        this=sqlglot_exp.Identifier(this=n.name.lower(), quoted=False),
                        table=sqlglot_exp.Identifier(this=tbl, quoted=False) if tbl else None,
                    )
                return n

            out = node.transform(_norm_col)
            # Iteratively unwrap Parens that wrap leaves or another Paren.
            changed = True
            while changed:
                changed = False

                def _unwrap_safe(n: sqlglot_exp.Expr) -> sqlglot_exp.Expr:
                    nonlocal changed
                    if isinstance(n, sqlglot_exp.Paren) and isinstance(
                        n.this, (sqlglot_exp.Column, sqlglot_exp.Literal, sqlglot_exp.Null, sqlglot_exp.Paren)
                    ):
                        changed = True
                        return n.this
                    return n

                out = strip_parens(out.transform(_unwrap_safe))
            return out

        def parse(text: str) -> Optional[Any]:
            try:
                return strip_parens(parse_sql_ast(text, dialect=self.dialect))
            except sqlglot.errors.SqlglotError:
                return None

        root = parse(expr)
        if root is None or root.__class__.__name__ not in (
            "Add", "Sub", "Mul", "Mod", "IntDiv", "Neg", "Abs",
            "Coalesce", "IfNull", "If", "Case", "Greatest", "Least",
        ):
            return None
        # Constant GROUP BY / DISTINCT expressions (no column reference) are
        # eliminated by MySQL's optimizer rather than placed in a temporary
        # table, so they keep plain-projection BIGINT rather than narrowing to INT.
        if not any(root.find_all(sqlglot_exp.Column)):
            return None

        if self.view.group_by_cols:
            root_sql = canon_node(root).sql(dialect=sql_dialect).lower()

            def resolved_group_exprs() -> List[str]:
                out: List[str] = []
                items = list(self.view.select_items)
                for g in self.view.group_by_cols:
                    g = g.strip()
                    pos = _group_by_position(g, self.dialect)
                    if pos is not None and 1 <= pos <= len(items):
                        out.append(items[pos - 1].raw_expr)
                        continue
                    aliased = [it for it in items if it.alias and it.alias.lower() == g.lower().strip('`"')]
                    out.append(aliased[0].raw_expr if aliased and not self._lookup_col_def(g) else g)
                return out

            if not any(
                (gr := parse(g)) is not None and canon_node(gr).sql(dialect=sql_dialect).lower() == root_sql
                for g in resolved_group_exprs()
            ):
                return None

        res = self._mysql_int_expr_shape(root, is_mariadb=False, include_cond=True)
        if res is None:
            return None
        kind, digits_or_prec, length, unsigned, _rank = res
        if kind == "DOUBLE":
            return self._float_type()
        if kind == "DECIMAL":
            prec = min(65, max(1, digits_or_prec))
            return f"DECIMAL({prec}, 0)"
        if length >= 10:
            return "BIGINT UNSIGNED" if unsigned else "BIGINT"
        return "INT UNSIGNED" if unsigned else "INT"

    def _infer_ast_expr_storage_type(self, expr: str) -> Optional[str]:
        """Infer storage type across dialects from AST nodes (CASE, COALESCE, arithmetic, scalars)."""
        try:
            root = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None

        ranks = {
            "SMALLINT": 1,
            "INTEGER": 2,
            "BIGINT": 3,
            "NUMERIC": 4,
            "REAL": 5,
            "DOUBLE PRECISION": 6,
        }
        str_fn_names = {"UPPER", "LOWER", "TRIM", "LTRIM", "RTRIM", "SUBSTR", "SUBSTRING", "CONCAT", "CONCAT_WS", "REPLACE"}
        int_fn_names = {
            "LENGTH",
            "CHAR_LENGTH",
            "CHARACTER_LENGTH",
            "OCTET_LENGTH",
            "BIT_LENGTH",
            "STRPOS",
            "STR_POSITION",
            "POSITION",
            "ASCII",
        }
        mysql_int_fn_names = {
            "INSTR",
            "LOCATE",
            "ORD",
            "YEAR",
            "MONTH",
            "DAY",
            "DAYOFMONTH",
            "DAY_OF_MONTH",
            "DAYOFWEEK",
            "DAY_OF_WEEK",
            "DAYOFYEAR",
            "DAY_OF_YEAR",
            "HOUR",
            "MINUTE",
            "SECOND",
            "MICROSECOND",
            "WEEK",
            "WEEKDAY",
            "YEARWEEK",
            "QUARTER",
            "DATEDIFF",
            "TO_DAYS",
            "TO_SECONDS",
            "TIMESTAMPDIFF",
            "PERIOD_DIFF",
            "BIT_COUNT",
        }
        agg_fn_names = {
            "COUNT", "SUM", "TOTAL", "AVG", "MIN", "MAX", "VAR_POP", "VAR_SAMP", "STDDEV_POP",
            "STDDEV_SAMP", "VARIANCE", "STDDEV", "STD", "BIT_AND", "BIT_OR", "BIT_XOR",
            "BOOL_AND", "BOOL_OR", "EVERY",
        }

        def _pg_canonical_arr_elem(elem_raw: str) -> str:
            elem_s = elem_raw.strip()
            if '"' in elem_s:
                return elem_s
            elem_up = collapse_type_spacing(elem_s, Dialect.POSTGRES).upper()
            elem_canon = {
                "DECIMAL": "NUMERIC",
                "DEC": "NUMERIC",
                "INT": "INTEGER",
                "INT4": "INTEGER",
                "INT2": "SMALLINT",
                "INT8": "BIGINT",
                "FLOAT4": "REAL",
                "FLOAT8": "DOUBLE PRECISION",
                "BOOL": "BOOLEAN",
                "CHARACTER VARYING": "VARCHAR",
                "CHARACTER": "BPCHAR",
                "TIMESTAMPTZ": "TIMESTAMP WITH TIME ZONE",
                "TIMETZ": "TIME WITH TIME ZONE",
            }.get(elem_up)
            if elem_canon is not None:
                return elem_canon
            return elem_up

        def _pg_strip_arr_elem_mod(elem: str) -> str:
            if '"' in elem:
                return elem
            base = type_base_upper(elem, Dialect.POSTGRES)
            return {
                "DECIMAL": "NUMERIC",
                "DEC": "NUMERIC",
                "INT": "INTEGER",
                "INT4": "INTEGER",
                "INT2": "SMALLINT",
                "INT8": "BIGINT",
                "FLOAT4": "REAL",
                "FLOAT8": "DOUBLE PRECISION",
                "BOOL": "BOOLEAN",
                "CHARACTER VARYING": "VARCHAR",
                "CHARACTER": "BPCHAR",
                "CHAR": "BPCHAR",
                "NCHAR": "BPCHAR",
                "TIMESTAMPTZ": "TIMESTAMP WITH TIME ZONE",
                "TIMETZ": "TIME WITH TIME ZONE",
            }.get(base, base)

        def canonical_type(data_type: str) -> Optional[str]:
            if self.dialect == Dialect.POSTGRES:
                stripped_dt = data_type.strip()
                norm_dt = self._normalize_dialect_type(stripped_dt)
                # Strip trailing COLLATE clause before parsing array brackets or
                # checking for quoted custom type names (e.g. `VARCHAR(20) COLLATE "C"`).
                no_coll = split_trailing_collate(norm_dt, Dialect.POSTGRES)[0]
                no_coll_raw = split_trailing_collate(stripped_dt, Dialect.POSTGRES)[0]
                elem_raw, brackets = split_array_suffix(no_coll, Dialect.POSTGRES)
                if brackets:
                    # PostgreSQL array columns/values all share a single 1D
                    # array type OID regardless of declared bracket count.
                    return f"{_pg_canonical_arr_elem(elem_raw)}[]"
                if has_quoted_identifier(no_coll_raw, Dialect.POSTGRES):
                    return no_coll_raw
                bit_tt = parse_type_text(no_coll_raw.upper(), Dialect.POSTGRES)
                if (
                    bit_tt is not None
                    and not bit_tt.qualified
                    and not bit_tt.modifiers
                    and not bit_tt.array_dims
                    and bit_tt.collation is None
                    and (bit_tt.params is None or (len(bit_tt.params) == 1 and bit_tt.params_are_ints))
                ):
                    if bit_tt.head_words == ("BIT",):
                        return "BIT" + ("" if bit_tt.params is None else f"({bit_tt.params[0][0].text})")
                    if bit_tt.head_words in (("VARBIT",), ("BIT", "VARYING")):
                        return "BIT VARYING"
                data_type = no_coll_raw
            # Introspected MySQL/MariaDB string types carry their collation
            # ("CHAR(5) COLLATE UTF8MB4_UNICODE_CI" under a non-default
            # server collation): the clause does not change the family.
            bare = drop_charset_clauses(data_type.upper(), self.dialect)
            if self.dialect == Dialect.MYSQL:
                my_tt = parse_type_text(bare, Dialect.MYSQL)
                if (
                    my_tt is not None
                    and my_tt.plain_head
                    and not my_tt.qualified
                    and not my_tt.modifiers
                    and not my_tt.array_dims
                    and my_tt.collation is None
                    and (my_tt.params is None or (len(my_tt.params) == 1 and my_tt.params_are_ints))
                ):
                    my_len = my_tt.param_int(0)
                    if my_tt.head_words in (("TIME",), ("DATETIME",), ("TIMESTAMP",)):
                        t_name = my_tt.head_words[0]
                        fsp_n = my_len or 0
                        return f"{t_name}({fsp_n})" if fsp_n > 0 else t_name
                    if my_len is not None and my_tt.head_words in _MYSQL_CHAR_TYPE_HEADS:
                        base_s = "CHAR" if my_tt.head_words in (("CHAR",), ("CHARACTER",), ("NCHAR",)) else "VARCHAR"
                        return f"{base_s}({my_len})"
                    if my_len is None and my_tt.head_words in (("TINYTEXT",), ("MEDIUMTEXT",), ("LONGTEXT",)):
                        return my_tt.head_words[0]
            upper = type_base_upper(bare, self.dialect)
            if self.dialect == Dialect.MYSQL and upper in ("UNSIGNED", "UNSIGNED INTEGER", "UBIGINT"):
                # CAST(x AS UNSIGNED [INTEGER]) is a BIGINT UNSIGNED (MySQL and MariaDB).
                return "BIGINT UNSIGNED"
            if upper in ("SMALLINT", "INT2", "SMALLSERIAL", "SERIAL2"):
                return "SMALLINT"
            if upper in (
                "INTEGER", "INT", "INT4", "MEDIUMINT", "TINYINT",
                "SERIAL", "SERIAL4",
            ):
                return "INTEGER"
            if upper in (
                "BIGINT", "INT8", "BIGSERIAL", "SERIAL8", "SIGNED", "SIGNED INTEGER",
            ):
                return "BIGINT"
            if upper in ("NUMERIC", "DECIMAL", "DEC", "FIXED"):
                return "NUMERIC"
            if upper in ("REAL", "FLOAT4"):
                return "REAL"
            if upper in ("DOUBLE PRECISION", "DOUBLE", "FLOAT8", "FLOAT"):
                return "DOUBLE PRECISION"
            if upper in ("TEXT", "VARCHAR", "CHAR", "BPCHAR", "CHARACTER VARYING", "CHARACTER", "NVARCHAR", "NCHAR", "CLOB") or (
                self.dialect == Dialect.POSTGRES and upper == "NAME"
            ):
                return "TEXT"
            if upper in ("BOOLEAN", "BOOL"):
                return "BOOLEAN"
            if upper in ("DATE", "DATETIME", "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE"):
                return upper
            if self.dialect == Dialect.POSTGRES and (
                upper in ("TIME", "TIMETZ", "TIME WITH TIME ZONE", "TIME WITHOUT TIME ZONE", "INET", "CIDR", "JSON", "JSONB", "XML", "UUID", "BYTEA")
                or upper.startswith("INTERVAL")
            ):
                return "INTERVAL" if upper.startswith("INTERVAL") else upper
            if self.dialect == Dialect.POSTGRES and self._is_pg_pseudotype(data_type):
                pseudo_tt = parse_type_text(bare, Dialect.POSTGRES)
                return pseudo_tt.head_words[-1] if pseudo_tt is not None else upper
            return None

        def merge(types: Sequence[Optional[str]]) -> Optional[str]:
            known = [value for value in types if value is not None and value != "UNKNOWN"]
            if not known:
                return None
            if any(value not in ranks for value in known):
                if all(value.lower() == known[0].lower() for value in known):
                    return known[0]
                if self.dialect == Dialect.POSTGRES and all(
                    value in ("TEXT", "VARCHAR", "BPCHAR", "NAME") for value in known
                ):
                    if known[0] == "TEXT":
                        return "TEXT"
                    if "NAME" in known:
                        return "NAME"
                    return known[0]
                if all(value in ("TEXT", "VARCHAR", "BPCHAR") for value in known):
                    if all(value == "VARCHAR" for value in known):
                        return "VARCHAR"
                    if all(value == "BPCHAR" for value in known):
                        return "BPCHAR"
                    return "TEXT"
                if self.dialect == Dialect.POSTGRES:
                    pg_t_rank = {
                        "DATE": (1, "DATE"),
                        "TIMESTAMP": (2, "TIMESTAMP"),
                        "TIMESTAMP WITHOUT TIME ZONE": (2, "TIMESTAMP"),
                        "TIMESTAMPTZ": (3, "TIMESTAMP WITH TIME ZONE"),
                        "TIMESTAMP WITH TIME ZONE": (3, "TIMESTAMP WITH TIME ZONE"),
                    }
                    if all(v in pg_t_rank for v in known):
                        top_t = max(pg_t_rank[v][0] for v in known)
                        return next(name for r, name in pg_t_rank.values() if r == top_t)
                    pg_c_rank = {
                        "TIME": (1, "TIME"),
                        "TIME WITHOUT TIME ZONE": (1, "TIME"),
                        "TIMETZ": (2, "TIME WITH TIME ZONE"),
                        "TIME WITH TIME ZONE": (2, "TIME WITH TIME ZONE"),
                    }
                    if all(v in pg_c_rank for v in known):
                        top_c = max(pg_c_rank[v][0] for v in known)
                        return next(name for r, name in pg_c_rank.values() if r == top_c)
                    if all(v in ("INET", "CIDR") for v in known):
                        return "INET"
                if self.dialect == Dialect.POSTGRES and all(value.endswith("[]") for value in known):
                    elems = [split_array_suffix(v, Dialect.POSTGRES)[0] for v in known]
                    if all(e == elems[0] for e in elems):
                        return f"{elems[0]}[]"
                    stripped = [_pg_strip_arr_elem_mod(e) for e in elems]
                    if all(s in ranks for s in stripped):
                        return f"{max(stripped, key=lambda v: ranks[v])}[]"
                    if all(s in ("TEXT", "VARCHAR", "BPCHAR", "NAME") for s in stripped):
                        if stripped[0] == "TEXT":
                            return "TEXT[]"
                        if "NAME" in stripped:
                            return "NAME[]"
                        return f"{stripped[0]}[]"
                    merged_e = merge(stripped)
                    if merged_e is not None:
                        return f"{merged_e}[]"
                    if all(s == stripped[0] for s in stripped):
                        return f"{stripped[0]}[]"
                if self.dialect == Dialect.MYSQL:
                    def _my_str_w(v: str) -> Optional[Tuple[str, int]]:
                        if v in ("TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT"):
                            return ("text", {"TINYTEXT": 1, "TEXT": 2, "MEDIUMTEXT": 3, "LONGTEXT": 4}[v])
                        vc_shape = _simple_type_shape(v, Dialect.MYSQL)
                        if (
                            vc_shape is not None
                            and vc_shape[0] in ("VARCHAR", "CHAR")
                            and not vc_shape[1]
                            and vc_shape[2] is not None
                            and len(vc_shape[2]) == 1
                        ):
                            return (vc_shape[0].lower(), vc_shape[2][0])
                        return None

                    my_strs = [_my_str_w(v) for v in known]
                    if all(si is not None for si in my_strs):
                        s_only = [si for si in my_strs if si is not None]
                        if any(tag == "text" for tag, _ in s_only):
                            top_txt = max(lvl for tag, lvl in s_only if tag == "text")
                            max_vc = max((n for tag, n in s_only if tag != "text"), default=0)
                            if max_vc > 63 and top_txt < 2:
                                top_txt = 2
                            if top_txt == 2 and all(v == "TEXT" for v in known):
                                return "TEXT"
                            return {1: "TINYTEXT", 2: "TEXT", 3: "MEDIUMTEXT", 4: "LONGTEXT"}[top_txt]
                        max_w = max(n for _, n in s_only)
                        if all(tag == "char" for tag, _ in s_only) and len({n for _, n in s_only}) == 1:
                            return f"CHAR({max_w})"
                        return f"VARCHAR({max_w})"

                    my_temps: List[Optional[Tuple[str, int]]] = []
                    for v in known:
                        tp_shape = _simple_type_shape(v, Dialect.MYSQL)
                        my_temps.append(
                            (tp_shape[0], tp_shape[2][0] if tp_shape[2] is not None else 0)
                            if tp_shape is not None
                            and tp_shape[0] in ("DATE", "TIME", "DATETIME", "TIMESTAMP")
                            and not tp_shape[1]
                            and (tp_shape[2] is None or len(tp_shape[2]) == 1)
                            else None
                        )
                    if all(tp is not None for tp in my_temps):
                        tp_list = [tp for tp in my_temps if tp is not None]
                        kinds = {k for k, _ in tp_list}
                        max_fsp = max(f for _, f in tp_list)
                        if kinds == {"TIME"}:
                            return f"TIME({max_fsp})" if max_fsp > 0 else "TIME"
                        if kinds == {"TIMESTAMP"}:
                            return f"TIMESTAMP({max_fsp})" if max_fsp > 0 else "TIMESTAMP"
                        if kinds == {"DATE"}:
                            return "DATE"
                        # MySQL and MariaDB merge any mixed temporal kinds (including TIME +
                        # DATE/DATETIME/TIMESTAMP) to DATETIME with the maximum precision.
                        return f"DATETIME({max_fsp})" if max_fsp > 0 else "DATETIME"
                    if any(tp is not None for tp in my_temps):
                        # Mixing a temporal type with a string/numeric value widens to VARCHAR/TEXT
                        # while keeping at least the widest declared string operand width.
                        s_present = [si for si in my_strs if si is not None]
                        if any(tag == "text" for tag, _ in s_present):
                            top_txt = max(lvl for tag, lvl in s_present if tag == "text")
                            # MySQL/MariaDB widen TEXT + temporal to MEDIUMTEXT (and TINYTEXT to TEXT).
                            if top_txt < 3:
                                top_txt += 1
                            return {1: "TINYTEXT", 2: "TEXT", 3: "MEDIUMTEXT", 4: "LONGTEXT"}[top_txt]
                        max_w = max((n for _, n in s_present), default=255)
                        return f"VARCHAR({max(max_w, 255)})"
                if self.dialect == Dialect.POSTGRES and all(
                    v in ("BIT", "BIT VARYING", '"bit"', 'pg_catalog."bit"') or v.startswith("BIT(")
                    for v in known
                ):
                    return "BIT VARYING" if known[0] == "BIT VARYING" else 'pg_catalog."bit"'
                return None
            return max(known, key=lambda value: ranks[value])

        active_infer_cols: Set[Tuple[str, str]] = set()
        infer_depth = [0]

        def infer(node: Any) -> Optional[str]:
            if node is None:
                return "UNKNOWN"
            if infer_depth[0] >= 32:
                return None
            kind = node.__class__.__name__
            if kind in ("Paren", "Collate"):
                return infer(node.this)
            if kind == "Null":
                return "UNKNOWN"
            if kind == "Boolean":
                return "BOOLEAN"
            if kind == "Or" and self.dialect == Dialect.MYSQL and (
                "||" in expr or "||" in (self.view.raw_select_sql or "")
            ):
                # Under MySQL/MariaDB PIPES_AS_CONCAT, `||` is string concatenation
                # even though sqlglot parses it as logical Or.
                return None
            if kind in (
                "EQ",
                "NEQ",
                "LT",
                "LTE",
                "GT",
                "GTE",
                "Is",
                "In",
                "Between",
                "Like",
                "ILike",
                "And",
                "Or",
                "Not",
                "Exists",
            ):
                return "BOOLEAN"
            if kind == "Abs":
                arg_t = infer(node.this)
                return arg_t if arg_t in ranks or arg_t == "BIGINT UNSIGNED" else None
            if kind in ("Floor", "Ceil", "Ceiling", "Sign") and self.dialect == Dialect.POSTGRES:
                arg_t = infer(node.this)
                if arg_t == "NUMERIC":
                    return "NUMERIC"
                if arg_t in ranks:
                    return "DOUBLE PRECISION"
                return None
            if kind in ("Round", "Trunc") and self.dialect == Dialect.POSTGRES:
                arg_t = infer(node.this)
                scale_node = node.args.get("decimals") or node.expression
                if scale_node is not None:
                    return "NUMERIC" if arg_t in ranks else None
                if arg_t == "NUMERIC":
                    return "NUMERIC"
                if arg_t in ranks:
                    return "DOUBLE PRECISION"
                return None
            if kind == "Column":
                col_key = ((node.table or "").lower(), (node.name or "").lower())
                if col_key not in active_infer_cols:
                    resolved_cte = self._resolve_cte_column_expression(node)
                    if resolved_cte is not None and not isinstance(resolved_cte, sqlglot_exp.Column):
                        # Derived-table / CTE expression shadows any same-named base column.
                        active_infer_cols.add(col_key)
                        infer_depth[0] += 1
                        try:
                            return infer(resolved_cte)
                        finally:
                            infer_depth[0] -= 1
                            active_infer_cols.discard(col_key)
                column = self._lookup_col_def(node.sql())
                if column is None:
                    column = self._lookup_col_def(node.name)
                if column is not None:
                    return canonical_type(column.data_type)
                cte_t = self._infer_cte_or_subquery_col_type(node.sql()) or self._infer_cte_or_subquery_col_type(node.name)
                return canonical_type(cte_t) if cte_t else None
            if kind == "Literal":
                if node.args.get("is_string"):
                    return "TEXT"
                value = str(node.this)
                if re.fullmatch(r"[+-]?\d+", value):
                    number = int(value)
                    if -(2 ** 31) <= number < 2 ** 31:
                        return "INTEGER"
                    if -(2 ** 63) <= number < 2 ** 63:
                        return "BIGINT"
                    return "NUMERIC"
                if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+|\d+(?=[eE]))(?:[eE][+-]?\d+)?", value):
                    # PostgreSQL types every non-integer numeric literal, exponent included, as NUMERIC.
                    if self.dialect == Dialect.POSTGRES:
                        return "NUMERIC"
                    return "DOUBLE PRECISION" if ("e" in value.lower() or self.dialect == Dialect.SQLITE) else "NUMERIC"
                return None
            if kind in ("Neg", "Pos", "Positive"):
                arg_t = infer(node.this)
                if arg_t in ranks:
                    return arg_t
                if self.dialect == Dialect.POSTGRES and arg_t is not None and re.match(
                    r"INTERVAL(?![\w$])", arg_t, flags=re.IGNORECASE
                ):
                    return arg_t
                return None
            if kind == "BitwiseCount":
                return "BIGINT" if self.dialect == Dialect.MYSQL else None
            if kind == "BitwiseNot":
                inner_t = infer(node.this)
                if self.dialect == Dialect.POSTGRES:
                    if inner_t in ("SMALLINT", "INTEGER", "BIGINT"):
                        return inner_t
                    if inner_t is not None and (
                        inner_t == "BIT" or inner_t == "BIT VARYING" or inner_t.startswith("BIT(")
                    ):
                        return inner_t
                    return None
                if self.dialect == Dialect.MYSQL:
                    return "BIGINT UNSIGNED" if (inner_t in ranks or inner_t == "BIGINT UNSIGNED") else None
                return "BIGINT" if inner_t in ranks else None
            if kind in ("BitwiseAnd", "BitwiseOr", "BitwiseXor", "BitwiseLeftShift", "BitwiseRightShift"):
                left_t, right_t = infer(node.this), infer(node.expression)
                if left_t is None or right_t is None:
                    return None
                if self.dialect == Dialect.POSTGRES:
                    if left_t in ("SMALLINT", "INTEGER", "BIGINT") and right_t in ("SMALLINT", "INTEGER", "BIGINT"):
                        return (
                            left_t
                            if kind in ("BitwiseLeftShift", "BitwiseRightShift")
                            else merge((left_t, right_t))
                        )
                    is_bit_l = left_t == "BIT" or left_t == "BIT VARYING" or left_t.startswith("BIT(")
                    is_bit_r = right_t == "BIT" or right_t == "BIT VARYING" or right_t.startswith("BIT(")
                    if kind in ("BitwiseLeftShift", "BitwiseRightShift") and is_bit_l and right_t in ("SMALLINT", "INTEGER", "BIGINT"):
                        return left_t
                    if kind in ("BitwiseAnd", "BitwiseOr", "BitwiseXor") and is_bit_l and is_bit_r:
                        return merge((left_t, right_t))
                    return None
                if self.dialect == Dialect.MYSQL:
                    ok_l = left_t in ranks or left_t == "BIGINT UNSIGNED"
                    ok_r = right_t in ranks or right_t == "BIGINT UNSIGNED"
                    return "BIGINT UNSIGNED" if (ok_l and ok_r) else None
                return "BIGINT" if (left_t in ranks and right_t in ranks) else None
            if kind == "Window":
                inner = node.this
                while isinstance(inner, sqlglot_exp.Expr):
                    if isinstance(
                        inner,
                        (sqlglot_exp.Filter, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls),
                    ) and isinstance(inner.this, sqlglot_exp.Expr):
                        inner = inner.this
                        continue
                    unwrapped_win = _unwrap_pg_catalog_agg_node(inner, self.dialect)
                    if unwrapped_win is not None and unwrapped_win is not inner:
                        inner = unwrapped_win
                        continue
                    break
                inner_kind = inner.__class__.__name__ if inner is not None else ""
                inner_anon = str(inner.name).upper() if isinstance(inner, sqlglot_exp.Anonymous) else ""
                if (inner_kind == "Ntile" or inner_anon == "NTILE") and self.dialect == Dialect.POSTGRES:
                    return "INTEGER"
                if inner_kind in ("RowNumber", "Rank", "DenseRank", "Ntile", "Count") or inner_anon in (
                    "ROW_NUMBER",
                    "RANK",
                    "DENSE_RANK",
                    "NTILE",
                    "COUNT",
                ):
                    return "BIGINT"
                if inner_kind in ("PercentRank", "CumeDist") or inner_anon in ("PERCENT_RANK", "CUME_DIST"):
                    return "DOUBLE PRECISION"
                if inner is not None and (
                    inner_kind in ("Lag", "Lead", "FirstValue", "LastValue", "NthValue", "AnyValue")
                    or inner_anon in ("LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTH_VALUE", "ANY_VALUE")
                ):
                    arg_n = (
                        inner.expressions[0]
                        if inner_kind == "Anonymous" and inner.expressions
                        else inner.this
                    )
                    base_t = infer(arg_n)
                    if inner_kind in ("Lag", "Lead") or inner_anon in ("LAG", "LEAD"):
                        def_node = (
                            inner.expressions[2]
                            if inner_kind == "Anonymous" and len(inner.expressions) >= 3
                            else inner.args.get("default")
                        )
                        if def_node is not None and not isinstance(def_node, sqlglot_exp.Null):
                            def_t = infer(def_node)
                            if base_t is None or def_t is None:
                                return None
                            return merge((base_t, def_t))
                    return base_t
                win_t = self._window_aggregate_storage_type(node.sql(_sqlglot_dialect(self.dialect)))
                if win_t is not None:
                    if self.dialect == Dialect.SQLITE and win_t.upper() == "BLOB":
                        return "BLOB"
                    return canonical_type(win_t) or (win_t if self.dialect == Dialect.POSTGRES else None)
                return None
            if kind == "Cast":
                target = node.args.get("to")
                if target is None:
                    return None
                target_sql = (
                    target.sql(_sqlglot_dialect(self.dialect))
                    if self.dialect == Dialect.POSTGRES
                    else target.sql()
                )
                if (
                    self.dialect == Dialect.MYSQL
                    and isinstance(node.this, sqlglot_exp.Literal)
                    and node.this.args.get("is_string")
                    and not getattr(target, "expressions", None)
                ):
                    lit_s = str(node.this.this)
                    m_tl = re.search(
                        rf"\b(TIME|TIMESTAMP|DATETIME)\s*'{re.escape(lit_s)}'",
                        expr,
                        flags=re.IGNORECASE,
                    )
                    if m_tl:
                        kw = m_tl.group(1).upper()
                        base_tl = "TIME" if kw == "TIME" else "DATETIME"
                        m_frac = re.search(r"\.(\d+)", lit_s)
                        fsp_tl = min(len(m_frac.group(1)), 6) if m_frac else 0
                        return f"{base_tl}({fsp_tl})" if fsp_tl > 0 else base_tl
                if target_sql.strip().upper() == "UNKNOWN":
                    return None
                canon = canonical_type(target_sql)
                if self.dialect == Dialect.MYSQL and canon is not None and canon.startswith("CHAR("):
                    # MySQL/MariaDB CAST(x AS CHAR(N)) / NCHAR(N) produces VARCHAR(N)
                    # (wire type_code 253 = VAR_STRING), not fixed-length CHAR(N) (254).
                    return "VARCHAR" + canon[4:]
                if canon is not None:
                    return canon
                if self.dialect == Dialect.POSTGRES and isinstance(target, sqlglot_exp.DataType):
                    return target_sql
                return None
            if kind == "Array" and self.dialect == Dialect.POSTGRES:
                ch_nodes = list(node.expressions or ())
                if not ch_nodes:
                    return None
                def _infer_arr_elem(ch: Any) -> Optional[str]:
                    unw = ch
                    while isinstance(unw, (sqlglot_exp.Paren, sqlglot_exp.Collate)) and unw.this is not None:
                        unw = unw.this
                    if isinstance(unw, sqlglot_exp.Column):
                        col = self._lookup_col_def(unw.sql()) or self._lookup_col_def(unw.name)
                        dt_raw = (
                            col.data_type
                            if col is not None
                            else (
                                self._infer_cte_or_subquery_col_type(unw.sql())
                                or self._infer_cte_or_subquery_col_type(unw.name)
                            )
                        )
                        if dt_raw:
                            no_coll = split_trailing_collate(dt_raw, Dialect.POSTGRES)[0]
                            if not no_coll.endswith("[]"):
                                base_str = _pg_strip_arr_elem_mod(no_coll)
                                if base_str in ("VARCHAR", "BPCHAR", "NAME"):
                                    return base_str
                    return infer(ch)
                elem_types = [_infer_arr_elem(ch) for ch in ch_nodes]
                if all(t == "UNKNOWN" for t in elem_types):
                    return "TEXT[]"
                # In PostgreSQL, bare string literals have type `unknown` and
                # coerce to any explicitly typed element (e.g. ARRAY[1, '2'] -> INTEGER[]).
                non_str_lit_types = [
                    t
                    for ch, t in zip(ch_nodes, elem_types)
                    if not (isinstance(ch, sqlglot_exp.Literal) and ch.args.get("is_string"))
                    and t is not None
                    and t != "UNKNOWN"
                ]
                merged_elem = merge(non_str_lit_types) if non_str_lit_types else merge(elem_types)
                if merged_elem is not None:
                    # PostgreSQL array types are dimension-independent:
                    # ARRAY[ARRAY[1, 2]] has the same OID (integer[]) as ARRAY[1, 2].
                    elem_no_br = re.sub(r"(?:\[\])+$", "", merged_elem).strip()
                    return f"{elem_no_br}[]"
                # Elements of a type the inference does not model (an extension type such as
                # citext, a domain): ARRAY[col, ...] is still an array of that declared type.
                opaque: List[str] = []
                for ch in ch_nodes:
                    unw_ch = ch
                    while isinstance(unw_ch, (sqlglot_exp.Paren, sqlglot_exp.Collate)) and unw_ch.this is not None:
                        unw_ch = unw_ch.this
                    col_def = (
                        self._lookup_col_def(unw_ch.sql()) or self._lookup_col_def(unw_ch.name)
                        if isinstance(unw_ch, sqlglot_exp.Column)
                        else None
                    )
                    if col_def is None or col_def.data_type.strip().endswith("]"):
                        return None
                    opaque.append(split_trailing_collate(col_def.data_type, Dialect.POSTGRES)[0])
                if opaque and len({o.lower() for o in opaque}) == 1:
                    return f"{opaque[0]}[]"
                return None
            if kind == "Bracket" and self.dialect == Dialect.POSTGRES:
                # Unwrap nested brackets (e.g. a_int2d[1][1] or a_int2d[1:2][1:2]):
                # on PostgreSQL, any slice returns the array type; pure subscripts
                # always return the scalar element type (preserving VARCHAR/BPCHAR
                # OIDs rather than collapsing to TEXT).
                has_slice = False
                cur_n: Any = node
                while cur_n is not None and cur_n.__class__.__name__ == "Bracket":
                    if any(isinstance(e, sqlglot_exp.Slice) for e in (cur_n.expressions or ())):
                        has_slice = True
                    cur_n = cur_n.this
                base_t = infer(cur_n)
                if base_t is not None and base_t.endswith("[]"):
                    if has_slice:
                        return base_t
                    elem_raw = re.sub(r"(?:\[\])+$", "", base_t).strip()
                    stripped_elem = _pg_strip_arr_elem_mod(elem_raw)
                    if stripped_elem in ("VARCHAR", "BPCHAR"):
                        return stripped_elem
                    return canonical_type(stripped_elem) or stripped_elem
                return None
            def _is_pg_untyped_str_lit(n: Any) -> bool:
                if self.dialect != Dialect.POSTGRES or n is None:
                    return False
                u = n
                while isinstance(u, sqlglot_exp.Paren) and u.this is not None:
                    u = u.this
                return isinstance(u, sqlglot_exp.Literal) and bool(u.args.get("is_string"))

            if kind in ("Coalesce", "IfNull"):
                ch_list = list(node.iter_expressions())
                vals = [infer(ch) for ch in ch_list]
                if self.dialect == Dialect.POSTGRES:
                    typed_vals = [
                        v for ch, v in zip(ch_list, vals)
                        if not _is_pg_untyped_str_lit(ch) and v != "UNKNOWN"
                    ]
                    if typed_vals:
                        return merge(typed_vals)
                return merge(vals)
            if kind in ("Greatest", "Least"):
                vals = [infer(ch) for ch in node.iter_expressions()]
                if any(v is None for v in vals):
                    return None
                return merge(vals)
            if kind == "Nullif":
                if self.dialect == Dialect.POSTGRES:
                    # PostgreSQL NULLIF(a, b) resolves via the `=` operator and
                    # returns the coerced left operand (oprleft):
                    # - int* = int* keeps a's type (no widening)
                    # - float* = float* keeps a's type
                    # - exact = float* promotes to DOUBLE PRECISION
                    # - int* = numeric promotes to NUMERIC
                    # - NULLIF(NULL, b) resolves to b
                    a_t = infer(node.this)
                    b_t = infer(node.expression) if node.expression is not None else "UNKNOWN"
                    if a_t is None or b_t is None:
                        return None
                    if a_t == "UNKNOWN":
                        return b_t
                    if b_t == "UNKNOWN":
                        return a_t
                    int_types = ("SMALLINT", "INTEGER", "BIGINT")
                    float_types = ("REAL", "DOUBLE PRECISION")
                    if a_t in int_types and b_t in int_types:
                        return a_t
                    if a_t in float_types and b_t in float_types:
                        return a_t
                    if (a_t in (*int_types, "NUMERIC") and b_t in float_types) or (
                        b_t in (*int_types, "NUMERIC") and a_t in float_types
                    ):
                        return "DOUBLE PRECISION"
                    if (a_t in int_types and b_t == "NUMERIC") or (b_t in int_types and a_t == "NUMERIC"):
                        return "NUMERIC"
                    return merge((a_t, b_t))
                return infer(node.this)
            if kind == "If":
                t_br = infer(node.args.get("true"))
                f_br = infer(node.args.get("false"))
                if t_br is None or f_br is None:
                    return None
                return merge((t_br, f_br))
            if kind == "Case":
                branches: List[Optional[str]] = []
                branch_nodes: List[Any] = []
                default = node.args.get("default")
                if self.dialect == Dialect.POSTGRES and default is not None:
                    # PostgreSQL transformCaseExpr resolves ELSE before THEN branches.
                    inferred = infer(default)
                    if inferred is None:
                        return None
                    branches.append(inferred)
                    branch_nodes.append(default)
                for branch in node.args.get("ifs") or ():
                    value = branch.args.get("true")
                    if value is not None:
                        inferred = infer(value)
                        if inferred is None:
                            return None
                        branches.append(inferred)
                        branch_nodes.append(value)
                if self.dialect != Dialect.POSTGRES and default is not None:
                    inferred = infer(default)
                    if inferred is None:
                        return None
                    branches.append(inferred)
                    branch_nodes.append(default)
                if self.dialect == Dialect.POSTGRES:
                    typed_branches = [
                        b for n_br, b in zip(branch_nodes, branches)
                        if not _is_pg_untyped_str_lit(n_br) and b != "UNKNOWN"
                    ]
                    if typed_branches:
                        return merge(typed_branches)
                return merge(branches)
            if kind == "BitString" and self.dialect == Dialect.POSTGRES:
                bits = str(node.this or "")
                return f"BIT({len(bits)})" if bits else "BIT VARYING"
            if kind in ("Add", "Sub", "Mul", "Div", "Mod", "IntDiv"):
                left, right = infer(node.this), infer(node.expression)
                if self.dialect == Dialect.POSTGRES and kind in ("Add", "Sub"):
                    pg_tstz = ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE")
                    pg_ts = ("TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE")
                    pg_tm = ("TIME", "TIME WITHOUT TIME ZONE")
                    pg_tmtz = ("TIMETZ", "TIME WITH TIME ZONE")
                    if left == "INTERVAL" and right == "INTERVAL":
                        return "INTERVAL"
                    if kind == "Sub":
                        if (left in pg_tstz and right in pg_tstz) or (left in pg_ts and right in pg_ts) or (
                            left in pg_tm and right in pg_tm
                        ):
                            return "INTERVAL"
                        if left == "DATE" and right == "DATE":
                            return "INTEGER"
                        if left == "DATE" and right in ("SMALLINT", "INTEGER"):
                            return "DATE"
                        if (left == "DATE" or left in pg_ts) and right == "INTERVAL":
                            return "TIMESTAMP"
                        if left in pg_tm and right == "INTERVAL":
                            return "TIME"
                        if left in pg_tmtz and right == "INTERVAL":
                            return "TIME WITH TIME ZONE"
                    else:
                        if (left == "DATE" and right in ("SMALLINT", "INTEGER")) or (
                            right == "DATE" and left in ("SMALLINT", "INTEGER")
                        ):
                            return "DATE"
                        if (left == "DATE" and right in pg_tm) or (right == "DATE" and left in pg_tm):
                            return "TIMESTAMP"
                        if (left == "DATE" and right in pg_tmtz) or (right == "DATE" and left in pg_tmtz):
                            return "TIMESTAMP WITH TIME ZONE"
                        if ((left == "DATE" or left in pg_ts) and right == "INTERVAL") or (
                            (right == "DATE" or right in pg_ts) and left == "INTERVAL"
                        ):
                            return "TIMESTAMP"
                        if (left in pg_tm and right == "INTERVAL") or (right in pg_tm and left == "INTERVAL"):
                            return "TIME"
                        if (left in pg_tmtz and right == "INTERVAL") or (right in pg_tmtz and left == "INTERVAL"):
                            return "TIME WITH TIME ZONE"
                if left not in ranks or right not in ranks:
                    return None
                merged = merge((left, right))
                if kind == "Div" and merged in ("SMALLINT", "INTEGER", "BIGINT") and self.dialect != Dialect.POSTGRES:
                    return "NUMERIC" if self.dialect == Dialect.MYSQL else "DOUBLE PRECISION"
                if kind == "IntDiv":
                    # MySQL/MariaDB DIV: integer result (BIGINT on MySQL;
                    # MariaDB's width rule is applied below).
                    return "BIGINT" if merged in ("SMALLINT", "INTEGER", "BIGINT") else None
                if (
                    kind in ("Add", "Sub", "Mul")
                    and merged in ("SMALLINT", "INTEGER")
                    and self.dialect != Dialect.POSTGRES
                ):
                    # PostgreSQL integer operators keep the wider operand type
                    # (int4 + int4 is int4, overflow raises); other engines'
                    # integer arithmetic is 64-bit (MariaDB's width rule is
                    # applied below).
                    return "BIGINT"
                if merged == "REAL" and not (
                    self.dialect == Dialect.POSTGRES
                    and left == "REAL"
                    and right == "REAL"
                    and kind in ("Add", "Sub", "Mul", "Div")
                ):
                    return "DOUBLE PRECISION"
                return merged
            if kind in ("Subquery", "Select") and self.dialect in (Dialect.POSTGRES, Dialect.MYSQL):
                # A scalar subquery has the type of its single projection
                # (stored as TEXT it returned '0.3' where the view returns 0.3).
                inner = node.this if kind == "Subquery" else node
                if isinstance(inner, sqlglot_exp.Select) and len(inner.expressions) == 1:
                    e = inner.expressions[0]
                    if isinstance(e, sqlglot_exp.Alias):
                        e = e.this
                    # Resolve the projection's columns in the subquery's own
                    # scope first (u.x, not an outer t.x of the same name);
                    # unknown when that is not provable.
                    scoped = self._scope_qualified_expr(e) if e.parent is not None else None
                    if scoped is None:
                        return None
                    e = scoped
                    if isinstance(e, (sqlglot_exp.Sum, sqlglot_exp.Avg, sqlglot_exp.Count)):
                        return infer(sqlglot_exp.Window(this=e.copy()))
                    if isinstance(e, (sqlglot_exp.Min, sqlglot_exp.Max)):
                        return infer(e.this)
                    return infer(e)
                return None
            if isinstance(node, (sqlglot_exp.Dot, sqlglot_exp.Column, sqlglot_exp.Filter)):
                pg_cat_fn = _unwrap_pg_catalog_agg_node(node, self.dialect)
                if pg_cat_fn is not None:
                    pg_fn_up = (
                        pg_cat_fn.name.upper()
                        if isinstance(pg_cat_fn, sqlglot_exp.Anonymous)
                        else pg_cat_fn.sql_name().upper()
                    )
                    if isinstance(pg_cat_fn, sqlglot_exp.AggFunc) or pg_fn_up in agg_fn_names:
                        agg_item = _parse_single_agg_expr(
                            node.sql(_sqlglot_dialect(self.dialect)), "__agg", dialect=self.dialect
                        )
                        if agg_item is not None and agg_item.agg_func is not None:
                            agg_t = (
                                self._infer_expr_storage_type_or_none(agg_item)
                                or self._infer_expr_storage_type(agg_item)
                            )
                            return canonical_type(agg_t) or (agg_t if self.dialect == Dialect.POSTGRES else None)
                        if self.dialect == Dialect.POSTGRES:
                            routed_agg_t = self._aggregate_call_storage_type(pg_cat_fn)
                            if routed_agg_t is not None:
                                return canonical_type(routed_agg_t) or routed_agg_t
                if (
                    self.dialect == Dialect.POSTGRES
                    and isinstance(node, sqlglot_exp.Filter)
                    and isinstance(node.this, sqlglot_exp.Expr)
                ):
                    routed_flt_t = self._aggregate_call_storage_type(node.this)
                    if routed_flt_t is not None:
                        return canonical_type(routed_flt_t) or routed_flt_t
                if (
                    self.dialect == Dialect.POSTGRES
                    and isinstance(node, sqlglot_exp.Dot)
                    and isinstance(node.expression, sqlglot_exp.Anonymous)
                    and self.view.native_scalar_types
                ):
                    native_st = dict(self.view.native_scalar_types).get(
                        f"{str(node.expression.name).upper()}/{len(node.expression.expressions)}"
                    )
                    if native_st is not None and self._is_pg_pseudotype(native_st):
                        return canonical_type(native_st)
            if isinstance(node, sqlglot_exp.AggFunc) or (
                kind == "Anonymous" and node.name.upper() in agg_fn_names
            ):
                # An aggregate inside a larger expression has the same result
                # type as the projected aggregate (e.g. PostgreSQL
                # 1.0 * SUM(int) is NUMERIC, not DOUBLE PRECISION).
                agg_item = _parse_single_agg_expr(
                    node.sql(_sqlglot_dialect(self.dialect)), "__agg", dialect=self.dialect
                )
                if agg_item is not None and agg_item.agg_func is not None:
                    agg_t = (
                        self._infer_expr_storage_type_or_none(agg_item)
                        or self._infer_expr_storage_type(agg_item)
                    )
                    return canonical_type(agg_t) or (agg_t if self.dialect == Dialect.POSTGRES else None)
                if self.dialect == Dialect.POSTGRES:
                    routed_agg_t = self._aggregate_call_storage_type(node)
                    if routed_agg_t is not None:
                        return canonical_type(routed_agg_t) or routed_agg_t
                return None
            if (
                self.dialect == Dialect.POSTGRES
                and kind == "Anonymous"
                and node.name.upper() in (
                    "JSONB_AGG",
                    "JSON_AGG_STRICT",
                    "JSONB_AGG_STRICT",
                    "JSON_OBJECT_AGG_STRICT",
                    "JSONB_OBJECT_AGG_STRICT",
                    "JSON_OBJECT_AGG_UNIQUE",
                    "JSONB_OBJECT_AGG_UNIQUE",
                    "JSON_OBJECT_AGG_UNIQUE_STRICT",
                    "JSONB_OBJECT_AGG_UNIQUE_STRICT",
                    "XMLAGG",
                    "RANGE_AGG",
                    "RANGE_INTERSECT_AGG",
                )
            ):
                routed_agg_t = self._aggregate_call_storage_type(node)
                if routed_agg_t is not None:
                    return canonical_type(routed_agg_t) or routed_agg_t
            if self.dialect == Dialect.POSTGRES:
                pg_tstz = ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE")
                pg_ts = ("TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE")
                pg_tmtz = ("TIMETZ", "TIME WITH TIME ZONE")
                if kind == "Interval":
                    return "INTERVAL"
                if kind == "TimestampTrunc":
                    arg_t = infer(node.this)
                    if arg_t in pg_tstz:
                        return "TIMESTAMP WITH TIME ZONE"
                    if arg_t in pg_ts:
                        return "TIMESTAMP"
                    if arg_t == "INTERVAL":
                        return "INTERVAL"
                    return None
                if kind == "AtTimeZone":
                    arg_t = infer(node.this)
                    if arg_t in pg_tstz:
                        return "TIMESTAMP"
                    if arg_t in pg_ts:
                        return "TIMESTAMP WITH TIME ZONE"
                    if arg_t in pg_tmtz:
                        return "TIME WITH TIME ZONE"
                    return None
                if kind == "DateAdd":
                    arg_t = infer(node.this)
                    if arg_t in pg_tstz:
                        return "TIMESTAMP WITH TIME ZONE"
                    if arg_t in pg_ts:
                        return "TIMESTAMP"
                    return None
                if kind == "UnixToTime":
                    return "TIMESTAMP WITH TIME ZONE"
                if kind == "Extract":
                    has_dp = bool(re.search(r"\bdate_part\s*\(", expr, flags=re.IGNORECASE))
                    has_ex = bool(re.search(r"\bextract\s*\(", expr, flags=re.IGNORECASE))
                    if has_dp and not has_ex:
                        return "DOUBLE PRECISION"
                    if has_ex and not has_dp:
                        return "NUMERIC" if self.engine_version.at_least((14, 0, 0)) else "DOUBLE PRECISION"
                    return None
                if kind == "Tuple":
                    return "RECORD"
                if kind == "Subquery" and isinstance(node.this, sqlglot_exp.Select) and len(node.this.expressions or ()) == 1:
                    sub_sel = node.this
                    sub_proj = sub_sel.expressions[0]
                    sub_inner = sub_proj.this if isinstance(sub_proj, sqlglot_exp.Alias) else sub_proj
                    if isinstance(sub_inner, sqlglot_exp.Expr):
                        infer_depth[0] += 1
                        try:
                            return infer(sub_inner)
                        finally:
                            infer_depth[0] -= 1
                if kind == "Select" and len(node.expressions or ()) == 1:
                    sub_proj = node.expressions[0]
                    sub_inner = sub_proj.this if isinstance(sub_proj, sqlglot_exp.Alias) else sub_proj
                    if isinstance(sub_inner, sqlglot_exp.Expr):
                        infer_depth[0] += 1
                        try:
                            return infer(sub_inner)
                        finally:
                            infer_depth[0] -= 1
                if (
                    kind == "Anonymous"
                    and node.name.upper() == "ROW"
                    and not (isinstance(node.parent, sqlglot_exp.Dot) and node.parent.expression is node)
                ):
                    return "RECORD"
                if kind == "Anonymous" and self.view.native_scalar_types:
                    native_st = dict(self.view.native_scalar_types).get(
                        f"{str(node.name).upper()}/{len(node.expressions)}"
                    )
                    if native_st is not None and self._is_pg_pseudotype(native_st):
                        return canonical_type(native_st)
                if kind == "StringToArray" or (
                    kind == "Anonymous" and node.name.upper() in ("REGEXP_SPLIT_TO_ARRAY", "STRING_TO_ARRAY")
                ):
                    return "TEXT[]"
                if kind in ("ArraySize", "ArrayPosition"):
                    return "INTEGER"
                if kind == "ArrayToString":
                    return "TEXT"
                if kind in ("ArrayConcat", "ArrayAppend", "ArrayPrepend", "ArrayRemove", "ArrayReplace") and node.this is not None:
                    arr_t = infer(node.this)
                    return arr_t if arr_t is not None and arr_t.endswith("[]") else None
                if kind == "DPipe":
                    # `a || b`: array concatenation preserves/merges the array type;
                    # text concatenation returns TEXT; bytea/jsonb stay unknown.
                    l_t, r_t = infer(node.this), infer(node.expression)
                    if l_t is not None and l_t.endswith("[]") and r_t is not None and r_t.endswith("[]"):
                        return merge((l_t, r_t))
                    if l_t is not None and l_t.endswith("[]") and r_t != "TEXT":
                        return l_t
                    if r_t is not None and r_t.endswith("[]") and l_t != "TEXT":
                        return r_t
                    if l_t == "TEXT" or r_t == "TEXT":
                        return "TEXT"
                    return None
            if isinstance(node, sqlglot_exp.Func):
                fn_name = (
                    node.name.upper()
                    if isinstance(node, sqlglot_exp.Anonymous)
                    else (node.sql_name() or kind).upper()
                )
                if fn_name in str_fn_names:
                    return "TEXT"
                if self.dialect == Dialect.POSTGRES and fn_name in self._PG_TEXT_FN_NAMES:
                    return "TEXT"
                if fn_name in int_fn_names:
                    return "INTEGER" if self.dialect == Dialect.POSTGRES else "BIGINT"
                if self.dialect == Dialect.MYSQL and fn_name in mysql_int_fn_names:
                    return "BIGINT"
                if fn_name in ("LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTH_VALUE"):
                    base_t = infer(node.this)
                    if fn_name in ("LAG", "LEAD"):
                        def_node = node.args.get("default")
                        if def_node is not None and not isinstance(def_node, sqlglot_exp.Null):
                            def_t = infer(def_node)
                            if base_t is None or def_t is None:
                                return None
                            return merge((base_t, def_t))
                    return base_t
            return None

        if self.dialect == Dialect.MYSQL:
            is_mdb = self.subdialect == EngineSubdialect.MARIADB
            top_node = root
            while top_node is not None and top_node.__class__.__name__ == "Paren":
                top_node = top_node.this
            top_is_cond = top_node is not None and top_node.__class__.__name__ in (
                "Coalesce", "IfNull", "If", "Case", "Greatest", "Least",
            )
            my_shape = self._mysql_int_expr_shape(root, is_mariadb=is_mdb, include_cond=True)
            if my_shape is not None:
                s_kind, s_prec, s_len, s_u, s_rank = my_shape
                if s_kind == "DOUBLE":
                    return self._float_type()
                if s_kind == "DECIMAL":
                    return f"DECIMAL({min(65, max(1, s_prec))}, 0)"
                if s_kind == "INT":
                    if is_mdb:
                        if not top_is_cond:
                            if s_len >= 10:
                                return "BIGINT UNSIGNED" if s_u else "BIGINT"
                            return "INT UNSIGNED" if s_u else "INT"
                        if s_u:
                            rank_name = {1: "TINYINT", 2: "SMALLINT", 3: "MEDIUMINT", 4: "INT", 5: "BIGINT"}[s_rank]
                            return f"{rank_name} UNSIGNED"
                    else:
                        if not top_is_cond:
                            return "BIGINT UNSIGNED" if s_u else "BIGINT"
                        rank_name = {1: "TINYINT", 2: "SMALLINT", 3: "MEDIUMINT", 4: "INT", 5: "BIGINT"}[s_rank]
                        return f"{rank_name} UNSIGNED" if s_u else rank_name
        inferred = infer(root)
        if inferred is None or inferred == "UNKNOWN":
            return None
        if inferred == "BIGINT UNSIGNED" and self.dialect == Dialect.MYSQL:
            return "BIGINT UNSIGNED"
        if inferred == "BLOB" and self.dialect == Dialect.SQLITE:
            return "BLOB"
        if inferred == "TEXT" and self.dialect == Dialect.POSTGRES:
            return self._pg_string_result_type(root) or "TEXT"
        if inferred == "NUMERIC":
            if self.dialect == Dialect.POSTGRES:
                return "NUMERIC"
            if self.dialect == Dialect.MYSQL:
                ps = self._exact_numeric_precision_scale(expr)
                if ps is not None:
                    return f"DECIMAL({ps[0]}, {ps[1]})"
                return "DECIMAL(38, 10)"
            return "NUMERIC"
        if inferred == "BOOLEAN":
            return "BOOLEAN" if self.dialect == Dialect.POSTGRES else "INTEGER"
        if inferred in ("SMALLINT", "INTEGER", "BIGINT") and self.dialect != Dialect.POSTGRES:
            if self.dialect == Dialect.MYSQL and self.subdialect == EngineSubdialect.MARIADB:
                if inferred == "INTEGER":
                    return "INT"
            return self._int_type()
        if inferred in ("REAL", "DOUBLE PRECISION") and self.dialect != Dialect.POSTGRES:
            return self._float_type()
        return self._normalize_dialect_type(inferred)


    def _literal_storage_type(self, literal: Any) -> str:
        """Storage type of a CTE/derived-table column defined by a bare literal.

        PostgreSQL types an integer literal as integer (bigint/numeric only
        when out of range) and a decimal literal as numeric; a string literal
        resolves to text. Other engines keep the previous mapping.
        """
        text = str(literal.this)
        if self.dialect == Dialect.POSTGRES:
            if literal.args.get("is_string"):
                return "TEXT"
            n_lit = _integer_literal_value(text)
            if n_lit is not None:
                n = n_lit
                if -(2 ** 31) <= n < 2 ** 31:
                    return "INTEGER"
                return "BIGINT" if -(2 ** 63) <= n < 2 ** 63 else "NUMERIC"
            # Every non-integer numeric literal, exponent included, is NUMERIC.
            return "NUMERIC"
        if (
            self.subdialect == EngineSubdialect.MARIADB
            and (n_maria := _integer_literal_value(text)) is not None
            and -(2 ** 31) <= n_maria < 2 ** 31
        ):
            # MariaDB types a small integer literal column as INT (a recursive
            # CTE's `0` seed column is INT; checked natively).
            return "INT"
        return self._float_type() if "." in text else self._int_type()

    def _pg_string_result_type(self, node: Any) -> Optional[str]:
        """PostgreSQL type of a string-valued COALESCE/CASE/NULLIF expression.

        Untyped string literals adopt the type of the first typed input in
        PostgreSQL's resolution order (COALESCE: argument order; CASE: ELSE
        first) with its modifier dropped (COALESCE(varchar(32), 'x') is character varying,
        COALESCE(char(3), 'x') is bpchar); string functions return text; all
        literal branches resolve to text.
        """
        kind = node.__class__.__name__
        if kind in ("Paren", "Collate"):
            return self._pg_string_result_type(node.this)
        if kind == "Literal":
            return None
        if kind == "Null":
            return None
        if kind == "Column":
            col = self._lookup_col_def(node.sql()) or self._lookup_col_def(node.name)
            if col is not None:
                return self._pg_string_result_type_from_name(col.data_type)
            cte_t = self._infer_cte_or_subquery_col_type(node.name)
            if cte_t is not None:
                return self._pg_string_result_type_from_name(cte_t)
            return "TEXT"
        if kind == "Cast":
            target = node.args.get("to")
            return self._pg_string_result_type_from_name(target.sql() if target is not None else "")
        if kind == "Nullif":
            # Verified natively across the full 6x6 matrix on PostgreSQL 18:
            # NULLIF(a, b) returns the left-operand type of PostgreSQL's chosen `=` operator.
            ta = self._pg_string_result_type(node.this) if node.this is not None else None
            tb = self._pg_string_result_type(node.expression) if node.expression is not None else None
            if ta == "NAME":
                return "NAME"
            if ta is None:
                if tb in ("NAME", "BPCHAR"):
                    return tb
                return "TEXT" if tb is not None else None
            if ta == "BPCHAR":
                return "BPCHAR" if tb in (None, "BPCHAR", "VARCHAR") else "TEXT"
            if ta == "VARCHAR":
                return "BPCHAR" if tb == "BPCHAR" else "TEXT"
            return "TEXT"
        branches: List[Any] = []
        if kind in ("Coalesce", "IfNull", "Greatest", "Least"):
            branches = list(node.iter_expressions())
        elif kind == "Case":
            # PostgreSQL resolves a CASE with its ELSE result first, then the
            # THEN results in order (transformCaseExpr), and keeps the first
            # typed string input: varchar, bpchar and text convert implicitly
            # into each other (checked natively: CASE ... THEN varchar ELSE
            # char(3) END is bpchar, the reverse is varchar).
            branches = [node.args.get("default")]
            branches += [b.args.get("true") for b in (node.args.get("ifs") or ())]
        elif kind == "If":
            branches = [node.args.get("true"), node.args.get("false")]
        else:
            return "TEXT"
        resolved_branches: List[str] = []
        for branch in branches:
            if branch is None:
                continue
            t = self._pg_string_result_type(branch)
            if t is not None:
                resolved_branches.append(t)
        if not resolved_branches:
            return None
        # Verified natively on PostgreSQL 18: TEXT first stays TEXT (even when
        # mixed with NAME); otherwise NAME beats VARCHAR/BPCHAR in either order
        # (COALESCE/GREATEST/LEAST over name + char/varchar resolve to name);
        # VARCHAR/BPCHAR/TEXT keep the first typed input.
        if resolved_branches[0] == "TEXT":
            return "TEXT"
        if "NAME" in resolved_branches:
            return "NAME"
        return resolved_branches[0]

    @staticmethod
    def _pg_string_result_type_from_name(type_name: str) -> str:
        tt = parse_type_text(type_name.strip(), Dialect.POSTGRES)
        if tt is None or tt.modifiers or tt.array_dims:
            return "TEXT"
        base = tt.name
        if base in ("VARCHAR", "CHARACTER VARYING"):
            return "VARCHAR"
        if base in ("CHAR", "CHARACTER", "BPCHAR", "NCHAR"):
            return "BPCHAR"
        if base == "NAME":
            return "NAME"
        return "TEXT"

    def _pg_split_type_and_collation(self, data_type: str) -> Tuple[str, str]:
        return split_trailing_collate(data_type, Dialect.POSTGRES)

    def _pg_cast_expr_to_type(self, expr: str, target_dt: str) -> str:
        type_part, coll_tail = self._pg_split_type_and_collation(target_dt)
        if not type_part:
            return expr
        casted = f"CAST(({expr}) AS {type_part})"
        return f"({casted}{coll_tail})" if coll_tail else casted

    def _pg_branch_expr_needs_cast(
        self,
        item: SelectItem,
        branch_ctx: Any,
        common_dt: str,
    ) -> bool:
        """Whether a PostgreSQL set-operation branch expression must be cast to
        the widened ``common_dt`` before key canonicalization / trigger upserts."""
        if self.dialect != Dialect.POSTGRES or not common_dt or not common_dt.strip():
            return False
        raw = item.raw_expr.strip()
        if _is_untyped_null_expr(raw, dialect=Dialect.POSTGRES):
            return True
        try:
            lit_ast = parse_sql_ast(_unwrap_outer_parens(raw, dialect=Dialect.POSTGRES), dialect=Dialect.POSTGRES)
            if isinstance(lit_ast, sqlglot_exp.Literal) and lit_ast.args.get("is_string"):
                return True
        except sqlglot.errors.SqlglotError:
            pass
        b_dt: Optional[str] = None
        ts_b = branch_ctx.primary_schema
        if ts_b is not None and item.source_col and _is_simple_column_expr(raw, dialect=Dialect.POSTGRES):
            src_low = _unquote_ident(item.source_col, dialect=Dialect.POSTGRES).lower()
            c_b = next((c for k, c in ts_b.columns.items() if k.lower() == src_low), None)
            if c_b is not None:
                b_dt = c_b.data_type
        resolved_b_dt: str = b_dt if b_dt is not None else str(branch_ctx._infer_expr_storage_type(item))
        return self._pg_canonical_compare_type(resolved_b_dt) != self._pg_canonical_compare_type(common_dt)

    def _pg_canonical_compare_type(self, data_type: str) -> str:
        """Canonicalize a PostgreSQL type string for widened-branch equality checks."""
        type_part, coll_tail = self._pg_split_type_and_collation(data_type)
        elem, brackets = split_array_suffix(type_part, Dialect.POSTGRES)
        arr_suffix = "[]" if brackets else ""
        if '"' in elem:
            low_e = collapse_type_spacing(elem, Dialect.POSTGRES)
            if low_e.lower() in ('"bit"', 'pg_catalog."bit"'):
                norm_elem = 'pg_catalog."bit"'
            else:
                norm_elem = low_e
        else:
            u = collapse_type_spacing(elem, Dialect.POSTGRES).upper()
            tt = parse_type_text(u, Dialect.POSTGRES)
            if (
                tt is not None
                and tt.params is not None
                and tt.flat_params
                and not tt.qualified
                and all(w.isascii() and w.isalpha() for w in tt.head_words)
            ):
                base_n = f"{' '.join(tt.head_words)}{tt.after_params}".strip()
                mod_s = "(" + ",".join("".join(u[t.start : t.end + 1] for t in arg) for arg in tt.params) + ")"
            else:
                base_n, mod_s = u, ""
            alias_map = {
                "INT2": "SMALLINT",
                "SMALLSERIAL": "SMALLINT",
                "SERIAL2": "SMALLINT",
                "INT": "INTEGER",
                "INT4": "INTEGER",
                "SERIAL": "INTEGER",
                "SERIAL4": "INTEGER",
                "INT8": "BIGINT",
                "BIGSERIAL": "BIGINT",
                "SERIAL8": "BIGINT",
                "DECIMAL": "NUMERIC",
                "DEC": "NUMERIC",
                "FLOAT4": "REAL",
                "FLOAT8": "DOUBLE PRECISION",
                "DOUBLE": "DOUBLE PRECISION",
                "BOOL": "BOOLEAN",
                "CHARACTER VARYING": "VARCHAR",
                "CHARACTER": "BPCHAR",
                "CHAR": "BPCHAR",
                "NCHAR": "BPCHAR",
                "VARBIT": "BIT VARYING",
                "TIMESTAMP WITHOUT TIME ZONE": "TIMESTAMP",
                "TIMESTAMP WITH TIME ZONE": "TIMESTAMPTZ",
                "TIME WITHOUT TIME ZONE": "TIME",
                "TIME WITH TIME ZONE": "TIMETZ",
            }
            canon_base = alias_map.get(base_n, base_n)
            if not mod_s and not arr_suffix:
                if base_n == "BIT":
                    mod_s = "(1)"
                elif base_n in ("CHAR", "CHARACTER", "NCHAR"):
                    mod_s = "(1)"
            norm_elem = f"{canon_base}{mod_s}"
        norm_coll = ""
        coll_parts = trailing_collation_name(data_type, Dialect.POSTGRES) if coll_tail else None
        if coll_parts:
            if len(coll_parts) == 2 and coll_parts[0][1].upper() == "PG_CATALOG":
                coll_parts = coll_parts[1:]
            if coll_parts[0][2]:
                c_body = ".".join(part[0] for part in coll_parts)
            else:
                c_body = '"' + ".".join(part[0] for part in coll_parts).lower() + '"'
            norm_coll = f" COLLATE {c_body}"
        return f"{norm_elem}{arr_suffix}{norm_coll}"

    # PostgreSQL functions whose result is always `text` (for any argument types).
    _PG_TEXT_FN_NAMES = frozenset({
        "MD5", "ENCODE", "TO_CHAR", "LPAD", "RPAD", "LEFT", "RIGHT", "INITCAP", "REVERSE", "REPEAT",
        "TRANSLATE", "SPLIT_PART", "FORMAT", "QUOTE_IDENT", "QUOTE_LITERAL", "QUOTE_NULLABLE", "BTRIM",
        "CHR", "REGEXP_REPLACE", "OVERLAY", "TO_HEX", "CONCAT", "CONCAT_WS", "UPPER", "LOWER", "SUBSTRING",
        "SUBSTR", "TRIM", "LTRIM", "RTRIM", "REPLACE",
    })

    _PG_NUMERIC_CHAIN_RANK = {
        "SMALLINT": 1, "INT2": 1, "INTEGER": 2, "INT": 2, "INT4": 2, "BIGINT": 3, "INT8": 3,
        "NUMERIC": 4, "DECIMAL": 4, "DEC": 4, "REAL": 5, "FLOAT4": 5,
        "DOUBLE PRECISION": 6, "FLOAT8": 6, "FLOAT": 6,
    }

    def _pg_refuse_lossy_setop_conversion(
        self, types: Sequence[str], arm_ids: Sequence[int], arm_tree: Any
    ) -> None:
        """Refuse a set operation in which an arm is converted through a lossy intermediate type.

        PostgreSQL resolves each set operation's column types pairwise over the parse
        tree: every node's result type is the common type of its two operands, and an
        arm's values are converted at every node on the path to the root. The widened
        storage type and the population/trigger casts convert each arm once, directly to
        the final type, which equals PostgreSQL's chain unless an intermediate type is
        narrower than the arm and the final type. The only such case among the numeric
        family is REAL as an intermediate type for INTEGER/BIGINT/NUMERIC arms joined to
        DOUBLE PRECISION later (16777217 -> REAL -> DOUBLE PRECISION is 16777216, while
        16777217 -> DOUBLE PRECISION is exact). That path is refused only when it
        actually occurs in the tree (`d UNION ALL i UNION ALL r` converts `i` straight
        from the DOUBLE PRECISION node and is exact)."""
        ranks: Dict[int, int] = {}
        for t, arm in zip(types, arm_ids):
            base = type_base_upper(self._pg_split_type_and_collation(t)[0], Dialect.POSTGRES)
            rank = self._PG_NUMERIC_CHAIN_RANK.get(base)
            if rank is None:
                return  # not a purely numeric column: category rules decide
            ranks[arm] = max(ranks.get(arm, 0), rank)
        if max(ranks.values(), default=0) != 6:
            return
        tree = arm_tree
        if tree is None:
            ordered = list(arm_ids)
            tree = ordered[0]
            for nxt in ordered[1:]:
                tree = (tree, nxt)

        def _walk(node: Any, is_root: bool) -> Tuple[int, bool]:
            if isinstance(node, tuple):
                l_rank, l_wide = _walk(node[0], False)
                r_rank, r_wide = _walk(node[1], False)
                rank, wide = max(l_rank, r_rank), l_wide or r_wide
                if rank == 5 and wide and not is_root:
                    raise UnsupportedMaterializedViewError(
                        "PostgreSQL converts an INTEGER, BIGINT or NUMERIC arm of this set operation through REAL "
                        "before joining it with a DOUBLE PRECISION arm (for example 16777217 becomes 16777216), "
                        "which the incremental maintenance does not model; cast the arms explicitly or reorder "
                        "the arms so that no REAL-typed pair is formed first."
                    )
                return rank, wide
            rank = ranks.get(node, 0)
            return rank, rank in (2, 3, 4)

        _walk(tree, True)

    def _common_storage_type(
        self,
        types: Sequence[str],
        *,
        has_null: bool = False,
        explicit_colls: Optional[Sequence[Optional[str]]] = None,
        arm_ids: Optional[Sequence[int]] = None,
        arm_tree: Any = None,
    ) -> str:
        """Merge column storage types across branches of a set operation
        (UNION ALL / UNION / INTERSECT / EXCEPT) using target dialect widening rules.

        ``arm_ids[k]`` is the identifier of the arm that contributed ``types[k]`` and
        ``arm_tree`` is the set-operation tree over those identifiers (nested tuples,
        see ``_set_operation_arm_tree``). Without a tree the arms form one flat
        left-to-right chain."""
        paired = [
            (t.strip(), explicit_colls[idx] if (explicit_colls is not None and idx < len(explicit_colls)) else None, idx)
            for idx, t in enumerate(types)
            if t and t.strip()
        ]
        raw_nonempty = [t for t, _, _ in paired]
        exp_colls_nonempty = [ec for _, ec, _ in paired]
        ids_nonempty = [
            arm_ids[idx] if (arm_ids is not None and idx < len(arm_ids)) else idx for _, _, idx in paired
        ]
        if not raw_nonempty:
            return "VARCHAR(255)" if self.dialect == Dialect.MYSQL else "TEXT"

        if self.dialect == Dialect.POSTGRES:
            if len(raw_nonempty) >= 3:
                self._pg_refuse_lossy_setop_conversion(raw_nonempty, ids_nonempty, arm_tree)

            def _pg_norm_branch_type(raw_t: str) -> str:
                t_part, c_tail = self._pg_split_type_and_collation(raw_t)
                # Preserve unbounded CHARACTER VARYING / VARCHAR (do not let
                # _normalize_dialect_type invent a synthetic VARCHAR(255) cap).
                if re.sub(r"\s+", " ", t_part.upper()).strip() in ("CHARACTER VARYING", "VARCHAR"):
                    return f"VARCHAR{c_tail}"
                m_a = re.match(r"^(.*?)((?:\[\])+)$", t_part)
                if m_a:
                    el = m_a.group(1).strip()
                    if re.sub(r"\s+", " ", el.upper()).strip() in ("CHARACTER VARYING", "VARCHAR"):
                        return f"VARCHAR{m_a.group(2)}{c_tail}"
                    return f"{self._normalize_dialect_type(el)}{m_a.group(2)}{c_tail}"
                return f"{self._normalize_dialect_type(t_part).strip()}{c_tail}"

            def _pg_norm_coll_key(coll_clause: str) -> str:
                body = re.sub(r"^\s*COLLATE\s+", "", coll_clause.strip(), flags=re.IGNORECASE)
                body = re.sub(r'^(?:"pg_catalog"|pg_catalog)\.', "", body, flags=re.IGNORECASE).strip()
                if body and not body.startswith('"'):
                    body = f'"{body.lower()}"'
                return body

            def _pg_base_token(type_no_coll: str) -> str:
                s = type_no_coll.strip()
                if s.lower() in ('"bit"', 'pg_catalog."bit"'):
                    return "BIT"
                if '"' in s:
                    return s
                u = re.sub(r"\s*\([^)]*\)", "", re.sub(r"\s+", " ", s.upper())).strip()
                if u.startswith("INTERVAL"):
                    return "INTERVAL"
                return u

            def _pg_strip_typmod(type_no_coll: str) -> str:
                b = _pg_base_token(type_no_coll)
                if b in ("NUMERIC", "DECIMAL", "DEC"):
                    return "NUMERIC"
                if b in ("VARCHAR", "CHARACTER VARYING"):
                    return "VARCHAR"
                if b in ("CHAR", "CHARACTER", "BPCHAR", "NCHAR"):
                    return "BPCHAR"
                if b == "BIT":
                    return 'pg_catalog."bit"'
                if b in ("VARBIT", "BIT VARYING"):
                    return "BIT VARYING"
                if b in ("TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE"):
                    return "TIMESTAMP"
                if b in ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE"):
                    return "TIMESTAMPTZ"
                if b in ("TIME", "TIME WITHOUT TIME ZONE"):
                    return "TIME"
                if b in ("TIMETZ", "TIME WITH TIME ZONE"):
                    return "TIMETZ"
                if b == "INTERVAL":
                    return "INTERVAL"
                return type_no_coll

            pg_builtin_cat = {
                "SMALLINT": "N", "INT2": "N", "INTEGER": "N", "INT": "N", "INT4": "N",
                "BIGINT": "N", "INT8": "N", "NUMERIC": "N", "DECIMAL": "N", "DEC": "N",
                "REAL": "N", "FLOAT4": "N", "DOUBLE PRECISION": "N", "FLOAT8": "N",
                "TEXT": "S", "VARCHAR": "S", "CHARACTER VARYING": "S",
                "CHAR": "S", "CHARACTER": "S", "BPCHAR": "S", "NCHAR": "S", "NAME": "S",
                "DATE": "D", "TIMESTAMP": "D", "TIMESTAMP WITHOUT TIME ZONE": "D",
                "TIMESTAMPTZ": "D", "TIMESTAMP WITH TIME ZONE": "D",
                "TIME": "T", "TIME WITHOUT TIME ZONE": "T",
                "TIMETZ": "T", "TIME WITH TIME ZONE": "T",
                "INTERVAL": "I",
                "BIT": "V", "VARBIT": "V", "BIT VARYING": "V",
                "INET": "INET", "CIDR": "INET",
                "BOOLEAN": "B", "BOOL": "B",
                "BYTEA": "BYTEA", "UUID": "UUID", "JSON": "JSON", "JSONB": "JSONB",
                "XML": "XML", "MONEY": "MONEY", "OID": "OID",
                "MACADDR": "MACADDR", "MACADDR8": "MACADDR8",
                "POINT": "POINT", "LINE": "LINE", "LSEG": "LSEG", "BOX": "BOX",
                "PATH": "PATH", "POLYGON": "POLYGON", "CIRCLE": "CIRCLE",
                "INT4RANGE": "INT4RANGE", "INT8RANGE": "INT8RANGE", "NUMRANGE": "NUMRANGE",
                "TSRANGE": "TSRANGE", "TSTZRANGE": "TSTZRANGE", "DATERANGE": "DATERANGE",
            }

            cleaned = [_pg_norm_branch_type(t) for t in raw_nonempty]
            no_coll: List[str] = []
            implicit_colls: List[str] = []
            explicit_nonempty: List[str] = []
            for t, exp_c in zip(cleaned, exp_colls_nonempty):
                tp, ct = self._pg_split_type_and_collation(t)
                no_coll.append(tp)
                if exp_c:
                    explicit_nonempty.append(exp_c)
                    implicit_colls.append("")
                elif ct:
                    implicit_colls.append(ct)
                else:
                    # PostgreSQL NAME (and NAME[]) carries intrinsic implicit collation "C".
                    elem_no_br = re.sub(r"(?:\[\])+$", "", tp).strip()
                    if _pg_base_token(elem_no_br) == "NAME":
                        implicit_colls.append(' COLLATE "C"')
                    else:
                        implicit_colls.append("")

            # PostgreSQL collation strength: explicit COLLATE overrides implicit column
            # collations; otherwise a single consistent non-default implicit collation
            # wins over default collation.
            shared_coll = ""
            if explicit_nonempty:
                norm_exp = {_pg_norm_coll_key(c) for c in explicit_nonempty}
                if len(norm_exp) == 1:
                    shared_coll = explicit_nonempty[0]
            else:
                nonempty_imp = [c for c in implicit_colls if c]
                if nonempty_imp:
                    norm_imp = {_pg_norm_coll_key(c) for c in nonempty_imp}
                    if len(norm_imp) == 1:
                        shared_coll = nonempty_imp[0]

            def _attach_coll(res_t: str) -> str:
                if not shared_coll:
                    return res_t
                res_elem = re.sub(r"(?:\[\])+$", "", res_t).strip()
                res_base = _pg_base_token(res_elem)
                # Allow collations on collatable built-ins AND custom collatable domains
                # (whose base token is not a non-collatable built-in).
                is_collatable = self._pg_type_supports_collation(res_t) or (res_base not in pg_builtin_cat)
                if not is_collatable:
                    return res_t
                if res_base == "NAME" and _pg_norm_coll_key(shared_coll) == '"C"':
                    return res_t
                return f"{res_t}{shared_coll}"

            # Recursive array widening across arbitrary bracket depths (`T[]`, `T[][]`, ...):
            # PostgreSQL gives all dimensions of an element type the same 1D array OID.
            arr_matches = [re.match(r"^(.*?)((?:\[\])+)$", t) for t in no_coll]
            if any(m is not None for m in arr_matches) and not all(m is not None for m in arr_matches):
                raise UnsupportedMaterializedViewError(
                    f"Incompatible PostgreSQL set-operation column types (cannot mix array and scalar): {', '.join(raw_nonempty)}"
                )
            if all(m is not None for m in arr_matches):
                elems = [m.group(1).strip() for m in arr_matches if m is not None]
                merged_elem = self._common_storage_type(
                    elems,
                    has_null=has_null,
                    explicit_colls=exp_colls_nonempty,
                    arm_ids=ids_nonempty,
                    arm_tree=arm_tree,
                )
                merged_elem_no_coll, _ = self._pg_split_type_and_collation(merged_elem)
                res_arr = f"{merged_elem_no_coll}[]"
                return _attach_coll(res_arr)

            if len(no_coll) == 1 or all(
                self._pg_canonical_compare_type(t) == self._pg_canonical_compare_type(no_coll[0])
                for t in no_coll
            ):
                base_res = _pg_strip_typmod(no_coll[0]) if has_null else no_coll[0]
                return _attach_coll(base_res)

            pg_num_rank = {
                "SMALLINT": (1, "SMALLINT"),
                "INT2": (1, "SMALLINT"),
                "INTEGER": (2, "INTEGER"),
                "INT": (2, "INTEGER"),
                "INT4": (2, "INTEGER"),
                "BIGINT": (3, "BIGINT"),
                "INT8": (3, "BIGINT"),
                "NUMERIC": (4, "NUMERIC"),
                "DECIMAL": (4, "NUMERIC"),
                "DEC": (4, "NUMERIC"),
                "REAL": (5, "REAL"),
                "FLOAT4": (5, "REAL"),
                "DOUBLE PRECISION": (6, "DOUBLE PRECISION"),
                "FLOAT8": (6, "DOUBLE PRECISION"),
            }
            pg_str_map = {
                "TEXT": "TEXT",
                "VARCHAR": "VARCHAR",
                "CHARACTER VARYING": "VARCHAR",
                "CHAR": "BPCHAR",
                "CHARACTER": "BPCHAR",
                "BPCHAR": "BPCHAR",
                "NCHAR": "BPCHAR",
                "NAME": "NAME",
            }
            bases = [_pg_base_token(t) for t in no_coll]
            cats = [pg_builtin_cat.get(b) for b in bases]
            if len(bases) >= 2 and all(c is not None for c in cats) and len(set(cats)) > 1:
                raise UnsupportedMaterializedViewError(
                    f"Incompatible PostgreSQL set-operation column types: {', '.join(raw_nonempty)}"
                )
            if all(b in pg_num_rank for b in bases):
                top_rank = max(pg_num_rank[b][0] for b in bases)
                return next(name for r, name in pg_num_rank.values() if r == top_rank)
            if "CITEXT" in bases and all(b in pg_str_map or b == "CITEXT" for b in bases):
                # citext only casts implicitly to text, so any other string arm resolves the
                # pair to text (all-citext arms were handled above).
                if any(b != "CITEXT" and b != "TEXT" for b in bases):
                    # Measured natively: citext with varchar/char(n) resolves to the other arm's
                    # varchar/bpchar type (blank padding included), not to text; not modelled.
                    raise UnsupportedMaterializedViewError(
                        "PostgreSQL set operation mixing citext with char(n)/varchar/name arms is not supported "
                        f"({', '.join(raw_nonempty)}); cast the arms to text explicitly."
                    )
                return _attach_coll("TEXT")
            if all(b in pg_str_map for b in bases):
                str_kinds = [pg_str_map[b] for b in bases]
                if str_kinds[0] == "TEXT":
                    res_s = "TEXT"
                elif "NAME" in str_kinds:
                    res_s = "NAME"
                else:
                    res_s = str_kinds[0]
                return _attach_coll(res_s)
            pg_time_rank = {
                "DATE": (1, "DATE"),
                "TIMESTAMP": (2, "TIMESTAMP"),
                "TIMESTAMP WITHOUT TIME ZONE": (2, "TIMESTAMP"),
                "TIMESTAMPTZ": (3, "TIMESTAMPTZ"),
                "TIMESTAMP WITH TIME ZONE": (3, "TIMESTAMPTZ"),
            }
            if all(b in pg_time_rank for b in bases):
                top_t = max(pg_time_rank[b][0] for b in bases)
                return next(name for r, name in pg_time_rank.values() if r == top_t)
            pg_clock_rank = {
                "TIME": (1, "TIME"),
                "TIME WITHOUT TIME ZONE": (1, "TIME"),
                "TIMETZ": (2, "TIMETZ"),
                "TIME WITH TIME ZONE": (2, "TIMETZ"),
            }
            if all(b in pg_clock_rank for b in bases):
                top_c = max(pg_clock_rank[b][0] for b in bases)
                return next(name for r, name in pg_clock_rank.values() if r == top_c)
            if all(b == "INTERVAL" for b in bases):
                return "INTERVAL"
            if all(b in ("BIT", "VARBIT", "BIT VARYING") for b in bases):
                # Verified natively on PostgreSQL 18: BIT(n) + BIT(m) and BIT(n) + VARBIT
                # resolve to unbounded fixed-length bit (`pg_catalog."bit"`, OID 1560, mod -1),
                # while VARBIT + BIT(n) resolves to `BIT VARYING` (OID 1562, mod -1).
                return "BIT VARYING" if bases[0] in ("VARBIT", "BIT VARYING") else 'pg_catalog."bit"'
            if all(b in ("INET", "CIDR") for b in bases):
                return "INET"
            if all(b == bases[0] for b in bases):
                return _attach_coll(_pg_strip_typmod(no_coll[0]))
            return _attach_coll(no_coll[0])

        if self.dialect == Dialect.MYSQL:
            if len(raw_nonempty) == 1:
                return self._normalize_dialect_type(raw_nonempty[0])
            if all(t.upper() == raw_nonempty[0].upper() for t in raw_nonempty):
                return self._normalize_dialect_type(raw_nonempty[0])

            # Keep raw TEXT/TINYTEXT/... distinct from VARCHAR(191) while stripping
            # charset/collation and promoting ZEROFILL -> UNSIGNED (MySQL semantics).
            stripped: List[str] = []
            for t in raw_nonempty:
                s = re.sub(r"\s+(?:COLLATE|CHARACTER\s+SET|CHARSET)\s+\S+", "", t.upper())
                if re.search(r"\bZEROFILL\b", s):
                    s = re.sub(r"\s*\bZEROFILL\b", "", s).strip()
                    if "UNSIGNED" not in s:
                        s = f"{s} UNSIGNED"
                stripped.append(re.sub(r"\s+", " ", s).strip())

            # Integer, DECIMAL, and floating-point numeric widening.
            int_specs: Dict[str, Tuple[int, bool, int]] = {
                # base_type: (width_rank, is_unsigned, max_decimal_digits)
                "BOOL": (1, False, 3),
                "BOOLEAN": (1, False, 3),
                "TINYINT": (1, False, 3),
                "TINYINT UNSIGNED": (1, True, 3),
                "SMALLINT": (2, False, 5),
                "SMALLINT UNSIGNED": (2, True, 5),
                "MEDIUMINT": (3, False, 7),
                "MEDIUMINT UNSIGNED": (3, True, 8),
                "INT": (4, False, 10),
                "INTEGER": (4, False, 10),
                "INT UNSIGNED": (4, True, 10),
                "INTEGER UNSIGNED": (4, True, 10),
                "BIGINT": (5, False, 19),
                "BIGINT UNSIGNED": (5, True, 20),
            }
            signed_by_rank = {1: "TINYINT", 2: "SMALLINT", 3: "MEDIUMINT", 4: "INT", 5: "BIGINT"}
            unsigned_by_rank = {
                1: "TINYINT UNSIGNED",
                2: "SMALLINT UNSIGNED",
                3: "MEDIUMINT UNSIGNED",
                4: "INT UNSIGNED",
                5: "BIGINT UNSIGNED",
            }

            def _mysql_num_kind(s: str) -> Optional[Tuple[str, Any]]:
                no_w = re.sub(r"\(\s*\d+\s*\)", "", s).strip()
                no_w = re.sub(r"\s+", " ", no_w)
                if no_w in int_specs:
                    return ("int", int_specs[no_w])
                m_dec = re.match(r"^(?:DECIMAL|NUMERIC|DEC|FIXED)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?(?:\s+UNSIGNED)?$", s)
                if m_dec:
                    p = int(m_dec.group(1)) if m_dec.group(1) else 10
                    sc = int(m_dec.group(2)) if m_dec.group(2) else 0
                    return ("dec", (p, sc))
                if re.match(r"^(?:FLOAT)(?:\s*\([^)]*\))?(?:\s+UNSIGNED)?$", s):
                    return ("float", None)
                if re.match(r"^(?:DOUBLE|DOUBLE\s+PRECISION|REAL)(?:\s*\([^)]*\))?(?:\s+UNSIGNED)?$", s):
                    return ("double", None)
                return None

            def _mysql_str_info(s: str) -> Optional[Tuple[str, int]]:
                m_c = re.match(r"^(?:N?CHAR|CHARACTER|N?VARCHAR|CHARACTER\s+VARYING)\s*\(\s*(\d+)\s*\)$", s)
                if m_c:
                    is_fixed = s.startswith(("CHAR(", "CHAR ", "NCHAR(", "NCHAR ", "CHARACTER(", "CHARACTER ")) and "VARYING" not in s
                    return ("char" if is_fixed else "varchar", int(m_c.group(1)))
                if s in ("CHAR", "CHARACTER", "NCHAR"):
                    return ("char", 1)
                if s in ("VARCHAR", "NVARCHAR", "CHARACTER VARYING"):
                    return ("varchar", 191)
                if s in ("TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT"):
                    rank_map = {"TINYTEXT": 1, "TEXT": 2, "MEDIUMTEXT": 3, "LONGTEXT": 4}
                    return ("text", rank_map[s])
                if s.startswith(("ENUM(", "SET(")):
                    return ("varchar", 255)
                return None

            num_kinds = [_mysql_num_kind(s) for s in stripped]
            if all(k is not None for k in num_kinds):
                kinds = [k for k in num_kinds if k is not None]
                tag_set = {k[0] for k in kinds}
                if "double" in tag_set:
                    return "DOUBLE"
                if "float" in tag_set:
                    # Mixing FLOAT with BIGINT or DECIMAL widens to DOUBLE in MySQL/MariaDB.
                    if "dec" in tag_set or any(k[0] == "int" and k[1][0] >= 4 for k in kinds):
                        return "DOUBLE"
                    return "FLOAT"
                if tag_set == {"int"}:
                    s_ranks = [k[1][0] for k in kinds if not k[1][1]]
                    u_ranks = [k[1][0] for k in kinds if k[1][1]]
                    if not u_ranks:
                        return signed_by_rank[max(s_ranks)]
                    if not s_ranks:
                        return unsigned_by_rank[max(u_ranks)]
                    max_u = max(u_ranks)
                    max_s = max(s_ranks)
                    if max_u >= 5:
                        return "DECIMAL(20, 0)"
                    return signed_by_rank[max(max_s, max_u + 1)]
                # Exact mix of integers and/or DECIMAL(p, s)
                max_int_digits = 0
                max_scale = 0
                for tag, info in kinds:
                    if tag == "int":
                        max_int_digits = max(max_int_digits, info[2])
                    else:
                        p, sc = info
                        max_int_digits = max(max_int_digits, max(0, p - sc))
                        max_scale = max(max_scale, sc)
                tot_p = min(65, max(1, max_int_digits + max_scale))
                return f"DECIMAL({tot_p}, {max_scale})"

            # BIT(n) widening
            bit_matches = [re.match(r"^BIT(?:\s*\(\s*(\d+)\s*\))?$", s) for s in stripped]
            if all(m is not None for m in bit_matches):
                max_bits = max(int(m.group(1)) if (m is not None and m.group(1)) else 1 for m in bit_matches)
                return f"BIT({max_bits})"

            # Binary / BLOB widening
            def _mysql_bin_info(s: str) -> Optional[Tuple[str, int]]:
                m_b = re.match(r"^(BINARY|VARBINARY)\s*\(\s*(\d+)\s*\)$", s)
                if m_b:
                    return (m_b.group(1).lower(), int(m_b.group(2)))
                if s in ("TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB"):
                    b_rank = {"TINYBLOB": 1, "BLOB": 2, "MEDIUMBLOB": 3, "LONGBLOB": 4}
                    return ("blob", b_rank[s])
                return None

            bin_infos = [_mysql_bin_info(s) for s in stripped]
            if all(bi is not None for bi in bin_infos):
                b_list = [bi for bi in bin_infos if bi is not None]
                if any(tag == "blob" for tag, _ in b_list):
                    max_var = max((n for tag, n in b_list if tag != "blob"), default=0)
                    top_blob = max((lvl for tag, lvl in b_list if tag == "blob"), default=2)
                    if max_var > 255 and top_blob < 2:
                        top_blob = 2
                    return {1: "TINYBLOB", 2: "BLOB", 3: "MEDIUMBLOB", 4: "LONGBLOB"}[top_blob]
                max_len = max(n for _, n in b_list)
                if all(tag == "binary" for tag, _ in b_list) and len({n for _, n in b_list}) == 1:
                    return f"BINARY({max_len})"
                return f"VARBINARY({max_len})"

            # String widening (CHAR/VARCHAR/TEXT) and MySQL numeric + string widening
            str_infos = [_mysql_str_info(s) for s in stripped]
            if all(si is not None or nk is not None for si, nk in zip(str_infos, num_kinds)) and any(si is not None for si in str_infos):
                s_list = [si for si in str_infos if si is not None]
                has_num_mix = any(si is None for si in str_infos)
                if any(tag == "text" for tag, _ in s_list):
                    # TINYTEXT max is 255 bytes (63 utf8mb4 chars); promote to TEXT if any VARCHAR exceeds 63.
                    max_vc = max((n for tag, n in s_list if tag != "text"), default=0)
                    top_text = max((lvl for tag, lvl in s_list if tag == "text"), default=2)
                    if max_vc > 63 and top_text < 2:
                        top_text = 2
                    return {1: "TINYTEXT", 2: "TEXT", 3: "MEDIUMTEXT", 4: "LONGTEXT"}[top_text]
                max_len = max(n for _, n in s_list)
                if has_num_mix:
                    return f"VARCHAR({max(max_len, 24)})"
                if all(tag == "char" for tag, _ in s_list) and len({n for _, n in s_list}) == 1:
                    return f"CHAR({max_len})"
                return f"VARCHAR({max_len})"

            # Temporal widening preserving maximum fractional-seconds precision (fsp)
            def _fsp(s: str) -> int:
                m_f = re.search(r"\(\s*(\d+)\s*\)", s)
                return int(m_f.group(1)) if m_f else 0

            base_temps = [re.sub(r"\s*\([^)]*\)\s*$", "", s).strip() for s in stripped]
            if all(bt == "TIMESTAMP" for bt in base_temps):
                max_fsp = max(_fsp(s) for s in stripped)
                return f"TIMESTAMP({max_fsp})" if max_fsp > 0 else "TIMESTAMP"
            if all(bt == "TIME" for bt in base_temps):
                max_fsp = max(_fsp(s) for s in stripped)
                return f"TIME({max_fsp})" if max_fsp > 0 else "TIME"
            if all(bt == "DATE" for bt in base_temps):
                return "DATE"
            if all(bt in ("DATE", "TIME", "DATETIME", "TIMESTAMP") for bt in base_temps):
                max_fsp = max(_fsp(s) for s in stripped)
                return f"DATETIME({max_fsp})" if max_fsp > 0 else "DATETIME"
            if any(bt in ("DATE", "TIME", "DATETIME", "TIMESTAMP") for bt in base_temps):
                # Mixed temporal + string/numeric widens to VARCHAR/TEXT.
                s_present = [si for si in str_infos if si is not None]
                if any(tag == "text" for tag, _ in s_present):
                    top_text = max((lvl for tag, lvl in s_present if tag == "text"), default=2)
                    if top_text < 3:
                        top_text += 1
                    return {1: "TINYTEXT", 2: "TEXT", 3: "MEDIUMTEXT", 4: "LONGTEXT"}[top_text]
                max_len = max((n for _, n in s_present), default=255)
                return f"VARCHAR({max(max_len, 255)})"

            return self._normalize_dialect_type(raw_nonempty[0])

        return self._normalize_dialect_type(raw_nonempty[0])

    def _union_all_common_ctx(self, branch_specs: Sequence[ViewSpec], arm_tree: Any = None) -> Any:
        """Build a compilation context whose `primary_schema` holds the widened
        common column types across all `UNION ALL` branches (positional alignment).

        ``arm_tree`` is the set-operation tree over ``branch_specs`` indices (see
        ``_set_operation_arm_tree``); without it the branches form one flat chain."""
        if not branch_specs:
            return self
        first_b = branch_specs[0]
        branch_ctxs = [
            self.with_ir(
                primary_schema=self._schemas_lower.get(bs.base_table.lower()),
                view=bs,
            )
            for bs in branch_specs
        ]
        merged_cols: Dict[str, ColumnDef] = {}
        for col_i, fb_it in enumerate(first_b.select_items):
            col_b_types: List[str] = []
            col_b_exp_colls: List[Optional[str]] = []
            col_b_ids: List[int] = []
            has_null = False
            has_str_lit = False
            has_unmodelled_arm = False
            has_modelled_arm = False
            unmodelled_exprs: List[str] = []
            all_not_null = True
            any_nondet_coll = False
            for b_idx, (b_ctx, bs) in enumerate(zip(branch_ctxs, branch_specs)):
                if col_i >= len(bs.select_items):
                    all_not_null = False
                    continue
                bi_item = bs.select_items[col_i]
                if self.dialect == Dialect.POSTGRES and b_ctx._pg_expr_has_nondet_collation(bi_item.raw_expr):
                    any_nondet_coll = True
                if _is_untyped_null_expr(bi_item.raw_expr, dialect=self.dialect):
                    has_null = True
                    all_not_null = False
                    continue
                exp_c = (
                    b_ctx._infer_pg_explicit_expr_collation(bi_item.raw_expr)
                    if self.dialect == Dialect.POSTGRES
                    else None
                )
                ts_b = self._schemas_lower.get(bs.base_table.lower())
                c_b: Optional[ColumnDef] = None
                # An arm that reads through a CTE or derived table names that relation's OUTPUT
                # columns, which may shadow a same-named base-table column of another type
                # (`WITH u AS (SELECT d AS i2 FROM a) ... SELECT i2 FROM u`): never take the
                # type from the base table there, resolve through the relation's scope instead.
                if (
                    ts_b is not None
                    and bi_item.source_col
                    and not (bs.has_cte or bs.has_subquery_in_from)
                    and _is_simple_column_expr(bi_item.raw_expr.strip(), dialect=self.dialect)
                ):
                    src_low = _unquote_ident(bi_item.source_col, dialect=self.dialect).lower()
                    c_b = next((c for k, c in ts_b.columns.items() if k.lower() == src_low), None)
                if c_b is not None:
                    has_modelled_arm = True
                    col_b_types.append(c_b.data_type)
                    col_b_exp_colls.append(exp_c)
                    col_b_ids.append(b_idx)
                    if not c_b.not_null:
                        all_not_null = False
                    continue
                all_not_null = False
                if self.dialect == Dialect.POSTGRES:
                    try:
                        lit_ast = parse_sql_ast(_unwrap_outer_parens(bi_item.raw_expr, dialect=self.dialect), dialect=self.dialect)
                        if isinstance(lit_ast, sqlglot_exp.Literal) and lit_ast.args.get("is_string"):
                            has_str_lit = True
                            continue
                    except sqlglot.errors.SqlglotError:
                        pass
                    # If a bare column reference is missing from offline test schemas,
                    # do not treat the fallback "TEXT" as a resolved string type.
                    if _is_simple_column_expr(bi_item.raw_expr.strip(), dialect=self.dialect):
                        if (
                            b_ctx._lookup_col_def(bi_item.raw_expr) is None
                            and b_ctx._infer_cte_or_subquery_col_type(bi_item.raw_expr) is None
                        ):
                            continue
                arm_t = b_ctx._infer_expr_storage_type_or_none(bi_item)
                if self.dialect == Dialect.POSTGRES and self._is_pg_pseudotype(arm_t):
                    assert arm_t is not None
                    raise UnsupportedMaterializedViewError(
                        f"PostgreSQL materialized view column {fb_it.alias!r} ({bi_item.raw_expr!r}) has pseudo-type "
                        f"{arm_t.lower()}; PostgreSQL does not allow pseudo-type columns in tables or views. "
                        f"Cast the expression to a named composite type (for example CAST(... AS my_type)) "
                        f"or to TEXT."
                    )
                if arm_t is None and self._pg_explicit_cast_target(bi_item.raw_expr) is not None:
                    # `expr::some_type` has exactly the cast's target type, modelled or not.
                    has_modelled_arm = True
                    arm_t = self._pg_explicit_cast_target(bi_item.raw_expr) or "TEXT"
                elif arm_t is None:
                    has_unmodelled_arm = True
                    unmodelled_exprs.append(bi_item.raw_expr.strip())
                    arm_t = "VARCHAR(255)" if self.dialect == Dialect.MYSQL else "TEXT"
                else:
                    has_modelled_arm = True
                col_b_types.append(arm_t)
                col_b_exp_colls.append(exp_c)
                col_b_ids.append(b_idx)
            if self.dialect == Dialect.POSTGRES and has_unmodelled_arm and not has_modelled_arm:
                raise UnsupportedMaterializedViewError(
                    "A PostgreSQL set-operation column whose arms all have result types the compiler does not model "
                    f"(for example a jsonb/bytea/interval-valued expression; column {fb_it.alias!r}) cannot be typed "
                    "without asking the server; cast the arms to an explicit type."
                )
            if not col_b_types and has_str_lit:
                col_b_types.append("TEXT")
                col_b_exp_colls.append(None)
                col_b_ids.append(0)
            if self.dialect == Dialect.SQLITE:
                common_dt = "BLOB"
            elif col_b_types:
                try:
                    common_dt = self._common_storage_type(
                        col_b_types,
                        has_null=has_null or (self.dialect == Dialect.POSTGRES and has_str_lit),
                        explicit_colls=col_b_exp_colls if self.dialect == Dialect.POSTGRES else None,
                        arm_ids=col_b_ids,
                        arm_tree=arm_tree,
                    )
                except UnsupportedMaterializedViewError as exc:
                    if not unmodelled_exprs:
                        raise
                    # The type list names a guessed type for the unmodelled arm(s): say so.
                    raise UnsupportedMaterializedViewError(
                        f"{exc} (the result type of {', '.join(unmodelled_exprs)} could not be inferred and was "
                        "assumed to be text; cast the arm(s) to an explicit type)"
                    ) from exc
            else:
                common_dt = "VARCHAR(255)" if self.dialect == Dialect.MYSQL else "TEXT"
            col_is_nondet = any_nondet_coll
            if self.dialect == Dialect.POSTGRES and any(col_b_exp_colls):
                # Explicit COLLATE on any arm overrides implicit arm collations
                # in PostgreSQL; derive nondeterminism from the resolved common_dt.
                base_common, coll_common = self._pg_split_type_and_collation(common_dt)
                if coll_common:
                    col_is_nondet = self._pg_collation_name_is_nondet(coll_common)
                else:
                    col_is_nondet = self._pg_type_name_is_nondet(base_common)
            merged_cols[fb_it.alias] = ColumnDef(
                name=fb_it.alias,
                data_type=common_dt,
                not_null=all_not_null,
                nondeterministic_collation=col_is_nondet,
            )
        merged_schema = TableSchema(
            name=self.view.base_table or "__mv_union_all",
            columns=merged_cols,
        )
        return self.with_ir(primary_schema=merged_schema)

    def _is_case_over_int_literals(self, expr: str) -> bool:
        try:
            root = parse_sql_ast(_unwrap_outer_parens(expr, dialect=self.dialect), dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return False
        if not isinstance(root, sqlglot_exp.Case):
            return False
        values = [b.args.get("true") for b in (root.args.get("ifs") or ())] + [root.args.get("default")]

        def small_int(v: Any) -> bool:
            if isinstance(v, sqlglot_exp.Neg):
                v = v.this
            return (
                isinstance(v, sqlglot_exp.Literal)
                and not v.args.get("is_string")
                and re.fullmatch(r"\d+", str(v.this)) is not None
                and int(str(v.this)) < 2 ** 31
            )

        return all(small_int(v) for v in values if v is not None)

    def _window_aggregate_storage_type(self, expr: str) -> Optional[str]:
        """Storage type of `<aggregate>(...) OVER (...)`: the aggregate's own result type.

        An aggregate used as a window function returns the same type as the
        plain aggregate (SUM(int) is BIGINT/NUMERIC/DECIMAL, VAR_SAMP(int) is
        NUMERIC on PostgreSQL, MIN/MAX keep the argument type), so the
        verified aggregate inference is reused. Ranking/offset window
        functions are not aggregates and return None.
        """
        try:
            node = parse_sql_ast(_unwrap_outer_parens(expr, dialect=self.dialect), dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        if not isinstance(node, sqlglot_exp.Window) or node.this is None:
            return None
        inner_node: Optional[sqlglot_exp.Expr] = node.this
        while isinstance(inner_node, sqlglot_exp.Expr):
            if isinstance(
                inner_node,
                (sqlglot_exp.Filter, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls),
            ) and isinstance(inner_node.this, sqlglot_exp.Expr):
                inner_node = inner_node.this
                continue
            unwrapped_win = _unwrap_pg_catalog_agg_node(inner_node, self.dialect)
            if unwrapped_win is not None and unwrapped_win is not inner_node:
                inner_node = unwrapped_win
                continue
            break
        inner_sql = node.this.sql(_sqlglot_dialect(self.dialect))
        agg_item = _parse_single_agg_expr(inner_sql, "__w", dialect=self.dialect)
        if agg_item is None or agg_item.agg_func is None:
            if self.dialect == Dialect.POSTGRES and isinstance(inner_node, sqlglot_exp.Expr):
                return self._aggregate_call_storage_type(inner_node)
            return None
        result_raw = self._infer_expr_storage_type_or_none(agg_item)
        if result_raw is not None and self.dialect == Dialect.POSTGRES and self._is_pg_pseudotype(result_raw):
            return result_raw
        result = result_raw if result_raw is not None else ("VARCHAR(255)" if self.dialect == Dialect.MYSQL else "TEXT")
        if agg_item.agg_func in (AggFunc.MIN, AggFunc.MAX) and self.dialect == Dialect.MYSQL and result:
            string_type = self._mysql_window_minmax_string_type(result)
            if string_type is not None:
                return string_type
        if (
            agg_item.agg_func in (AggFunc.MIN, AggFunc.MAX)
            and not (self.raw_view.has_cte or self.raw_view.has_subquery_in_from)
        ):
            # Window MIN/MAX: MySQL widens integer types (see
            # _mysql_widened_minmax_type). Through a CTE/derived table the
            # MIN/MAX type is already BIGINT (_mysql_derived_minmax_type).
            return self._mysql_widened_minmax_type(result)
        return result

    def _infer_expr_storage_type(self, item: SelectItem) -> str:
        inferred = self._infer_expr_storage_type_or_none(item)
        if inferred is None or (self.dialect == Dialect.POSTGRES and self._is_pg_pseudotype(inferred)):
            return "VARCHAR(255)" if self.dialect == Dialect.MYSQL else self._pg_with_expr_collation(item, "TEXT")
        return inferred

    def _pg_with_expr_collation(self, item: SelectItem, storage_t: str) -> str:
        """PostgreSQL: declare a non-aggregate column of a collatable type with the
        collation its expression derives (``(x).s COLLATE ci``, ``CAST(c AS
        TEXT)`` of a ``ci`` column), so the stored copy compares (and, as a key,
        groups) like the live view's value."""
        if self.dialect != Dialect.POSTGRES or item.is_aggregate or not self._pg_type_supports_collation(storage_t):
            return storage_t
        if self._pg_split_type_and_collation(storage_t)[1]:
            return storage_t
        coll = self._infer_pg_expr_collation(item.raw_expr)
        return f"{storage_t}{coll}" if coll else storage_t

    def _pg_explicit_cast_target(self, raw_expr: str) -> Optional[str]:
        """The target type of a PostgreSQL expression that is an explicit cast (`x::t`, `CAST(x AS t)`)."""
        if self.dialect != Dialect.POSTGRES:
            return None
        try:
            node = parse_sql_ast(raw_expr.strip(), dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        while isinstance(node, sqlglot_exp.Paren) and node.this is not None:
            node = node.this
        if isinstance(node, sqlglot_exp.Cast) and node.args.get("to") is not None:
            return node.args["to"].sql(_sqlglot_dialect(self.dialect))
        return None

    def _infer_expr_storage_type_or_none(self, item: SelectItem) -> Optional[str]:
        """Like ``_infer_expr_storage_type`` but ``None`` where the expression's type is not
        modelled at all (the plain-string guess would be a guess)."""
        inferred = self._infer_expr_storage_type_or_none_base(item)
        if inferred is None or self._bound_output_type(item.alias) is not None:
            # A bound type already carries the result's collation: inferring
            # it again from the SQL text cannot add to it.
            return inferred
        return self._pg_with_expr_collation(item, inferred)

    def _infer_expr_storage_type_or_none_base(self, item: SelectItem) -> Optional[str]:
        routed_type = self._exact_routing_storage_type(item)
        if routed_type is not None:
            return routed_type
        if not item.is_aggregate:
            if self.view.has_cte or self.view.has_subquery_in_from:
                outer_cte_t = self._infer_cte_or_subquery_col_type(item.raw_expr, _outer_only=True)
                if outer_cte_t:
                    return outer_cte_t
            c_def = self._lookup_col_def(item.raw_expr)
            if c_def:
                return self._normalize_dialect_type(c_def.data_type)
            cte_t = self._infer_cte_or_subquery_col_type(item.raw_expr)
            if cte_t:
                return cte_t
            window_t = self._window_aggregate_storage_type(item.raw_expr)
            if window_t is not None:
                return window_t
            mysql_group_key_type = self._mysql_group_key_narrow_integer_type(item.raw_expr)
            if mysql_group_key_type is not None:
                return mysql_group_key_type
            if (
                self.dialect == Dialect.MYSQL
                and self.subdialect != EngineSubdialect.MARIADB
                and self.view.group_by_cols
                and self._is_case_over_int_literals(item.raw_expr)
            ):
                # MySQL sends a CASE over small integer literals as BIGINT when
                # projected directly but as INT once grouped through a
                # temporary table (both checked natively).
                return "INT"
            # Remove only balanced outer parentheses before applying the simple
            # expression-type heuristics below. CASE expressions emitted by the
            # AST generators are parenthesized, and leaving those wrappers in
            # place incorrectly falls through to TEXT affinity on SQLite.
            raw_expr = item.raw_expr.strip()
            while raw_expr.startswith("(") and raw_expr.endswith(")"):
                try:
                    tokens = _tokenize_sql(
                        raw_expr, read=_sqlglot_dialect(self.dialect)
                    )
                except sqlglot.errors.SqlglotError:
                    break
                if not tokens or tokens[0].text != "(" or tokens[-1].text != ")":
                    break
                depth = 0
                closes_before_end = False
                has_top_level_comma = False
                for token_idx, token in enumerate(tokens):
                    if token.text == "(":
                        depth += 1
                    elif token.text == ")":
                        depth -= 1
                        if depth == 0 and token_idx != len(tokens) - 1:
                            closes_before_end = True
                            break
                    elif depth == 1 and token.token_type == SQLGlotTokenType.COMMA:
                        has_top_level_comma = True
                if closes_before_end or depth != 0 or has_top_level_comma:
                    break
                raw_expr = raw_expr[tokens[0].end + 1:tokens[-1].start].strip()
            raw_u = raw_expr.upper()
            ast_inferred = self._infer_ast_expr_storage_type(raw_expr)
            if ast_inferred is not None:
                if self.dialect == Dialect.POSTGRES and self._pg_type_supports_collation(ast_inferred):
                    inferred_coll = self._infer_pg_expr_collation(raw_expr)
                    if inferred_coll:
                        base_no_coll = split_trailing_collate(ast_inferred, Dialect.POSTGRES)[0]
                        return f"{base_no_coll}{inferred_coll}"
                return ast_inferred
            m_coal = re.match(
                r'^(?:COALESCE|IFNULL)\s*\(\s*([A-Za-z0-9_."`\[\]]+)\s*,',
                item.raw_expr.strip(),
                re.IGNORECASE,
            )
            if m_coal:
                c_inner = self._lookup_col_def(m_coal.group(1))
                if c_inner:
                    return self._normalize_dialect_type(c_inner.data_type)
            m_win_col = re.match(
                r'^(?:LAG|LEAD|FIRST_VALUE|LAST_VALUE|NTH_VALUE)\s*\(\s*([A-Za-z0-9_."`\[\]]+)',
                item.raw_expr.strip(),
                re.IGNORECASE,
            )
            if m_win_col:
                c_win = self._lookup_col_def(m_win_col.group(1))
                if c_win:
                    return self._normalize_dialect_type(c_win.data_type)
            if raw_u.startswith("CASE ") and self.dialect == Dialect.POSTGRES:
                native_case_type = self._postgres_case_result_storage_type(raw_expr)
                if native_case_type is not None:
                    return native_case_type
            if raw_u.startswith("CASE ") and not re.search(r"\b(?:THEN|ELSE)\s*'", raw_u):
                num_branches = re.findall(r"\b(?:THEN|ELSE)\s+(-?\d+(?:\.\d+)?)\b", raw_u)
                if num_branches:
                    return self._float_type() if any("." in nb for nb in num_branches) else self._int_type()
            if re.match(r"^(?:ROW_NUMBER|RANK|DENSE_RANK|NTILE|COUNT|LENGTH|CHAR_LENGTH|INSTR)\s*\(", raw_u):
                return self._int_type()
            if re.match(r"^(?:PERCENT_RANK|CUME_DIST|AVG|SUM|TOTAL|ROUND|ABS)\s*\(", raw_u):
                return self._float_type()
            if raw_u.startswith("(") and "SELECT" in raw_u:
                if "COUNT(" in raw_u:
                    return self._int_type()
                if any(fn in raw_u for fn in ("SUM(", "AVG(", "TOTAL(", "MIN(", "MAX(")):
                    return self._float_type()
            if self.dialect == Dialect.POSTGRES and any(
                (c_ref := self._lookup_col_def(m_ref.group(1))) is not None
                and re.match(r"(?:INTERVAL|DATE|TIME)", c_ref.data_type.strip().upper())
                for m_ref in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_.]*)\b", item.raw_expr)
            ):
                # Arithmetic over interval/date/time operands has a type the heuristics below
                # (integer/float arithmetic) do not model.
                return None
            if "%" in raw_u:
                return self._int_type()
            if any(op in raw_u for op in ("*", "/", "+", "-")):
                if "/" not in raw_u and not re.search(r"\d+\.\d+", raw_u):
                    cols_found = [
                        self._lookup_col_def(m_id.group(1))
                        for m_id in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_.]*)\b", item.raw_expr)
                    ]
                    valid_cols = [c for c in cols_found if c is not None]
                    if valid_cols and all("INT" in c.data_type.upper() for c in valid_cols):
                        return self._int_type()
                return self._float_type()
            return None
        if item.agg_func is None and item.raw_expr and self.dialect == Dialect.SQLITE:
            # A compound aggregate expression's SQLite storage class is chosen
            # per value at run time (COALESCE(SUM(int), 0) is INTEGER, with a
            # REAL input it is REAL); a column without affinity keeps it.
            return "BLOB"
        if item.agg_func is None and item.raw_expr and self.dialect in (Dialect.POSTGRES, Dialect.MYSQL):
            # A compound expression over aggregates (COALESCE(SUM(x), 0),
            # 1.0 * SUM(x), ...): type it from its AST, aggregates included.
            # (Validated natively on PostgreSQL; MySQL/SQLite keep the
            # previous inference until their native result types are modelled.)
            unwrapped_raw = _unwrap_outer_parens(item.raw_expr, dialect=self.dialect)
            compound_t = self._infer_ast_expr_storage_type(unwrapped_raw)
            if compound_t is not None:
                if self.dialect == Dialect.POSTGRES and self._pg_type_supports_collation(compound_t):
                    comp_coll = self._infer_pg_expr_collation(unwrapped_raw)
                    if comp_coll:
                        base_no_coll = split_trailing_collate(compound_t, Dialect.POSTGRES)[0]
                        return f"{base_no_coll}{comp_coll}"
                return compound_t
            if self.dialect == Dialect.POSTGRES:
                try:
                    comp_ast = parse_sql_ast(unwrapped_raw, dialect=self.dialect)
                except sqlglot.errors.SqlglotError:
                    comp_ast = None
                has_array_agg_call = comp_ast is not None and (
                    comp_ast.find(sqlglot_exp.ArrayAgg) is not None
                    or any(
                        isinstance(a, sqlglot_exp.Anonymous) and a.name.upper() == "ARRAY_AGG"
                        for a in comp_ast.find_all(sqlglot_exp.Anonymous)
                    )
                )
                if has_array_agg_call:
                    raise UnsupportedMaterializedViewError(
                        f"Cannot determine the native result type of {item.raw_expr!r} (column {item.alias!r}) "
                        f"on postgres; storing it with a guessed type would change the view's "
                        f"result. Wrap the expression in an explicit CAST(... AS <type>)."
                    )
        if item.agg_func in (
            AggFunc.BIT_AND,
            AggFunc.BIT_OR,
            AggFunc.BIT_XOR,
        ):
            if self.dialect == Dialect.POSTGRES and item.arg_expr:
                # PostgreSQL's bit aggregates return their argument's integer
                # type (bit_and(int4) is int4).
                c_def = self._lookup_col_def(item.arg_expr)
                arg_t = (
                    c_def.data_type if c_def else (self._infer_ast_expr_storage_type(item.arg_expr) or "")
                ).strip().upper()
                if arg_t in ("SMALLINT", "INT2", "SMALLSERIAL", "SERIAL2"):
                    return "SMALLINT"
                if arg_t in ("INTEGER", "INT", "INT4", "SERIAL", "SERIAL4"):
                    return "INTEGER"
                if arg_t == "BIT" or re.match(r"^BIT\s*\(\s*\d+\s*\)$", arg_t):
                    return arg_t
                if arg_t in ("VARBIT", "BIT VARYING") or re.match(r"^(?:VARBIT|BIT\s+VARYING)\s*\(\s*\d+\s*\)$", arg_t):
                    return "BIT VARYING"
            return "BIGINT UNSIGNED" if self.dialect == Dialect.MYSQL else self._int_type()
        if item.agg_func in (
            AggFunc.COUNT_STAR,
            AggFunc.COUNT_COL,
        ):
            return self._int_type()
        if item.agg_func in (AggFunc.BOOL_AND, AggFunc.BOOL_OR):
            return "BOOLEAN" if self.dialect == Dialect.POSTGRES else "INTEGER"
        if item.agg_func == AggFunc.AVG:
            return self._avg_result_storage_type(item)
        if item.agg_func == AggFunc.TOTAL:
            return self._float_type()
        if item.agg_func in (
            AggFunc.VAR_POP,
            AggFunc.VAR_SAMP,
            AggFunc.STDDEV_POP,
            AggFunc.STDDEV_SAMP,
        ):
            return self._statistical_result_storage_type(item)
        if item.agg_func == AggFunc.ARRAY_AGG and self.dialect == Dialect.POSTGRES:
            try:
                arr_node: Optional[sqlglot_exp.Expr] = parse_sql_ast(item.raw_expr, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                arr_node = None
            if arr_node is not None:
                while isinstance(arr_node, (sqlglot_exp.Paren, sqlglot_exp.Filter)) and arr_node.this is not None:
                    arr_node = arr_node.this
                if (
                    isinstance(arr_node, sqlglot_exp.Column)
                    and not isinstance(arr_node.this, sqlglot_exp.Identifier)
                    and isinstance(arr_node.this, sqlglot_exp.Expr)
                    and (arr_node.table or "").lower() == "pg_catalog"
                ):
                    arr_node = arr_node.this
                    while isinstance(arr_node, (sqlglot_exp.Paren, sqlglot_exp.Filter)) and arr_node.this is not None:
                        arr_node = arr_node.this
                if (
                    isinstance(arr_node, sqlglot_exp.Dot)
                    and isinstance(arr_node.this, (sqlglot_exp.Identifier, sqlglot_exp.Column))
                    and arr_node.this.name.lower() == "pg_catalog"
                    and isinstance(arr_node.expression, sqlglot_exp.Expr)
                ):
                    arr_node = arr_node.expression
                if isinstance(arr_node, sqlglot_exp.Expr):
                    arr_t = self._aggregate_call_storage_type(arr_node)
                    if arr_t is not None:
                        return arr_t
            raise UnsupportedMaterializedViewError(
                f"Cannot determine the native result type of {item.raw_expr!r} (column {item.alias!r}) "
                f"on postgres; storing it with a guessed type would change the view's "
                f"result. Wrap the expression in an explicit CAST(... AS <type>)."
            )
        if item.agg_func in (
            AggFunc.GROUP_CONCAT,
            AggFunc.STRING_AGG,
            AggFunc.JSON_GROUP_ARRAY,
            AggFunc.JSON_GROUP_OBJECT,
            AggFunc.ARRAY_AGG,
        ):
            return "TEXT"
        if item.agg_func == AggFunc.SUM:
            return self._sum_result_storage_type(item)
        if item.agg_func in (AggFunc.MIN, AggFunc.MAX) and item.arg_expr:
            if self.dialect == Dialect.SQLITE:
                # SQLite MIN/MAX return the winning value with its exact
                # runtime storage class; declaring any non-BLOB affinity would
                # coerce values (e.g. REAL 4000.0 -> INTEGER 4000 or REAL -> TEXT).
                return "BLOB"
            c_def = self._lookup_col_def(item.arg_expr)
            if c_def:
                return self._minmax_result_type(self._normalize_dialect_type(c_def.data_type), item.arg_expr)
            arg_item = SelectItem(raw_expr=item.arg_expr, alias=item.alias, is_aggregate=False)
            arg_or_none = self._infer_expr_storage_type_or_none(arg_item)
            if self.dialect == Dialect.POSTGRES and self._is_pg_pseudotype(arg_or_none):
                return arg_or_none
            arg_inferred = arg_or_none if arg_or_none is not None else self._infer_expr_storage_type(arg_item)
            if (
                self.dialect == Dialect.MYSQL
                and arg_inferred
                and re.fullmatch(r"(?:TINYINT|SMALLINT|MEDIUMINT|INT|INTEGER|BIGINT)", arg_inferred.strip().upper())
                and not re.fullmatch(r"(?:`?\w+`?\.)?`?\w+`?", item.arg_expr.strip())
            ):
                # MySQL/MariaDB MIN/MAX of an integer expression is BIGINT even
                # where the expression itself is INT. A bare column of a CTE or
                # derived table is not an expression: MariaDB keeps its type
                # (MAX(depth) of a recursive CTE's INT column is INT), and
                # MySQL's derived-table rule applies in _minmax_result_type.
                return "BIGINT"
            if arg_inferred:
                return self._minmax_result_type(arg_inferred, item.arg_expr)
        if self.dialect == Dialect.SQLITE and item.agg_func is None:
            # Compound aggregate expressions (e.g. COUNT(*) + 1, COALESCE(MAX(x), 0))
            # have no affinity in SQLite live views; falling through to REAL would
            # coerce integer results to REAL.
            return "BLOB"
        return self._float_type()

    @staticmethod
    def _sqlite_canonical_pk_term(expr: str) -> str:
        s = expr.strip()
        toks = _tokenize_sql(s, read="sqlite")
        if len(toks) == 1 and toks[0].token_type == SQLGlotTokenType.STRING:
            return f"quote({s})"
        # SQLite GROUP BY / DISTINCT equate INTEGER and REAL when numerically
        # equal (e.g. 1 and 1.0, 0 and -0.0, 2^53 and 2^53.0, -2^63 and -2^63.0),
        # whereas quote(1) != quote(1.0). Canonicalize exact int64-valued REALs
        # to INTEGER before quote().
        e = f"({expr})"
        return (
            f"quote(CASE WHEN typeof({e}) = 'real' "
            f"AND {e} >= -9223372036854775808.0 AND {e} < 9223372036854775808.0 "
            f"AND CAST({e} AS INTEGER) = {e} THEN CAST({e} AS INTEGER) ELSE {e} END)"
        )

    # --- group-key collation (see matview/key_collation.py) -------------------

    def _key_tables(self) -> List[TableSchema]:
        tables: List[TableSchema] = []
        seen: Set[str] = set()
        if self.primary_schema is not None:
            tables.append(self.primary_schema)
            seen.add(self.primary_schema.name.lower())
        for t_name in self.view.referenced_tables:
            ts = self._schemas_lower.get(t_name.lower())
            if ts is not None and ts.name.lower() not in seen:
                tables.append(ts)
                seen.add(ts.name.lower())
        return tables

    def _key_col_signature(self, c: ColumnDef) -> Tuple[Any, ...]:
        if self.dialect == Dialect.MYSQL:
            return (key_collation.mysql_column_is_character(c), (c.effective_collation or "").upper())
        return ((c.effective_collation or "BINARY").upper(),)

    def _key_resolver_by_name(self, tables: Optional[Sequence[TableSchema]] = None) -> key_collation.ColumnResolver:
        """Resolve a column by its bare name over the view's tables. This is what the
        key text sees (trigger bodies carry ``NEW.col``/``OLD.col``/table-qualified
        references), so a name declared differently by several tables is ambiguous."""
        tbls = list(tables) if tables is not None else self._key_tables()

        def resolve(col: sqlglot_exp.Column) -> Optional[ColumnDef]:
            name = (col.name or "").lower()
            if (
                tables is None
                and getattr(self, "_alg_mode", "single") == "union_all_agg"
                and not getattr(self, "_uall_orig_item_map", None)
            ):
                # The outer query of a UNION ALL aggregate names subquery columns.
                return self._uall_alias_column(name)
            found = [c for ts in tbls for c in ts.columns.values() if c.name.lower() == name]
            if not found or len({self._key_col_signature(c) for c in found}) != 1:
                return None
            return found[0]

        return resolve

    def _uall_alias_column(self, name: str) -> Optional[ColumnDef]:
        """The declared column behind a UNION ALL subquery column ``name`` (the outer
        GROUP BY of a UNION ALL aggregate names it): the first branch's plain-column
        projection of that name; None when a branch projects an expression."""
        cache: Dict[str, Optional[ColumnDef]] = self.__dict__.setdefault("_uall_alias_cache", {})
        if name in cache:
            return cache[name]
        found: Optional[ColumnDef] = None
        try:
            meta = self._extract_union_all_agg_metadata()
        except Exception:
            meta = None
        if meta is not None and meta[2]:
            bs = meta[2][0]
            src = next((it for it in bs.select_items if it.alias.lower() == name), None)
            if src is not None:
                try:
                    node = parse_sql_ast(src.raw_expr, dialect=self.dialect)
                except sqlglot.errors.SqlglotError:
                    node = None
                if isinstance(node, sqlglot_exp.Column):
                    found = self._key_resolver_by_alias(bs)(node)
        cache[name] = found
        return found

    def _key_resolver_by_alias(self, spec: Optional[ViewSpec] = None) -> key_collation.ColumnResolver:
        """Resolve a column the way the original view does: through its table alias."""
        v = spec or self.view
        by_alias: Dict[str, TableSchema] = {}
        for j in v.joins:
            ts = self._schemas_lower.get(j.table_name.lower())
            if ts is not None:
                by_alias[j.alias.lower()] = ts
                by_alias.setdefault(j.table_name.lower(), ts)
        all_tables = list({id(ts): ts for ts in by_alias.values()}.values())
        by_name = self._key_resolver_by_name(all_tables)

        def resolve(col: sqlglot_exp.Column) -> Optional[ColumnDef]:
            qual = (col.table or "").lower()
            if qual:
                ts = by_alias.get(qual)
                if ts is None:
                    return None
                for c in ts.columns.values():
                    if c.name.lower() == (col.name or "").lower():
                        return c
                return None
            return by_name(col)

        return resolve

    def _classify_key(self, expr: str, resolve: Optional[key_collation.ColumnResolver] = None) -> key_collation.KeyClass:
        res = resolve if resolve is not None else self._key_resolver_by_name()
        if self.dialect == Dialect.SQLITE:
            return key_collation.classify_sqlite_key(expr, res)
        return key_collation.classify_mysql_key(expr, res, self.dialect)

    def _key_class_for_key(self, expr: str) -> key_collation.KeyClass:
        """Classification used while emitting key text. An expression the planner
        did not route to a full refresh must be derivable; anything else is refused
        here rather than keyed byte-exactly (which would silently split groups)."""
        cls = self._classify_key(expr)
        if cls.kind == key_collation.KeyKind.UNKNOWN:
            if cls.missing_column:
                # Internal (hidden/aux) column: never a user-collated value.
                return key_collation.KeyClass(
                    key_collation.KeyKind.TEXT if self.dialect == Dialect.SQLITE else key_collation.KeyKind.PLAIN,
                    "BINARY" if self.dialect == Dialect.SQLITE else None,
                )
            raise UnsupportedMaterializedViewError(
                f"cannot derive the comparison collation of key expression {expr.strip()}: {cls.reason}"
            )
        return cls

    def _group_key_collation(self, expr: str, strict: bool = False) -> Tuple[str, Optional[str]]:
        """``(expression without a trailing COLLATE, collation)`` of a group-key
        expression: the collation the engine compares it under (SQLite: derived;
        MySQL/MariaDB: the declared collation of the character column it derives
        from, a hint); ``None`` when no collation applies. With ``strict`` an
        expression whose collation cannot be derived is refused (key text); without,
        it has no collation (storage declarations of non-key columns)."""
        if strict:
            cls = self._key_class_for_key(expr)
        else:
            cls = self._classify_key(expr)
            if cls.kind == key_collation.KeyKind.UNKNOWN:
                return expr, None
        coll = cls.collation if cls.kind == key_collation.KeyKind.TEXT else None
        inner = expr
        expr_s = expr.strip()
        toks = _tokenize_sql(expr_s, read=_sqlglot_dialect(self.dialect))
        if len(toks) >= 3 and toks[-2].token_type == SQLGlotTokenType.COLLATE:
            try:
                root = parse_sql_ast(expr_s, dialect=self.dialect)
            except sqlglot.errors.SqlglotError:
                root = None
            if isinstance(root, sqlglot_exp.Collate):
                inner = expr_s[:toks[-2].start].rstrip()
        return inner, coll

    def _spelled_group_aliases(self, grp_exprs: Sequence[str]) -> Set[str]:
        """Lower-cased output aliases/names under which a spelling-sensitive GROUP BY
        key may be projected: the key as written, its projected group alias and the
        key without its explicit trailing ``COLLATE`` (so a view that spells the
        collation in ``GROUP BY`` only still gets its displayed spelling refreshed)."""
        out: Set[str] = set()
        for g_raw in grp_exprs:
            if not self._key_spelling_sensitive(self._key_class_for_key(g_raw)):
                continue
            out.add(self._group_col_alias(g_raw).lower())
            g_no_coll = self._group_key_collation(g_raw)[0].strip()
            if g_no_coll and g_no_coll != g_raw.strip():
                out.add(self._group_col_alias(g_no_coll).lower())
                out.add(_unquote_ident(g_no_coll, dialect=self.dialect).lower())
        return out

    def _key_collation_refusal(self, cls: key_collation.KeyClass) -> Optional[str]:
        """Why a classified key cannot be keyed exactly, or None when it can."""
        if cls.kind == key_collation.KeyKind.UNKNOWN:
            return cls.reason or "its collation cannot be derived"
        if cls.kind != key_collation.KeyKind.TEXT:
            return None
        name = (cls.collation or "").upper()
        if self.dialect == Dialect.SQLITE:
            if name not in ("BINARY", "NOCASE", "RTRIM"):
                return (
                    f"it compares under collation {name}, which matview cannot reproduce in its group-key text "
                    "(supported: BINARY, NOCASE, RTRIM)"
                )
            return None
        if self.dialect == Dialect.MYSQL and self.subdialect != EngineSubdialect.MARIADB:
            # A character value that derives from no column compares under the
            # session's collation_connection (known when a connection was probed).
            effective = name or (self.engine_version.mysql_connection_collation or "")
            if key_collation.mysql_collation_is_plan_dependent(effective):
                return (
                    f"it compares under collation {effective.upper()}, a MySQL PAD SPACE collation under which "
                    "GROUP BY / DISTINCT treat characters weighing like a space (NBSP, ideographic space, ...) as "
                    "trailing padding in some execution plans (index scan, COUNT(DISTINCT)) and not in others, so "
                    "the original view has no single result for such values and no group key can reproduce it "
                    "(MySQL groups PAD SPACE UCA text plan-dependently)"
                )
        if self.dialect == Dialect.MYSQL and key_collation.mysql_collation_has_unsound_weights(name):
            return (
                f"it compares under collation {name}, a multi-level collation whose equality is not a function of "
                "its weight string (or whose pad weights cannot be normalised)"
            )
        return None

    def _sqlite_key_collate_suffix(self, expr: str) -> str:
        """`` COLLATE NOCASE`` / `` COLLATE RTRIM`` for a backing group-key column
        (so comparisons of the stored key use the grouped expression's collation,
        also in the reader view); empty for BINARY, other engines or no collation."""
        if self.dialect != Dialect.SQLITE:
            return ""
        _, coll = self._group_key_collation(expr)
        return f" COLLATE {coll}" if coll in ("NOCASE", "RTRIM") else ""

    def _key_col_collate_suffix(self, expr: str, data_type: str = "") -> str:
        """`` COLLATE x`` for a MySQL/MariaDB character backing key column whose
        grouped expression derives from a character column with a known collation
        (so the stored key compares like the base expression); SQLite: see
        ``_sqlite_key_collate_suffix``."""
        if self.dialect == Dialect.SQLITE:
            return self._sqlite_key_collate_suffix(expr)
        if self.dialect != Dialect.MYSQL:
            return ""
        tt = parse_type_text(data_type, Dialect.MYSQL)
        if tt is None or tt.collation is not None:
            return ""
        _, coll = self._group_key_collation(expr)
        if not coll or coll == "BINARY":
            return ""
        words = tt.words
        has_charset = "CHARSET" in words or any(
            words[i] == "CHARACTER" and words[i + 1] == "SET"
            for i in range(len(words) - 1)
        )
        is_char_type = any(
            w in {
                "CHAR", "VARCHAR", "NCHAR", "NVARCHAR", "CHARACTER",
                "TEXT", "TINYTEXT", "MEDIUMTEXT", "LONGTEXT",
            }
            for w in tt.head_words
        )
        if not is_char_type or has_charset:
            return ""
        charset = coll.lower().split("_", 1)[0]
        return f" CHARACTER SET {charset} COLLATE {coll.lower()}"

    def _mysql_text_key_part(self, expr: str) -> Optional[str]:
        """Key text of a MySQL/MariaDB character-valued expression: a digest of the
        server's own ``WEIGHT_STRING`` of the expression, which is what its grouping
        comparison uses (any case-/accent-insensitive collation merges variants
        into one weight string). Under a PAD SPACE collation trailing pad weights are
        insignificant, so trailing units equal to the weight of a space (under the
        expression's own collation; NBSP and other characters weighing like a space
        included) are removed first. Whether the collation pads is asked of the
        server: ``' ' = ''`` holds under PAD SPACE only. None for expressions that
        are not character-valued."""
        cls = self._key_class_for_key(expr)
        if cls.kind != key_collation.KeyKind.TEXT:
            return None
        why = self._key_collation_refusal(cls)
        if why:
            raise UnsupportedMaterializedViewError(f"cannot key {expr.strip()}: {why}")
        spc = f"RIGHT(CONCAT({expr}, ' '), 1)"
        w = f"HEX(WEIGHT_STRING({expr}))"
        if self.subdialect != EngineSubdialect.MARIADB:
            # MySQL's GROUP BY / DISTINCT / UNION treat only trailing U+0020 as
            # insignificant padding (NBSP and other characters weighing like a space
            # are significant there, although ``=`` pads by weight).
            padded = f"HEX(WEIGHT_STRING(RTRIM({expr})))"
        else:
            # MariaDB pads by weight (``'a'`` = ``'a'`` + NBSP, ideographic space, ...
            # under the UCA collations): drop the trailing weight units equal to the
            # weight of a space. The unit is the weight string of one space under the
            # expression's own collation, trimmed from the end (for collations with
            # uniform weight units this is the aligned prefix before the trailing run;
            # unlike the anchored regular expression used before, it never maps a
            # weight string that is not a whole number of units to '').
            # ``TRIM(TRAILING unit ...)`` under PAD SPACE, and a unit that never
            # occurs in a hex string ('G') under NO PAD, keeps the expression to one
            # weight string of the value and one of the space with a single
            # comparison: every extra item in a MariaDB trigger statement costs
            # memory and time on each trigger's first execution, and the previous
            # form (a row-dependent REGEXP_SUBSTR pattern plus a second weight string
            # under an IF) made the MariaDB CI jobs about 1.3-1.45x slower. An empty
            # unit trims nothing, so the weight string is then kept whole.
            unit = f"IF({spc} = '', HEX(WEIGHT_STRING({spc})), 'G')"
            return f"IF({self._operand(expr)} IS NULL, 'N', CONCAT('W', SHA2(TRIM(TRAILING {unit} FROM {w}), 256)))"
        return f"IF({self._operand(expr)} IS NULL, 'N', CONCAT('W', SHA2(IF({spc} = '', {padded}, {w}), 256)))"

    def _sqlite_collation_folded(self, expr: str) -> str:
        """``expr`` rewritten so that values equal under the group key's
        collation have the same canonical key text: NOCASE folds ASCII case (what
        the collation itself folds), RTRIM drops trailing spaces; BINARY keeps
        the value. Other collations cannot be reproduced in a key text on SQLite
        (the planner routes those views to a full refresh instead)."""
        inner, coll = self._group_key_collation(expr, strict=True)
        if coll in (None, "BINARY"):
            return inner
        e = f"({inner})"
        if coll == "NOCASE":
            return f"(CASE WHEN typeof({e}) = 'text' THEN lower({e}) ELSE {e} END)"
        if coll == "RTRIM":
            return f"(CASE WHEN typeof({e}) = 'text' THEN rtrim({e}, ' ') ELSE {e} END)"
        raise UnsupportedMaterializedViewError(
            f"GROUP BY / DISTINCT key {inner.strip()} uses collation {coll}, which matview cannot reproduce in "
            "its group-key text on SQLite (supported: BINARY, NOCASE, RTRIM)."
        )

    def _key_spelling_sensitive(self, cls: key_collation.KeyClass) -> bool:
        """True when distinct spellings can compare equal under the key's collation."""
        if cls.kind != key_collation.KeyKind.TEXT:
            return False
        if self.dialect == Dialect.SQLITE:
            return (cls.collation or "BINARY") in ("NOCASE", "RTRIM")
        return key_collation.mysql_collation_has_spelling_variants(cls.collation)

    def _key_spelling_refresh_needed(self) -> bool:
        """True when a displayed group key is spelling-sensitive (its spelling is
        refreshed from the group's base rows when the supplying row leaves)."""
        if self.dialect not in (Dialect.SQLITE, Dialect.MYSQL) or not self._effective_group_by_exprs:
            return False
        try:
            return any(self._key_item_spelling_sensitive(it) for it in self._working_select_items if not it.is_aggregate)
        except UnsupportedMaterializedViewError:
            return False

    def _mysql_signed_zero_type(self, key_type: Optional[str]) -> bool:
        """MySQL (not MariaDB, which stores and returns -0e0 as +0): ``key_type`` is
        approximate numeric, so +0 and -0 are one group key the server returns in
        two representations."""
        if self.dialect != Dialect.MYSQL or self.subdialect == EngineSubdialect.MARIADB or not key_type:
            return False
        try:
            dt = sqlglot_exp.DataType.build(key_type, dialect=_sqlglot_dialect(self.dialect))
        except (sqlglot.errors.SqlglotError, ValueError):
            return False
        return dt.this in self._MYSQL_KEY_APPROX_TYPES

    def _key_expr_signed_zero(self, expr: str, resolve: key_collation.ColumnResolver) -> bool:
        """``_mysql_signed_zero_type`` of a key expression of one branch: a column's
        declared type, or the inferred type of any other expression."""
        if self.dialect != Dialect.MYSQL or self.subdialect == EngineSubdialect.MARIADB:
            return False
        try:
            node = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            node = None
        col = resolve(node) if isinstance(node, sqlglot_exp.Column) else None
        key_type = col.data_type if col is not None else self._infer_ast_expr_storage_type(expr)
        return self._mysql_signed_zero_type(key_type)

    def _key_item_spelling_sensitive(self, item: SelectItem) -> bool:
        """True when the displayed value of a (non-aggregate) key column can differ
        between rows its GROUP BY / DISTINCT merges, so it must stay one some member
        row currently has (refreshed from the survivors when the supplying row
        leaves): a collation with spelling variants, or a MySQL FLOAT/DOUBLE key
        (+0 and -0). The key's type is its view-output type (see
        ``_group_key_output_types``)."""
        if self._key_spelling_sensitive(self._key_class_for_key(item.raw_expr)):
            return True
        if self.dialect != Dialect.MYSQL or self.subdialect == EngineSubdialect.MARIADB:
            return False
        key_types = self._group_key_output_types() or ()
        alias = item.alias.lower()
        for g, t in zip(self._effective_group_by_exprs, key_types):
            if self._group_col_alias(g).lower() == alias:
                return self._mysql_signed_zero_type(t)
        c_def = self._lookup_col_def(item.raw_expr)
        return self._mysql_signed_zero_type(
            self._normalize_dialect_type(c_def.data_type) if c_def is not None else self._infer_expr_storage_type_or_none(item)
        )

    def _key_collation_fallback_reason(self, strategy: MaintenanceStrategy, mode: str) -> Optional[str]:
        """Why the view cannot keep its collation-sensitive keys exact under the
        maintenance ``mode`` the planner picked, or None when it can. A reason sends
        the view to the full refresh of the original query (exact by construction)
        with an announced diagnostic instead of a key text that could split or
        merge groups differently from the engine.

        Collation-sensitive expressions: GROUP BY / window PARTITION BY keys, the
        columns of DISTINCT and of de-duplicating set operations (per output column
        across all branches), and DISTINCT aggregate arguments. Each must derive an
        exactly known collation (``matview.key_collation``), the by-name resolution
        used while the key text is emitted must agree with the alias-aware one of the
        original view, and the branches of a set operation / UNION ALL aggregate
        must agree per column."""
        if self.dialect == Dialect.POSTGRES:
            if strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
                return None
            # Check undecidable collation first: if the expression's collation
            # cannot be derived even on PostgreSQL 15+, report that directly so
            # pre-15 users are advised to add an explicit COLLATE rather than
            # merely upgrading PostgreSQL.
            unknown_reason = self._pg_nondet_key_collation_fallback_reason(mode)
            if unknown_reason is not None:
                return unknown_reason
            # PostgreSQL 15+ maintains nondeterministic-collation keys natively via
            # UNIQUE NULLS NOT DISTINCT and collation-aware group-lock hashing.
            # Earlier PostgreSQL versions (12-14) lack UNIQUE NULLS NOT DISTINCT,
            # so views whose nullable/setop keys use a nondeterministic collation
            # fall back to exact full refresh instead of emitting a canonical text PK.
            if not self.engine_version.at_least((15, 0)):
                if mode in ("single", "join", "union_all_agg") and self._has_nullable_group_col():
                    if self._pg_group_keys_have_nondet_collation():
                        return (
                            "nondeterministic collation on a nullable group key requires PostgreSQL 15+ "
                            "(UNIQUE NULLS NOT DISTINCT)"
                        )
                elif mode == "distinct":
                    if any(
                        not it.is_aggregate and self._pg_expr_has_nondet_collation(it.raw_expr)
                        for it in self.view.select_items
                    ):
                        return (
                            "nondeterministic collation on a SELECT DISTINCT column requires PostgreSQL 15+ "
                            "(UNIQUE NULLS NOT DISTINCT)"
                        )
                elif mode == "setop":
                    branches = self._parse_setop_branches()
                    if branches and branches[0][0].upper() != "UNION ALL":
                        merged_ctx = self._union_all_common_ctx([bs for _, bs in branches])
                        if merged_ctx.primary_schema and any(
                            c.nondeterministic_collation for c in merged_ctx.primary_schema.columns.values()
                        ):
                            return (
                                "nondeterministic collation on a set-operation column requires PostgreSQL 15+ "
                                "(UNIQUE NULLS NOT DISTINCT)"
                            )
            return None
        if self.dialect not in (Dialect.SQLITE, Dialect.MYSQL) or strategy == MaintenanceStrategy.ATOMIC_QUERY_SYNC:
            return None
        v = self.view
        # (label, [(expr, alias-aware resolver, by-name resolver) per branch])
        positions: List[Tuple[str, List[Tuple[str, key_collation.ColumnResolver, key_collation.ColumnResolver]]]] = []
        # DISTINCT aggregate arguments: their value store carries the argument's
        # collation, so no displayed spelling is involved.
        argument_labels: Set[str] = set()
        proper = self._key_resolver_by_alias()
        byname = self._key_resolver_by_name()
        if mode in ("single", "join", "window_partition"):
            scope = self._tier2_scope_exprs() if mode == "window_partition" else tuple(self._effective_group_by_exprs)
            for g in scope:
                positions.append((f"group key {g.strip()}", [(g, proper, byname)]))
            for it in self._working_select_items:
                if it.is_aggregate and it.is_distinct and it.arg_expr:
                    label = f"DISTINCT aggregate argument {it.arg_expr.strip()}"
                    argument_labels.add(label)
                    positions.append((label, [(it.arg_expr, proper, byname)]))
        elif mode == "distinct":
            for it in v.select_items:
                if not it.is_aggregate:
                    positions.append((f"DISTINCT column {it.raw_expr.strip()}", [(it.raw_expr, proper, byname)]))
        elif mode == "setop":
            branches = self._parse_setop_branches()
            if branches and branches[0][0].upper() != "UNION ALL":
                width = len(branches[0][1].select_items)
                for i in range(width):
                    items = []
                    for _, bs in branches:
                        if len(bs.select_items) != width:
                            return "the branches of the set operation differ in column count"
                        items.append((bs.select_items[i].raw_expr, self._key_resolver_by_alias(bs), byname))
                    positions.append((f"set-operation column {i + 1} ({items[0][0].strip()})", items))
        elif mode == "union_all_agg":
            meta = self._extract_union_all_agg_metadata()
            if meta is None:
                return None
            for g in self._effective_group_by_exprs:
                try:
                    g_ast = parse_sql_ast(g, dialect=self.dialect)
                except sqlglot.errors.SqlglotError:
                    return f"group key {g.strip()} cannot be parsed"
                if not isinstance(g_ast, sqlglot_exp.Column):
                    return f"group key {g.strip()} is an expression over the UNION ALL subquery"
                items = []
                for bs in meta[2]:
                    src = next((it for it in bs.select_items if it.alias.lower() == (g_ast.name or "").lower()), None)
                    ts = self._schemas_lower.get(bs.base_table.lower())
                    if src is None or ts is None:
                        return f"group key {g.strip()} is not a plain column of every UNION ALL branch"
                    try:
                        src_node = parse_sql_ast(src.raw_expr, dialect=self.dialect)
                    except sqlglot.errors.SqlglotError:
                        src_node = None
                    if not isinstance(src_node, sqlglot_exp.Column):
                        return f"group key {g.strip()} is an expression ({src.raw_expr.strip()}) in a UNION ALL branch"
                    items.append((src.raw_expr, self._key_resolver_by_alias(bs), self._key_resolver_by_name([ts])))
                positions.append((f"group key {g.strip()}", items))
        for label, items in positions:
            classes: List[key_collation.KeyClass] = []
            for expr, res_proper, res_name in items:
                cp = self._classify_key(expr, res_proper)
                cn = self._classify_key(expr, res_name)
                why = self._key_collation_refusal(cp)
                if why:
                    return f"{label}: {why}"
                if self.dialect == Dialect.MYSQL:
                    try:
                        key_node = parse_sql_ast(expr, dialect=self.dialect)
                    except sqlglot.errors.SqlglotError:
                        key_node = None
                    key_col = res_proper(key_node) if isinstance(key_node, sqlglot_exp.Column) else None
                    key_type = type_head_word(key_col.data_type or "", Dialect.MYSQL) if key_col is not None else None
                    if label in argument_labels:
                        # The distinct values are kept in an indexed value table.
                        if key_col is not None and key_type in _MYSQL_UNINDEXABLE_ARGUMENT_TYPES:
                            return (
                                f"{label}: MySQL/MariaDB cannot index a {key_col.data_type.strip()} column "
                                "(error 1170), and the distinct values are stored in an indexed value table"
                            )
                    else:
                        binary_col = (
                            key_collation.mysql_binary_string_source(key_node, res_proper) if key_node is not None else None
                        )
                        if binary_col is not None:
                            return (
                                f"{label}: it carries the bytes of the binary string column {binary_col.name} "
                                f"({(binary_col.data_type or '').strip()}), and the key text cannot hold bytes that are "
                                "not valid text (distinct values would share one key)"
                            )
                        if key_col is not None and key_type in ("MEDIUMTEXT", "LONGTEXT"):
                            return (
                                f"{label}: MySQL/MariaDB cannot index a {key_col.data_type.strip()} column "
                                "(error 1170), and the group key is stored in an indexed backing column"
                            )
                if (cp.kind, cp.collation) != (cn.kind, cn.collation):
                    return f"{label}: a column name is declared differently by several tables of the view"
                keeps_member_value = strategy == MaintenanceStrategy.GROUP_SCOPED_DELTA or (
                    strategy == MaintenanceStrategy.ALGEBRAIC_DELTA and mode in ("single", "join", "union_all_agg", "distinct")
                )
                if label not in argument_labels and self._key_spelling_sensitive(cp) and not keeps_member_value:
                    return (
                        f"{label}: values equal under its collation can be spelled differently, and the "
                        f"displayed spelling must stay one some member row has, which this maintenance mode "
                        f"({mode}) does not keep up when the row supplying it leaves"
                    )
                if label not in argument_labels and not keeps_member_value and self._key_expr_signed_zero(expr, res_proper):
                    return (
                        f"{label}: MySQL returns the FLOAT/DOUBLE value zero as +0 or -0, which compare equal, "
                        f"and the displayed one must stay one some member row has, which this maintenance mode "
                        f"({mode}) does not keep up when the row supplying it leaves"
                    )
                classes.append(cp)
            if len(classes) > 1:
                first = classes[0]
                if self.dialect == Dialect.SQLITE:
                    same = all(c.collation == first.collation for c in classes)
                    if not (same or first.collation == "BINARY"):
                        return f"{label}: its branches compare under different collations"
                else:
                    same = all(c.kind == first.kind and (c.kind != key_collation.KeyKind.TEXT or (
                        c.collation == first.collation)) for c in classes)
                    if not same:
                        return f"{label}: its branches compare under different collations"
        return None

    def _mysql_widened_minmax_type(self, arg_type: str) -> str:
        """MySQL's window MIN/MAX result type.

        Measured natively on MySQL 8.4 and 9.7 (wire type and catalog):
        TINYINT/SMALLINT/MEDIUMINT (incl. BOOL, TINYINT(1)) -> INT, INT ->
        BIGINT, each keeping UNSIGNED; YEAR -> INT UNSIGNED; BIGINT unchanged;
        BIT(1..9) -> INT UNSIGNED and BIT(10..64) -> BIGINT UNSIGNED on 8.4,
        while 9.x keeps BIT. MariaDB and other
        dialects keep the argument type.
        """
        if self.dialect != Dialect.MYSQL or self.subdialect == EngineSubdialect.MARIADB:
            return arg_type
        shape = _mysql_int_like_shape(arg_type)
        if shape is None:
            return arg_type
        base, is_unsigned, width = shape
        unsigned = " UNSIGNED" if is_unsigned else ""
        if base in ("TINYINT", "SMALLINT", "MEDIUMINT", "BOOL", "BOOLEAN"):
            return "INT" + unsigned
        if base in ("INT", "INTEGER"):
            return "BIGINT" + unsigned
        if base == "YEAR":
            return "INT UNSIGNED"
        if base == "BIT":
            # Window MIN/MAX over BIT changed between the measured releases:
            # MySQL 8.4 widens it to an integer, 9.7 keeps BIT (bytes vs int
            # values). Only those release series are known; any other version
            # (8.0, 9.0-9.6, later, or an unspecified version) is refused.
            major_minor = tuple(self.engine_version.version[:2])
            if major_minor == (9, 7):
                return arg_type
            if major_minor == (8, 4):
                return "INT UNSIGNED" if (1 if width is None else width) <= 9 else "BIGINT UNSIGNED"
            raise UnsupportedMaterializedViewError(
                f"Window MIN/MAX over {arg_type} on MySQL {self.engine_version.label}: its result type "
                "is only known for MySQL 8.4 (integer) and 9.7 (BIT); this version was not measured."
            )
        return arg_type

    @staticmethod
    def _mysql_window_minmax_string_type(arg_type: str) -> Optional[str]:
        """MySQL window MIN/MAX over CHAR(n), ENUM or SET returns VARCHAR
        (measured on MySQL 8.4/9.7: type 253 with the argument's character
        length; ENUM/SET with the longest member), while the grouped
        aggregate keeps CHAR. Returns None for other types."""
        tt = parse_type_text(arg_type.strip(), Dialect.MYSQL)
        if tt is None or tt.qualified or not tt.plain_head or tt.array_dims:
            return None
        if tt.params is None:
            if tt.words in (("CHAR",), ("CHARACTER",)) and tt.collation is None:
                return "VARCHAR(1)"
            return None
        if len(tt.head_words) != 1:
            return None
        name = tt.head_words[0]
        if name in ("CHAR", "CHARACTER", "NCHAR"):
            length = tt.param_int(0)
            if length is None or len(tt.params) != 1:
                return None
            return f"VARCHAR({length}){tt.after_params}"
        if name in ("ENUM", "SET") and not tt.modifiers and tt.collation is None:
            members = [t.text for arg in tt.params for t in arg if t.token_type == SQLGlotTokenType.STRING]
            if not members:
                return None
            if name == "ENUM":
                width = max(len(x) for x in members)
            else:
                width = sum(len(x) for x in members) + len(members) - 1
            return f"VARCHAR({max(width, 1)})"
        return None

    def _mysql_derived_minmax_type(self, arg_type: str) -> str:
        """MySQL's MIN/MAX of an integer-like column read through a CTE or
        derived table: always sent as BIGINT (LONGLONG) on MySQL 8.4/9.7,
        whatever the argument's integer type (TINYINT .. BIGINT, UNSIGNED,
        YEAR, BIT, BOOL; measured natively), although the catalog keeps the
        argument type. Unsigned and BIT values keep an unsigned column."""
        if self.dialect != Dialect.MYSQL or self.subdialect == EngineSubdialect.MARIADB:
            return arg_type
        shape = _mysql_int_like_shape(arg_type)
        if shape is None:
            return arg_type
        base, unsigned, _width = shape
        if base in ("TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT", "BOOL", "BOOLEAN", "YEAR"):
            return "BIGINT UNSIGNED" if unsigned else "BIGINT"
        if base == "BIT":
            return "BIGINT UNSIGNED"
        return arg_type

    def _reads_recursive_cte(self, arg_expr: Optional[str]) -> bool:
        """Whether a bare column argument is read from a recursive CTE.

        MySQL 8.4/9.7 keep the column type for MIN/MAX over a recursive CTE's
        column (TINYINT stays TINYINT), while a non-recursive CTE or derived
        table sends BIGINT, even under the RECURSIVE keyword (measured
        natively). The source is the column's qualifier, or the single FROM
        source of the outer query when unqualified; a CTE is recursive when its
        body references its own name.
        """
        if not arg_expr:
            return False
        try:
            col_node = parse_sql_ast(arg_expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return False
        if not isinstance(col_node, sqlglot_exp.Column) or not col_node.name or col_node.db:
            return False
        qual = col_node.table.lower() if col_node.table else ""
        try:
            q = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return False
        with_ = q.args.get("with") or q.args.get("with_")
        if not isinstance(with_, sqlglot_exp.With) or not with_.args.get("recursive"):
            return False
        recursive = {
            cte.alias_or_name.lower()
            for cte in with_.expressions
            if any(t.name.lower() == cte.alias_or_name.lower() for t in cte.this.find_all(sqlglot_exp.Table))
        }
        if not recursive:
            return False
        sources = {}
        from_ = q.args.get("from") or q.args.get("from_")
        tables = [from_.this] if from_ is not None else []
        tables += [j.this for j in q.args.get("joins") or []]
        for t in tables:
            if isinstance(t, sqlglot_exp.Table):
                sources[(t.alias_or_name or t.name).lower()] = t.name.lower()
        if qual:
            src = sources.get(qual)
        elif len(sources) == 1:
            src = next(iter(sources.values()))
        else:
            return False
        return src in recursive

    def _reads_setop_cte_or_derived(self, arg_expr: Optional[str]) -> bool:
        """Whether a bare column argument is read from a set-operation CTE or
        derived table (`UNION [ALL]` / `INTERSECT` / `EXCEPT`).

        Like recursive CTEs, MySQL 8.4/9.7 materialize set-operation CTEs and
        derived tables into a temporary table holding the widened common column
        type, so `MIN`/`MAX` over an integer column keeps that type (e.g. `INT`
        stays `INT`, `SMALLINT + INT` stays `INT`) rather than widening to
        `BIGINT` as single-SELECT non-recursive CTEs/derived tables do.
        """
        if not arg_expr:
            return False
        try:
            col_node = parse_sql_ast(arg_expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return False
        if not isinstance(col_node, sqlglot_exp.Column) or not col_node.name or col_node.db:
            return False
        qual = col_node.table.lower() if col_node.table else ""
        try:
            q = parse_sql_ast(self.raw_view.raw_select_sql, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return False
        setop_ctes: Set[str] = set()
        with_ = q.args.get("with") or q.args.get("with_")
        if isinstance(with_, sqlglot_exp.With):
            for cte in with_.expressions:
                body = cte.this
                while isinstance(body, sqlglot_exp.Subquery):
                    body = body.this
                if isinstance(body, sqlglot_exp.SetOperation):
                    setop_ctes.add(cte.alias_or_name.lower())
        sources: Dict[str, bool] = {}
        from_ = q.args.get("from") or q.args.get("from_")
        tables = [from_.this] if from_ is not None else []
        tables += [j.this for j in q.args.get("joins") or []]
        for t in tables:
            if isinstance(t, sqlglot_exp.Table):
                sources[(t.alias_or_name or t.name).lower()] = t.name.lower() in setop_ctes
            elif isinstance(t, sqlglot_exp.Subquery):
                body = t.this
                while isinstance(body, sqlglot_exp.Subquery):
                    body = body.this
                alias = (t.alias or "").lower()
                sources[alias] = isinstance(body, sqlglot_exp.SetOperation)
        if qual:
            return bool(sources.get(qual, False))
        if len(sources) == 1:
            return bool(next(iter(sources.values())))
        return False

    def _extract_pg_explicit_collation(self, expr: Optional[str]) -> Optional[str]:
        """Return ``' COLLATE <coll>'`` when ``expr`` has a top-level PostgreSQL COLLATE clause."""
        if self.dialect != Dialect.POSTGRES or not expr or not expr.strip():
            return None
        try:
            node = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None
        while isinstance(node, sqlglot_exp.Paren) and node.this is not None:
            node = node.this
        if isinstance(node, sqlglot_exp.Collate) and node.expression is not None:
            coll_sql = node.expression.sql(dialect="postgres").strip()
            if coll_sql:
                return f" COLLATE {coll_sql}"
        return None

    # Built-in PostgreSQL types with a collation (``pg_type_ref(...).words``).
    _PG_BUILTIN_COLLATABLE_TYPES = frozenset({
        "TEXT", "VARCHAR", "CHARACTER VARYING", "CHAR", "CHARACTER", "BPCHAR", "NAME", "CITEXT",
    })

    def _infer_pg_expr_collation(self, expr: Optional[str]) -> Optional[str]:
        """The collation clause of :meth:`_infer_pg_expr_collation_and_strength`."""
        return self._infer_pg_expr_collation_and_strength(expr)[0]

    def _infer_pg_explicit_expr_collation(self, expr: Optional[str]) -> Optional[str]:
        """The result collation of ``expr`` when it derives from an explicit ``COLLATE``
        (also through string functions, ``||``, ``CASE``, ``COALESCE`` ...), else ``None``."""
        coll, explicit = self._infer_pg_expr_collation_and_strength(expr)
        return coll if explicit else None

    def _infer_pg_expr_collation_and_strength(self, expr: Optional[str]) -> Tuple[Optional[str], bool]:
        """Infer the PostgreSQL result collation clause (``' COLLATE <coll>'``)
        of an expression when it carries an explicit ``COLLATE`` or a consistent
        non-default implicit column collation (propagated through string
        functions, ``||``, ``CASE``, ``COALESCE``, ``NULLIF``, ``MIN``/``MAX``).
        Returns ``None`` when the expression resolves to the database default
        collation or when multiple non-default collations conflict."""
        if self.dialect != Dialect.POSTGRES or not expr or not expr.strip():
            return None, False
        try:
            root = parse_sql_ast(expr, dialect=self.dialect)
        except sqlglot.errors.SqlglotError:
            return None, False

        def _norm_coll_key(coll_clause: str) -> str:
            # Normalize pg_catalog."C" vs "C" for consistency comparison.
            return _pg_collation_key(coll_clause)

        def _extract_from_dt(dt: Optional[str]) -> Optional[str]:
            if not dt:
                return None
            coll_tail = split_trailing_collate(dt, Dialect.POSTGRES)[1]
            if coll_tail:
                return coll_tail
            elem_no_br = split_array_suffix(dt, Dialect.POSTGRES)[0]
            base_u = type_base_upper(elem_no_br, Dialect.POSTGRES)
            if base_u == "NAME":
                return ' COLLATE "C"'
            return None

        def _merge_children(children: Sequence[Any]) -> Tuple[Optional[str], bool]:
            # Returns (coll_clause, is_explicit). Explicit COLLATE overrides implicit.
            explicits: List[str] = []
            implicits: List[str] = []
            for ch in children:
                if ch is None:
                    continue
                c_val, c_exp = _walk(ch)
                if c_val is None:
                    continue
                if c_exp:
                    explicits.append(c_val)
                else:
                    implicits.append(c_val)
            if explicits:
                keys = {_norm_coll_key(c) for c in explicits}
                return (explicits[0], True) if len(keys) == 1 else (None, False)
            if implicits:
                keys = {_norm_coll_key(c) for c in implicits}
                return (implicits[0], False) if len(keys) == 1 else (None, False)
            return None, False

        def _walk(node: Any) -> Tuple[Optional[str], bool]:
            if node is None:
                return None, False
            if isinstance(node, sqlglot_exp.Paren):
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.Collate) and node.expression is not None:
                coll_sql = node.expression.sql(dialect="postgres").strip()
                if coll_sql:
                    return f" COLLATE {coll_sql}", True
                return None, False
            if isinstance(node, sqlglot_exp.Column):
                c_def = self._lookup_col_def(node.sql()) or self._lookup_col_def(node.name)
                if c_def is not None:
                    return _extract_from_dt(c_def.data_type), False
                cte_t = self._infer_cte_or_subquery_col_type(node.sql()) or self._infer_cte_or_subquery_col_type(node.name)
                return _extract_from_dt(cte_t), False
            if isinstance(node, (sqlglot_exp.Min, sqlglot_exp.Max, sqlglot_exp.Filter, sqlglot_exp.Bracket)):
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.ArrayAgg):
                elem_a: Any = node.this
                while isinstance(elem_a, (sqlglot_exp.Paren, sqlglot_exp.Order, sqlglot_exp.Ordered, sqlglot_exp.Distinct)):
                    exprs_a = elem_a.expressions if isinstance(elem_a, sqlglot_exp.Distinct) else [elem_a.this]
                    elem_a = exprs_a[0] if exprs_a else None
                return _walk(elem_a)
            if isinstance(node, sqlglot_exp.ArrayToString):
                return _merge_children(list(node.iter_expressions()))
            if isinstance(node, sqlglot_exp.Distinct):
                return _merge_children(list(node.iter_expressions()))
            if isinstance(node, sqlglot_exp.Window):
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.Case):
                branches = [node.args.get("default")] + [
                    b.args.get("true") for b in (node.args.get("ifs") or ())
                ]
                return _merge_children(branches)
            if isinstance(node, sqlglot_exp.If):
                return _merge_children([node.args.get("true"), node.args.get("false")])
            if isinstance(node, (sqlglot_exp.Coalesce, sqlglot_exp.Greatest, sqlglot_exp.Least, sqlglot_exp.Array)):
                return _merge_children(list(node.iter_expressions()))
            if isinstance(node, sqlglot_exp.Nullif):
                return _merge_children([node.this, node.expression])
            if isinstance(node, sqlglot_exp.DPipe):
                return _merge_children([node.this, node.expression])
            if isinstance(node, sqlglot_exp.Dot):
                if isinstance(node.expression, sqlglot_exp.Func):
                    return _walk(node.expression)
                return None, False
            if isinstance(node, (sqlglot_exp.Cast, sqlglot_exp.TryCast)):
                # A cast to a built-in collatable type keeps the operand's
                # collation (PostgreSQL collation derivation); a cast to a
                # domain takes the domain's, which its type name carries.
                to_ref = pg_type_ref(node.args["to"].sql(dialect="postgres")) if node.args.get("to") is not None else None
                if to_ref is not None and to_ref.words in self._PG_BUILTIN_COLLATABLE_TYPES:
                    return _walk(node.this)
                return None, False
            if isinstance(node, sqlglot_exp.Func):
                fn_name = (
                    node.name
                    if isinstance(node, sqlglot_exp.Anonymous)
                    else (node.sql_name() or node.__class__.__name__)
                ).upper()
                if fn_name in (
                    "FORMAT",
                    "SPLIT_PART",
                    "MD5",
                    "OVERLAY",
                    "TRANSLATE",
                    "REGEXP_REPLACE",
                    "REGEXP_SUBSTR",
                    "REPEAT",
                    "QUOTE_IDENT",
                    "QUOTE_LITERAL",
                    "QUOTE_NULLABLE",
                    "NORMALIZE",
                    "UPPER",
                    "LOWER",
                    "TRIM",
                    "LTRIM",
                    "RTRIM",
                    "BTRIM",
                    "SUBSTR",
                    "SUBSTRING",
                    "REPLACE",
                    "LEFT",
                    "RIGHT",
                    "LPAD",
                    "RPAD",
                    "REVERSE",
                    "INITCAP",
                    "CONCAT",
                    "CONCAT_WS",
                    "IFNULL",
                ):
                    return _merge_children(list(node.iter_expressions()))
            return None, False

        return _walk(root)

    def _pg_nondet_collation_names(self) -> FrozenSet[str]:
        if self.dialect != Dialect.POSTGRES:
            return frozenset()
        return self.engine_version.pg_nondeterministic_collations

    def _pg_nondet_type_names(self) -> FrozenSet[str]:
        if self.dialect != Dialect.POSTGRES:
            return frozenset()
        return self.engine_version.pg_nondeterministic_types

    @staticmethod
    def _pg_qualified_in(qn: Optional[Tuple[Optional[str], str]], known: FrozenSet[str]) -> bool:
        if qn is None or not known:
            return False
        ns, nm = qn
        return (f"{ns}.{nm}" if ns is not None else nm) in known

    def _pg_collation_name_is_nondet(self, raw_coll: Optional[str]) -> bool:
        if self.dialect != Dialect.POSTGRES or not raw_coll:
            return False
        nondet = self._pg_nondet_collation_names()
        return bool(nondet) and self._pg_qualified_in(pg_collation_ref(raw_coll), nondet)

    def _pg_type_name_is_nondet(self, raw_type: Optional[str]) -> bool:
        """Whether the (domain/composite/range/multirange) type named by
        ``raw_type``, ignoring its modifiers, array brackets and any trailing
        ``COLLATE``, carries a nondeterministic collation."""
        if self.dialect != Dialect.POSTGRES or not raw_type:
            return False
        nondet_t = self._pg_nondet_type_names()
        if not nondet_t:
            return False
        ref = pg_type_ref(raw_type)
        return ref is not None and self._pg_qualified_in(ref.name, nondet_t)

    def _pg_expr_has_nondet_collation(self, expr: Optional[str], *, qualify_join: bool = False) -> bool:
        """Whether PostgreSQL expression ``expr`` evaluates to a value carrying
        a nondeterministic collation (directly, via explicit ``COLLATE``, via a
        cast to a nondeterministically collated domain/composite/range, or
        through composite field access / domain / array / range / multirange
        columns), respecting explicit-vs-implicit PostgreSQL collation
        precedence."""
        if self.dialect != Dialect.POSTGRES or not expr or not expr.strip():
            return False
        nondet = self._pg_nondet_collation_names()
        nondet_t = self._pg_nondet_type_names()
        any_nondet_col = any(
            c.nondeterministic_collation
            for ts in self._schemas_lower.values()
            for c in ts.columns.values()
        )
        if not nondet and not nondet_t and not any_nondet_col:
            return False
        try:
            root = parse_sql_ast(expr, dialect=Dialect.POSTGRES)
        except sqlglot.errors.SqlglotError:
            return False

        non_coll_funcs = frozenset({
            "LENGTH", "OCTET_LENGTH", "CHAR_LENGTH", "CHARACTER_LENGTH", "BIT_LENGTH",
            "POSITION", "STRPOS", "ASCII", "SHA256", "ENCODE", "DECODE",
            "COUNT", "SUM", "AVG", "BIT_AND", "BIT_OR", "BIT_XOR", "BOOL_AND", "BOOL_OR",
            "EXTRACT", "DATE_PART", "CARDINALITY", "ARRAY_LENGTH", "ARRAY_NDIMS",
        })
        non_coll_cast_bases = frozenset({
            "INT", "INT2", "INT4", "INT8", "SMALLINT", "INTEGER", "BIGINT",
            "NUMERIC", "DECIMAL", "REAL", "FLOAT4", "FLOAT8", "DOUBLE", "DOUBLE PRECISION",
            "BOOL", "BOOLEAN", "DATE", "TIME", "TIMETZ", "TIMESTAMP", "TIMESTAMPTZ",
            "INTERVAL", "UUID", "BYTEA", "JSON", "JSONB", "INET", "CIDR", "MACADDR",
            "OID", "MONEY", "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE",
            "TIME WITH TIME ZONE", "TIME WITHOUT TIME ZONE",
        })

        def _merge(children: Sequence[Any]) -> Tuple[bool, bool]:
            # PostgreSQL collation derivation: explicit COLLATE overrides implicit
            # column collations in operators, CASE, COALESCE, string functions, etc.
            explicits: List[bool] = []
            implicits: List[bool] = []
            for ch in children:
                if ch is None:
                    continue
                nd, is_exp = _walk(ch)
                if is_exp:
                    explicits.append(nd)
                elif nd:
                    implicits.append(True)
            if explicits:
                return any(explicits), True
            return any(implicits), False

        def _walk(node: Any) -> Tuple[bool, bool]:
            if node is None:
                return False, False
            if isinstance(node, sqlglot_exp.Paren):
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.Collate) and node.expression is not None:
                # Explicit COLLATE overrides the operand's collation (either to a
                # nondeterministic collation or back to a deterministic one like "C").
                return self._pg_collation_name_is_nondet(node.expression.sql(dialect="postgres")), True
            if isinstance(node, sqlglot_exp.Dot):
                # Schema-qualified function call (`pg_catalog.lower(c)`) or
                # composite field access (`(lf).val`).
                if isinstance(node.expression, sqlglot_exp.Func):
                    return _walk(node.expression)
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.Column):
                raw_c = node.sql(dialect="postgres")
                c_def = (
                    (self._lookup_col_def(self._qualify_join_expr(raw_c)) or self._lookup_col_def(raw_c))
                    if qualify_join
                    else (self._lookup_col_def(raw_c) or self._lookup_col_def(node.name))
                )
                if c_def is not None:
                    if c_def.nondeterministic_collation:
                        return True, False
                    base_dt, coll = self._pg_split_type_and_collation(c_def.data_type)
                    if coll:
                        return self._pg_collation_name_is_nondet(coll), False
                    return self._pg_type_name_is_nondet(base_dt), False
                cte_t = self._infer_cte_or_subquery_col_type(raw_c) or self._infer_cte_or_subquery_col_type(node.name)
                if cte_t:
                    base_ct, coll = self._pg_split_type_and_collation(cte_t)
                    if coll:
                        return self._pg_collation_name_is_nondet(coll), False
                    return self._pg_type_name_is_nondet(base_ct), False
                return False, False
            if isinstance(
                node,
                (
                    sqlglot_exp.EQ, sqlglot_exp.NEQ, sqlglot_exp.LT, sqlglot_exp.LTE,
                    sqlglot_exp.GT, sqlglot_exp.GTE, sqlglot_exp.Is, sqlglot_exp.In,
                    sqlglot_exp.Between, sqlglot_exp.Like, sqlglot_exp.ILike,
                    sqlglot_exp.And, sqlglot_exp.Or, sqlglot_exp.Not, sqlglot_exp.Exists,
                ),
            ):
                return False, False
            if isinstance(node, (sqlglot_exp.Cast, sqlglot_exp.TryCast)):
                to_node = node.args.get("to")
                if to_node is not None:
                    to_sql = to_node.sql(dialect="postgres").strip()
                    to_ref = pg_type_ref(to_sql)
                    if to_ref is not None and to_ref.words in non_coll_cast_bases:
                        return False, False
                    if self._pg_type_name_is_nondet(to_sql):
                        return True, False
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.Case):
                vals = [node.args.get("default")] + [
                    b.args.get("true") for b in (node.args.get("ifs") or ())
                ]
                return _merge(vals)
            if isinstance(node, sqlglot_exp.If):
                return _merge([node.args.get("true"), node.args.get("false")])
            if isinstance(node, (sqlglot_exp.Min, sqlglot_exp.Max, sqlglot_exp.Filter, sqlglot_exp.Bracket, sqlglot_exp.Window)):
                return _walk(node.this)
            if isinstance(node, sqlglot_exp.Func):
                fn_name = (
                    node.name
                    if isinstance(node, sqlglot_exp.Anonymous)
                    else (node.sql_name() or node.__class__.__name__)
                ).upper()
                if fn_name in non_coll_funcs:
                    return False, False
                return _merge(list(node.iter_expressions()))
            if isinstance(
                node,
                (
                    sqlglot_exp.DPipe, sqlglot_exp.Coalesce, sqlglot_exp.Nullif,
                    sqlglot_exp.Greatest, sqlglot_exp.Least, sqlglot_exp.Array,
                    sqlglot_exp.Tuple, sqlglot_exp.Distinct,
                ),
            ):
                return _merge(list(node.iter_expressions()))
            return False, False

        return _walk(root)[0]

    def _pg_group_keys_have_nondet_collation(self, grp_exprs: Optional[Sequence[str]] = None) -> bool:
        if self.dialect != Dialect.POSTGRES:
            return False
        exprs = list(grp_exprs) if grp_exprs is not None else list(self._effective_group_by_exprs)
        if not exprs:
            return False
        mode = getattr(self, "_alg_mode", None)
        if mode == "union_all_agg":
            meta = self._extract_union_all_agg_metadata()
            if meta is not None:
                merged_ctx = self._union_all_common_ctx(meta[2])
                return any(merged_ctx._pg_expr_has_nondet_collation(g) for g in exprs)
        return any(self._pg_expr_has_nondet_collation(g, qualify_join=(mode == "join")) for g in exprs)

    def _pg_nondet_key_collation_unknown(self, expr: str, *, qualify_join: bool = False) -> bool:
        """Whether ``expr`` evaluates under a nondeterministic collation that its
        backing column would not be declared with: the backing column's collation
        (``_infer_pg_expr_collation``, or a domain/composite/range type that
        carries its own) must be the expression's, or the backing key would
        split (or merge) groups differently from the live view."""
        if not self._pg_expr_has_nondet_collation(expr, qualify_join=qualify_join):
            return False
        coll = self._infer_pg_expr_collation(expr)
        if coll:
            return not self._pg_collation_name_is_nondet(coll)
        storage_t = self._infer_ast_expr_storage_type(expr)
        if storage_t is None:
            c_def = (
                (self._lookup_col_def(self._qualify_join_expr(expr)) or self._lookup_col_def(expr))
                if qualify_join
                else self._lookup_col_def(expr)
            )
            storage_t = c_def.data_type if c_def is not None else self._infer_cte_or_subquery_col_type(expr)
        return not (storage_t and self._pg_type_name_is_nondet(storage_t))

    def _pg_nondet_key_collation_fallback_reason(self, mode: str) -> Optional[str]:
        """PostgreSQL 15+: the reason to fully refresh a view one of whose keys
        (group / partition / DISTINCT / set-operation column) or compared
        aggregate arguments (DISTINCT aggregates, MIN/MAX) carries a
        nondeterministic collation matview cannot declare its stored copy with
        (for example a composite field ``(x).s`` or an unrecognized function)."""
        hint = "cannot derive its nondeterministic collation (add an explicit COLLATE)"
        if mode in ("single", "join", "window_partition", "union_all_agg"):
            ctx: Any = self
            if mode == "union_all_agg":
                meta = self._extract_union_all_agg_metadata()
                if meta is not None:
                    ctx = self._union_all_common_ctx(meta[2])
            scope = self._tier2_scope_exprs() if mode == "window_partition" else tuple(self._effective_group_by_exprs)
            checks = [(f"group key {g.strip()}", g) for g in scope]
            checks += [
                (f"aggregate argument {it.arg_expr.strip()}", it.arg_expr)
                for it in self._working_select_items
                if it.is_aggregate and it.arg_expr and (it.is_distinct or it.agg_func in (AggFunc.MIN, AggFunc.MAX))
            ]
            for label, e in checks:
                if ctx._pg_nondet_key_collation_unknown(e, qualify_join=(mode == "join")):
                    return f"{label} {hint}"
        elif mode == "distinct":
            for it in self.view.select_items:
                if not it.is_aggregate and self._pg_nondet_key_collation_unknown(it.raw_expr):
                    return f"DISTINCT column {it.raw_expr.strip()} {hint}"
        elif mode == "setop":
            branches = self._parse_setop_branches()
            if branches and branches[0][0].upper() != "UNION ALL":
                merged_ctx = self._union_all_common_ctx([bs for _, bs in branches])
                for col in (merged_ctx.primary_schema.columns.values() if merged_ctx.primary_schema else ()):
                    if not col.nondeterministic_collation:
                        continue
                    base_t, coll = self._pg_split_type_and_collation(col.data_type)
                    known = self._pg_collation_name_is_nondet(coll) if coll else self._pg_type_name_is_nondet(base_t)
                    if not known:
                        return f"set-operation column {col.name} {hint}"
        return None

    def _pg_use_native_nnd_key(self) -> bool:
        """PostgreSQL 15+: use native key columns with ``UNIQUE NULLS NOT DISTINCT``
        instead of a synthetic ``__mv_pk`` text primary key whenever a nullable
        group key (or expression key) uses a nondeterministic collation."""
        if self.dialect != Dialect.POSTGRES or not self.engine_version.at_least((15, 0)):
            return False
        grp_exprs = self._effective_group_by_exprs
        if not grp_exprs or not self._has_nullable_group_col():
            return False
        if len(set(self._group_col_alias(g).lower() for g in grp_exprs)) != len(grp_exprs):
            return False
        return self._pg_group_keys_have_nondet_collation(grp_exprs)

    @staticmethod
    def _pg_nnd_key_eq(lhs: str, rhs: str) -> str:
        """NULL-safe equality of a native (``UNIQUE NULLS NOT DISTINCT``) key
        column ``lhs`` with ``rhs`` that a btree index on ``lhs`` can serve.

        ``lhs IS NOT DISTINCT FROM rhs`` alone is never indexable, so every
        match would scan the whole backing/auxiliary table. The ``=`` / ``IS
        NULL`` disjunction is (a BitmapOr of both index conditions); the
        trailing ``IS NOT DISTINCT FROM`` keeps the result exact for composite
        values, whose ``IS NULL`` is also true when every field is NULL."""
        return f"(({lhs} = {rhs} OR ({lhs} IS NULL AND {rhs} IS NULL)) AND {lhs} IS NOT DISTINCT FROM {rhs})"

    def _pg_cast_if_array_expr(
        self, expr: str, ref_expr_or_col: Optional[str], stored_col: Optional[str] = None
    ) -> str:
        """Cast ``expr`` to its unwrapped PostgreSQL base array type (e.g.
        ``text[]``) when ``ref_expr_or_col`` resolves to an array column whose
        backing column was unwrapped from a domain array (``ci_dom[]`` ->
        ``text[] COLLATE ...``). Comparisons against the backing column then
        match without ``operator does not exist: text[] = ci_dom[]`` while
        inheriting the backing column's collation. A backing column
        ``stored_col`` that stores an output column with the engine's bound
        type (the domain array itself) is compared uncast."""
        if self.dialect != Dialect.POSTGRES or not ref_expr_or_col:
            return expr
        if stored_col is not None and self._bound_output_type(_unquote_ident(stored_col, dialect=self.dialect)):
            return expr
        c_def = self._lookup_col_def(ref_expr_or_col)
        if c_def is None and self._is_simple_col_ref(ref_expr_or_col):
            c_def = self._lookup_col_def(self._group_col_alias(ref_expr_or_col))
        if c_def is None:
            return expr
        base_dt, _ = self._pg_split_type_and_collation(c_def.data_type)
        base_dt = base_dt.strip()
        if base_dt.endswith("[]"):
            return f"CAST(({expr}) AS {base_dt})"
        return expr

    def _pg_offset_order_expr(self, col_name: str, col_type: str, pos: int) -> str:
        """Order-by key for offset-batch backfill. PostgreSQL types without a
        default btree ordering operator (json, xml, geometric types, xid, and
        arrays thereof) cannot appear bare in ORDER BY; cast via ROW(...)::text."""
        if self.dialect != Dialect.POSTGRES or not col_type:
            return str(pos)
        clean = split_array_suffix(split_trailing_collate(col_type, Dialect.POSTGRES)[0], Dialect.POSTGRES)[0]
        tt = parse_type_text(clean, Dialect.POSTGRES)
        head = tt.head_tokens if tt is not None else ()
        if (
            len(head) > 2
            and head[0].token_type != SQLGlotTokenType.IDENTIFIER
            and head[0].text.upper() == "PG_CATALOG"
            and head[1].token_type == SQLGlotTokenType.DOT
            and head[1].start == head[0].end + 1 == head[2].start - 1
        ):
            clean = clean[head[1].end + 1 :]
        base = type_base_upper(clean, Dialect.POSTGRES)
        if base in (
            "JSON",
            "XML",
            "POINT",
            "LINE",
            "LSEG",
            "BOX",
            "PATH",
            "POLYGON",
            "CIRCLE",
            "XID",
            "CID",
            "JSONPATH",
            "TXID_SNAPSHOT",
            "PG_SNAPSHOT",
            "ACLITEM",
            "REFCURSOR",
            "GTSVECTOR",
        ):
            return f"ROW(__mv_init.{self._q(col_name)})::pg_catalog.text"
        return str(pos)

    @classmethod
    def _pg_type_supports_collation(cls, data_type: str) -> bool:
        """Whether a PostgreSQL storage type accepts a column-level COLLATE clause."""
        clean = split_trailing_collate(data_type, Dialect.POSTGRES)[0]
        elem = split_array_suffix(clean, Dialect.POSTGRES)[0]
        base = type_base_upper(elem, Dialect.POSTGRES)
        return base in (
            "TEXT",
            "VARCHAR",
            "CHARACTER VARYING",
            "CHAR",
            "CHARACTER",
            "BPCHAR",
            "NCHAR",
            "NAME",
            "CITEXT",
        )

    @classmethod
    def _pg_type_has_signed_zero(cls, data_type: str) -> bool:
        """Whether a PostgreSQL floating-point type (or array thereof) has
        distinct signed zeros (``-0.0`` vs ``0.0``) that compare equal."""
        if not data_type or not data_type.strip():
            return False
        ref = pg_type_ref(data_type)
        return ref is not None and ref.words in ("REAL", "FLOAT4", "FLOAT8", "DOUBLE PRECISION", "FLOAT")

    def _pg_expr_has_signed_zero(self, expr: str) -> bool:
        """Whether a PostgreSQL expression's type (or underlying domain/array
        type) is floating-point and therefore signed-zero-sensitive."""
        if self.dialect != Dialect.POSTGRES or not expr or not expr.strip():
            return False
        c_def = self._lookup_col_def(expr)
        if c_def is not None:
            dt = self._normalize_dialect_type(c_def.data_type)
        else:
            dt = self._infer_expr_storage_type(
                SelectItem(raw_expr=expr, alias="__mv_g", is_aggregate=False)
            )
            dt = self._normalize_dialect_type(dt)
        return self._pg_type_has_signed_zero(dt)

    @classmethod
    def _pg_type_has_variable_numeric_scale(cls, data_type: str) -> bool:
        """Whether a PostgreSQL type string can store equal values with
        different display representations (unconstrained ``NUMERIC`` / ``NUMERIC[]``,
        ``NUMRANGE`` / ``NUMMULTIRANGE``, or unconstrained ``BPCHAR`` / ``BPCHAR[]``
        where trailing spaces compare equal yet display differently).
        Fixed-scale ``NUMERIC(p, s)`` and fixed-width ``CHAR(n)`` return False."""
        if not data_type or not data_type.strip():
            return False
        clean = split_trailing_collate(data_type, Dialect.POSTGRES)[0]
        elem, brackets = split_array_suffix(clean, Dialect.POSTGRES)
        is_array = bool(brackets)
        dt_u = collapse_type_spacing(elem, Dialect.POSTGRES).upper()
        # PostgreSQL 15 format_type('bpchar[]', -1) returns 'character[]'.
        return dt_u in ("NUMERIC", "DECIMAL", "DEC", "NUMRANGE", "NUMMULTIRANGE", "BPCHAR") or (
            is_array and dt_u == "CHARACTER"
        )

    def _pg_expr_has_variable_numeric_scale(self, expr: str) -> bool:
        """Whether a PostgreSQL expression's type can store equal values with
        different display scales (e.g. unconstrained ``NUMERIC`` 1.0 vs 1.00,
        domains over unconstrained ``NUMERIC``, ``NUMERIC[]``/``NUMERIC[][]``,
        ``NUMRANGE``/``NUMRANGE[]``, ``NUMMULTIRANGE``). Fixed-scale
        ``NUMERIC(p, s)`` returns False."""
        if self.dialect != Dialect.POSTGRES or not expr or not expr.strip():
            return False
        c_def = self._lookup_col_def(expr)
        if c_def is not None:
            dt = self._normalize_dialect_type(c_def.data_type)
        else:
            dt = self._infer_expr_storage_type(
                SelectItem(raw_expr=expr, alias="__mv_g", is_aggregate=False)
            )
        return self._pg_type_has_variable_numeric_scale(dt)

    def _minmax_result_type(self, arg_type: str, arg_expr: Optional[str] = None) -> str:
        """MIN/MAX result type for an argument type.

        PostgreSQL's MIN/MAX are declared over unmodified base types, so the
        result drops the argument's type modifier and character types resolve
        to their aggregate's type while preserving collation: numeric(12,3) ->
        numeric, varchar(10) [COLLATE c] -> text [COLLATE c], char(5)
        [COLLATE c] -> bpchar [COLLATE c], name -> text COLLATE "C",
        timestamp(0) -> timestamp. MySQL/MariaDB and SQLite keep the argument
        type.
        """
        if (self.raw_view.has_cte or self.raw_view.has_subquery_in_from) and not (
            self.dialect == Dialect.MYSQL
            and (
                self._reads_recursive_cte(arg_expr)
                or self._reads_setop_cte_or_derived(arg_expr)
            )
        ):
            arg_type = self._mysql_derived_minmax_type(arg_type)
        if self.dialect != Dialect.POSTGRES:
            return arg_type
        type_part, coll_tail = split_trailing_collate(arg_type, Dialect.POSTGRES)
        explicit_coll = self._extract_pg_explicit_collation(arg_expr)
        if explicit_coll:
            coll_tail = explicit_coll
        elif not coll_tail and arg_expr:
            inferred_coll = self._infer_pg_expr_collation(arg_expr)
            if inferred_coll:
                coll_tail = inferred_coll
        elem_raw, brackets = split_array_suffix(type_part, Dialect.POSTGRES)
        if brackets:
            if has_quoted_identifier(elem_raw, Dialect.POSTGRES):
                return f"{elem_raw}{brackets}{coll_tail}"
            elem_base = type_base_upper(elem_raw, Dialect.POSTGRES)
            # PostgreSQL MIN/MAX(anyarray) is polymorphic over the array type
            # and drops element typmods (e.g. VARCHAR(20)[] -> VARCHAR[],
            # CHAR(3)[] -> BPCHAR[], NUMERIC(10,2)[] -> NUMERIC[]).
            arr_map = {
                "NUMERIC": "NUMERIC",
                "DECIMAL": "NUMERIC",
                "DEC": "NUMERIC",
                "VARCHAR": "VARCHAR",
                "CHARACTER VARYING": "VARCHAR",
                "CHAR": "BPCHAR",
                "CHARACTER": "BPCHAR",
                "BPCHAR": "BPCHAR",
                "NCHAR": "BPCHAR",
                "TIMESTAMP": "TIMESTAMP",
                "TIMESTAMP WITHOUT TIME ZONE": "TIMESTAMP",
                "TIMESTAMPTZ": "TIMESTAMPTZ",
                "TIMESTAMP WITH TIME ZONE": "TIMESTAMPTZ",
                "TIME": "TIME",
                "TIME WITHOUT TIME ZONE": "TIME",
                "TIMETZ": "TIMETZ",
                "TIME WITH TIME ZONE": "TIMETZ",
            }
            if elem_base in arr_map:
                res_arr = f"{arr_map[elem_base]}{brackets}"
                return f"{res_arr}{coll_tail}" if coll_tail and self._pg_type_supports_collation(res_arr) else res_arr
            if elem_base.startswith("INTERVAL"):
                return f"INTERVAL{brackets}"
            return f"{type_part}{coll_tail}" if coll_tail and self._pg_type_supports_collation(type_part) else type_part
        base = type_base_upper(type_part, Dialect.POSTGRES)
        if base in ("NUMERIC", "DECIMAL", "DEC"):
            return "NUMERIC"
        if base == "NAME":
            # PostgreSQL NAME has intrinsic collation "C", which MIN/MAX(name)
            # preserves on its TEXT result unless overridden by an explicit COLLATE.
            return f"TEXT{coll_tail}" if coll_tail else 'TEXT COLLATE "C"'
        if base in ("VARCHAR", "CHARACTER VARYING", "TEXT"):
            return f"TEXT{coll_tail}"
        if base in ("CHAR", "CHARACTER", "BPCHAR", "NCHAR"):
            return f"BPCHAR{coll_tail}"
        if base in ("TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE"):
            return "TIMESTAMP"
        if base in ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE"):
            return "TIMESTAMPTZ"
        if base in ("TIME", "TIME WITHOUT TIME ZONE"):
            return "TIME"
        if base in ("TIMETZ", "TIME WITH TIME ZONE"):
            return "TIMETZ"
        if base.startswith("INTERVAL"):
            return "INTERVAL"
        return f"{type_part}{coll_tail}" if coll_tail and self._pg_type_supports_collation(type_part) else arg_type

    def _operand(self, expr: str) -> str:
        """``expr`` as the operand of a postfix or infix operator (``IS NULL``, ``<=>``): parenthesized when its
        top node is an operator of lower precedence (``NOT x IS NULL`` is ``NOT (x IS NULL)``, ``a OR b <=> c`` is
        ``a OR (b <=> c)``), or when sqlglot cannot read it; a column, literal or call is left as written."""
        try:
            node = sqlglot.parse_one(expr, read=_sqlglot_dialect(self.dialect))
        except sqlglot.errors.SqlglotError:
            return f"({expr})"
        return f"({expr})" if isinstance(node, (sqlglot_exp.Binary, sqlglot_exp.Unary, sqlglot_exp.Predicate)) else expr

    def _null_safe_eq(self, left_expr: str, right_expr: str, is_nullable: bool = True) -> str:
        if not is_nullable:
            return f"{left_expr} = {right_expr}"
        if self.dialect == Dialect.SQLITE:
            return f"{left_expr} IS {right_expr}"
        elif self.dialect == Dialect.POSTGRES:
            return f"{left_expr} IS NOT DISTINCT FROM {right_expr}"
        elif self.dialect == Dialect.MYSQL:
            return f"{left_expr} <=> {right_expr}"
        return f"{left_expr} IS {right_expr}"

    def _bitwise_xor_sql(self, a: str, b: str) -> str:
        if self.dialect == Dialect.POSTGRES:
            return f"({a} # {b})"
        elif self.dialect == Dialect.MYSQL:
            return f"({a} ^ {b})"
        return f"(({a} | {b}) - ({a} & {b}))"

    def _canonical_group_pk_type(self) -> str:
        if self.dialect == Dialect.MYSQL:
            return "VARCHAR(512) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
        return "TEXT"

    _MYSQL_KEY_DECIMAL_TYPES = frozenset({sqlglot_exp.DataType.Type.DECIMAL, sqlglot_exp.DataType.Type.UDECIMAL})
    _MYSQL_KEY_APPROX_TYPES = frozenset(
        {sqlglot_exp.DataType.Type.FLOAT, sqlglot_exp.DataType.Type.DOUBLE, sqlglot_exp.DataType.Type.UDOUBLE}
    )
    # sqlglot's MySQL dialect reads TIMESTAMP as TIMESTAMPTZ (an absolute instant).
    _MYSQL_KEY_INSTANT_TYPES = frozenset(
        {
            sqlglot_exp.DataType.Type.TIMESTAMP,
            sqlglot_exp.DataType.Type.TIMESTAMPTZ,
            sqlglot_exp.DataType.Type.TIMESTAMPLTZ,
        }
    )

    def _group_key_output_types(self) -> Optional[Tuple[Optional[str], ...]]:
        """MySQL/MariaDB: the view-output type of each group key, aligned with
        ``_effective_group_by_exprs``: the type its backing column is declared with
        (``None`` where it is not modelled). A UNION ALL aggregate supplies the
        types widened across its branches (``LogicalIR.group_key_types``), because
        each branch's own column type is not the type the view groups in. None on
        the other engines (their key texts do not take types)."""
        if self.dialect != Dialect.MYSQL:
            return None
        override = self._group_key_types_override
        if override is not None:
            return override
        out: List[Optional[str]] = []
        for g in self._effective_group_by_exprs:
            c_def = self._lookup_col_def(g)
            if c_def is not None:
                out.append(self._normalize_dialect_type(c_def.data_type))
            else:
                out.append(
                    self._infer_expr_storage_type_or_none(
                        SelectItem(raw_expr=g, alias=self._group_col_alias(g), is_aggregate=False)
                    )
                )
        return tuple(out)

    def _mysql_typed_key_value(self, expr: str, key_type: Optional[str]) -> Optional[str]:
        """MySQL/MariaDB: ``expr`` rewritten so that its character cast is the same
        text exactly when ``GROUP BY`` / ``DISTINCT`` over the key's output type
        ``key_type`` considers two values equal; None when the plain character cast
        already is (integers, dates, bit strings, ...) or the type is unknown.

        ``CAST(... AS CHAR)`` renders a value in the type of the expression it is
        applied to, which differs between the branches feeding one key (each UNION
        ALL branch's trigger sees its own column) and does not fold IEEE signed
        zero. So the value is first brought into one representation of the output
        type: exact numerics to ``DECIMAL(65, <output scale>)`` (the output scale
        is the widest branch scale, so the cast never rounds; precision 65 never
        clips), approximate numerics to ``DOUBLE`` plus ``0e0`` (exact widening of
        FLOAT, and ``-0 + 0 = +0`` folds the two zeros), DATETIME/TIME to fractional
        precision 6, and TIMESTAMP to its UNIX epoch at precision 6 (the instant,
        independent of the session time zone the trigger runs in)."""
        if not key_type:
            return None
        try:
            dt = sqlglot_exp.DataType.build(key_type, dialect=_sqlglot_dialect(self.dialect))
        except (sqlglot.errors.SqlglotError, ValueError):
            return None
        t = dt.this
        if t in self._MYSQL_KEY_DECIMAL_TYPES:
            params = dt.expressions
            scale = 0
            if len(params) >= 2 and isinstance(params[1], sqlglot_exp.DataTypeParam):
                try:
                    scale = int(params[1].this.name)
                except ValueError:
                    return None
            return f"CAST({expr} AS DECIMAL(65, {scale}))"
        if t in self._MYSQL_KEY_APPROX_TYPES:
            return f"(({expr}) + 0e0)"
        if t == sqlglot_exp.DataType.Type.DATETIME:
            return f"CAST({expr} AS DATETIME(6))"
        if t == sqlglot_exp.DataType.Type.TIME:
            return f"CAST({expr} AS TIME(6))"
        if t in self._MYSQL_KEY_INSTANT_TYPES:
            return f"CAST(UNIX_TIMESTAMP({expr}) AS DECIMAL(65, 6))"
        return None

    def _canonical_group_pk_expr(
        self,
        group_exprs: Sequence[str],
        *,
        collation_aware: bool = True,
        key_types: Optional[Sequence[Optional[str]]] = None,
    ) -> str:
        """Canonical text of a (nullable) group key, used as the backing table's
        ``__mv_pk``. ``collation_aware`` keys compare like the engine's GROUP BY /
        DISTINCT; without it every distinct representation stays distinct (bag
        projections). ``key_types`` (MySQL/MariaDB, aligned with ``group_exprs``) are
        the view-output types of the keys, used to give equal non-character values
        one text across all the expressions that feed a key (see
        ``_mysql_typed_key_value``)."""
        cleaned_exprs = [self._quote_column_operand(e, quote_table=False) for e in group_exprs]
        if self.dialect == Dialect.SQLITE:
            return " || '|' || ".join(
                self._sqlite_canonical_pk_term(self._sqlite_collation_folded(e) if collation_aware else e)
                for e in cleaned_exprs
            )
        elif self.dialect == Dialect.POSTGRES:
            # Each member goes through the view's canonical-key-text function
            # (_pg_key_text_fn_ddl), so keys equal under their type's equality
            # (NUMERIC 1.0 and 1.00, FLOAT8 0 and -0, ...) get the same text in
            # any session. The planner creates the function with the plan.
            fn = self._pg_key_text_fn()
            self.compile_usage.pg_key_text_fn = True
            pg_parts = []
            for e in cleaned_exprs:
                s = e.strip()
                if s.upper() == "NULL":
                    pg_parts.append("NULL::TEXT")
                elif s.startswith("'") and s.endswith("'"):
                    pg_parts.append(f"{fn}(CAST({e} AS TEXT))")
                else:
                    pg_parts.append(f"{fn}({e})")
            return f"ROW({', '.join(pg_parts)})::TEXT"
        elif self.dialect == Dialect.MYSQL:
            if key_types is not None and len(key_types) != len(cleaned_exprs):
                raise ValueError(
                    f"internal error: {len(key_types)} key types for {len(cleaned_exprs)} group key expressions"
                )
            parts = []
            for i, e in enumerate(cleaned_exprs):
                # Character key: values that compare equal under the expression's
                # collation must share one key text (see _mysql_text_key_part).
                text_part = self._mysql_text_key_part(e) if collation_aware else None
                typed = (
                    self._mysql_typed_key_value(e, key_types[i])
                    if collation_aware and text_part is None and key_types is not None
                    else None
                )
                if text_part is not None:
                    parts.append(text_part)
                elif typed is not None:
                    # A numeric/temporal rendering never contains the '|' separator,
                    # so it needs no length prefix.
                    parts.append(f"IF({self._operand(e)} IS NULL, 'N', CONCAT('V', CAST({typed} AS CHAR CHARACTER SET utf8mb4)))")
                else:
                    parts.append(
                        f"IF({self._operand(e)} IS NULL, 'N', CONCAT('V', OCTET_LENGTH(CAST({e} AS CHAR CHARACTER SET utf8mb4)), ':', CAST({e} AS CHAR CHARACTER SET utf8mb4)))"
                    )
            return f"CONCAT_WS('|', {', '.join(parts)}) COLLATE utf8mb4_bin"
        return " || '|' || ".join(self._sqlite_canonical_pk_term(e) for e in cleaned_exprs)

    def _quote_column_operand(self, expr: str, *, quote_table: bool) -> str:
        """``expr`` with its column name (and, when ``quote_table``, its table qualifier) quoted if it is a bare,
        optionally table-qualified column reference; any other expression stays as written.

        NULL and TRUE/FALSE read as bare words but are keyword values, and CURRENT_DATE is a niladic function: quoting
        them would name a column that does not exist.
        """
        text = expr.strip()
        try:
            node = parse_sql_ast(text, dialect=self.dialect) if text else None
        except (sqlglot.errors.SqlglotError, UnsupportedMaterializedViewError):
            node = None
        if isinstance(node, sqlglot_exp.Column):
            name, table = node.this, node.args.get("table")
            if not (isinstance(name, sqlglot_exp.Identifier) and not name.quoted and _is_plain_ascii_identifier(name.name)):
                return text
            if table is None:
                return self._q(name.name)
            if (
                isinstance(table, sqlglot_exp.Identifier) and not table.quoted and _is_plain_ascii_identifier(table.name)
                and not node.args.get("db")
            ):
                return f"{self._q(table.name) if quote_table else table.name}.{self._q(name.name)}"
            return text
        # A word the parser does not read as a column (``set``, ``end``) is still one, except a keyword value or a
        # niladic function.
        if _is_plain_ascii_identifier(text) and not isinstance(node, (sqlglot_exp.Null, sqlglot_exp.Boolean, sqlglot_exp.Func)):
            return self._q(text)
        return text

    def _group_by_exprs_for_query(
        self,
        group_exprs: Sequence[str],
        include_canonical_pk: bool = True,
        *,
        key_types: Optional[Sequence[Optional[str]]] = None,
    ) -> List[str]:
        def _is_simple_mysql_group_item(g: str) -> bool:
            gs = g.strip()
            toks = _tokenize_sql(gs, read="mysql")
            if len(toks) == 1 and toks[0].token_type == SQLGlotTokenType.STRING:
                return True
            return _is_simple_column_expr(gs, dialect=self.dialect)

        cleaned = [self._quote_column_operand(g, quote_table=True) for g in group_exprs]
        if (
            include_canonical_pk
            and self.dialect == Dialect.MYSQL
            and cleaned
            and any(not _is_simple_mysql_group_item(g) for g in cleaned)
        ):
            return [self._canonical_group_pk_expr(cleaned, key_types=key_types), *cleaned]
        return list(cleaned)

    def _group_col_alias(self, g_expr: str) -> str:
        uall_map = getattr(self, "_uall_grp_alias_map", None)
        if uall_map and g_expr in uall_map:
            return uall_map[g_expr]

        def _col_ref_key(expr: str) -> Optional[Tuple[Optional[int], str]]:
            s = _unwrap_outer_parens(expr.strip(), dialect=self.dialect).strip()
            if not _is_simple_column_expr(s, dialect=self.dialect):
                return None
            parts = _split_top_level(s, ".", dialect=self.dialect)
            if len(parts) >= 2:
                qual_clean = _unquote_ident(parts[-2], dialect=self.dialect).lower()
                col_clean = _unquote_ident(parts[-1], dialect=self.dialect).lower()
                if len(self.view.joins) <= 1:
                    return (0, col_clean)
                for idx, j in enumerate(self.view.joins):
                    if j.alias.lower() == qual_clean:
                        return (idx, col_clean)
                table_hits = [
                    idx
                    for idx, j in enumerate(self.view.joins)
                    if j.table_name.lower() == qual_clean
                ]
                if len(table_hits) == 1:
                    return (table_hits[0], col_clean)
                return (None, f"{qual_clean}.{col_clean}")
            if len(parts) == 1:
                col_clean = _unquote_ident(s, dialect=self.dialect).lower()
                if len(self.view.joins) <= 1:
                    return (0, col_clean)
                owners = [
                    idx
                    for idx, j in enumerate(self.view.joins)
                    if (ts := self._schemas_lower.get(j.table_name.lower())) is not None
                    and any(c.lower() == col_clean for c in ts.columns)
                ]
                if len(owners) == 1:
                    return (owners[0], col_clean)
                return (None, col_clean)
            return None

        g_norm = _unwrap_outer_parens(g_expr.strip(), dialect=self.dialect).strip().lower()
        for it in self.view.select_items:
            if not it.is_aggregate and _unwrap_outer_parens(it.raw_expr.strip(), dialect=self.dialect).strip().lower() == g_norm:
                return it.alias

        g_unw = _unwrap_outer_parens(g_expr.strip(), dialect=self.dialect).strip()
        g_key = _col_ref_key(g_unw) if self._is_simple_col_ref(g_unw) else None
        if g_key is not None:
            for it in self.view.select_items:
                if it.is_aggregate:
                    continue
                it_unw = _unwrap_outer_parens(it.raw_expr.strip(), dialect=self.dialect).strip()
                it_key = _col_ref_key(it_unw) if self._is_simple_col_ref(it_unw) else None
                if it_key is not None and it_key == g_key:
                    return it.alias

        if len(self.view.joins) > 1:
            g_qual_norm = self._qualify_join_expr(g_expr).strip().lower()
            for it in self.view.select_items:
                if not it.is_aggregate and self._qualify_join_expr(it.raw_expr).strip().lower() == g_qual_norm:
                    return it.alias

        if len(self.view.joins) <= 1 and self._is_simple_col_ref(g_expr):
            g_unq = _unquote_ident(g_expr, dialect=self.dialect).lower()
            for it in self.view.select_items:
                if not it.is_aggregate and it.source_col and it.source_col.lower() == g_unq:
                    return it.alias

        # Bounded like the other helper columns: two long group keys sharing a
        # 54-byte prefix would otherwise collide after the engine truncates them.
        if self._is_simple_col_ref(g_expr):
            unq = _unquote_ident(g_expr, dialect=self.dialect)
            if len(_split_top_level(g_expr.strip(), ".", dialect=self.dialect)) > 1 or "." in unq:
                return self._bound_helper_col("__mv_grp_", _sanitize_ident(g_expr))
            return self._bound_helper_col("__mv_grp_", unq)
        return self._bound_helper_col("__mv_grp_", _sanitize_ident(g_expr))

    def _has_nullable_group_col(self) -> bool:
        grp_exprs = self._effective_group_by_exprs
        if not grp_exprs:
            return False
        mode = getattr(self, "_alg_mode", None)
        if mode == "union_all_agg":
            uall_flag = getattr(self, "_uall_has_nullable_grp", None)
            if uall_flag is not None:
                return bool(uall_flag)
            return True
        seen_aliases: Set[str] = set()
        for g in grp_exprs:
            c_def = (
                (self._lookup_col_def(self._qualify_join_expr(g)) or self._lookup_col_def(g))
                if mode == "join"
                else self._lookup_col_def(g)
            )
            if c_def is None or not c_def.not_null:
                return True
            al = self._group_col_alias(g).lower()
            if al in seen_aliases:
                return True
            seen_aliases.add(al)
        return False

    def _tier1_pk_cols(self) -> List[str]:
        grp_exprs = self._effective_group_by_exprs
        if not grp_exprs:
            return ["__mv_global_id"]
        if self._has_nullable_group_col() and not self._pg_use_native_nnd_key():
            return ["__mv_pk"]
        return list(dict.fromkeys(self._group_col_alias(g) for g in grp_exprs))

    def _rewrite_expr_for_record(self, expr: str, record_prefix: Optional[str]) -> str:
        """Qualify the base table's column names in ``expr`` with ``record_prefix``.

        A token rewrite, valid only for an expression of the view's own row: it cannot tell a subquery's
        columns from the base table's. The planner never routes an expression holding a subquery to an
        incremental strategy that gets here (``_has_subquery_ast``)."""
        base_t = self.view.base_table
        base_alias = self.view.joins[0].alias if self.view.joins else base_t
        quals_lower = {q.lower() for q in (base_t, base_alias) if q}
        col_names_lower = (
            {c.lower(): c for c in self.primary_schema.columns}
            if self.primary_schema
            else {}
        )
        try:
            toks = _tokenize_sql(expr, read=_sqlglot_dialect(self.dialect))
        except Exception:
            return expr
        out: List[str] = []
        i = 0
        n = len(toks)
        cursor = 0
        paren_depth = 0
        # Stack of (cast_paren_depth, in_type_region) so type names inside
        # CAST(... AS <type>) are never rewritten as table columns.
        cast_stack: List[List[Any]] = []
        while i < n:
            tk = toks[i]
            if tk.token_type == SQLGlotTokenType.L_PAREN:
                paren_depth += 1
                if i > 0 and toks[i - 1].text.upper() == "CAST":
                    cast_stack.append([paren_depth, False])
                i += 1
                continue
            if tk.token_type == SQLGlotTokenType.R_PAREN:
                if cast_stack and cast_stack[-1][0] == paren_depth:
                    cast_stack.pop()
                if paren_depth > 0:
                    paren_depth -= 1
                i += 1
                continue
            if (
                tk.token_type == SQLGlotTokenType.ALIAS
                or tk.text.upper() == "AS"
            ) and cast_stack and cast_stack[-1][0] == paren_depth:
                cast_stack[-1][1] = True
                i += 1
                continue
            if cast_stack and cast_stack[-1][1]:
                i += 1
                continue
            # Never rewrite collation names after COLLATE (`COLLATE "C"` or `COLLATE pg_catalog."C"`).
            if tk.text.upper() == "COLLATE" and tk.token_type != SQLGlotTokenType.IDENTIFIER:
                i += 1
                if i < n and _is_word_or_ident_token(toks[i]):
                    i += 1
                    if i + 1 < n and toks[i].token_type == SQLGlotTokenType.DOT and _is_word_or_ident_token(toks[i + 1]):
                        i += 2
                continue
            # Never rewrite PostgreSQL `::type` targets (including `::schema.type` and multi-word types).
            if tk.token_type == SQLGlotTokenType.DCOLON:
                i += 1
                if i < n and _is_word_or_ident_token(toks[i]):
                    i += 1
                    if i + 1 < n and toks[i].token_type == SQLGlotTokenType.DOT and _is_word_or_ident_token(toks[i + 1]):
                        i += 2
                continue
            is_preceded_by_dot = i > 0 and toks[i - 1].token_type == SQLGlotTokenType.DOT
            if (
                not is_preceded_by_dot
                and _is_word_or_ident_token(tk)
                and i + 4 < n
                and toks[i + 1].token_type == SQLGlotTokenType.DOT
                and _is_word_or_ident_token(toks[i + 2])
                and toks[i + 3].token_type == SQLGlotTokenType.DOT
                and _is_word_or_ident_token(toks[i + 4])
                and not (
                    i + 5 < n
                    and toks[i + 5].token_type in (SQLGlotTokenType.L_PAREN, SQLGlotTokenType.DOT)
                )
            ):
                t_unq = toks[i + 2].text.lower()
                c_unq = toks[i + 4].text.lower()
                actual_c = col_names_lower[c_unq] if c_unq in col_names_lower else toks[i + 4].text
                if t_unq in quals_lower:
                    if tk.start > cursor:
                        out.append(expr[cursor:tk.start])
                    q_actual = (
                        '"' + actual_c.replace('"', '""') + '"'
                        if self.dialect == Dialect.POSTGRES and actual_c != actual_c.strip()
                        else self._q(actual_c)
                    )
                    if record_prefix:
                        out.append(f"{record_prefix}.{q_actual}")
                    else:
                        out.append(f"{self._q(toks[i + 2].text)}.{q_actual}")
                    cursor = toks[i + 4].end + 1
                    i += 5
                    continue
            if (
                not is_preceded_by_dot
                and _is_word_or_ident_token(tk)
                and i + 2 < n
                and toks[i + 1].token_type == SQLGlotTokenType.DOT
                and _is_word_or_ident_token(toks[i + 2])
                and not (
                    i + 3 < n
                    and toks[i + 3].token_type == SQLGlotTokenType.L_PAREN
                )
            ):
                q_unq = tk.text.lower()
                c_unq = toks[i + 2].text.lower()
                actual_c = col_names_lower[c_unq] if c_unq in col_names_lower else toks[i + 2].text
                if q_unq in quals_lower:
                    if tk.start > cursor:
                        out.append(expr[cursor:tk.start])
                    q_actual = (
                        '"' + actual_c.replace('"', '""') + '"'
                        if self.dialect == Dialect.POSTGRES and actual_c != actual_c.strip()
                        else self._q(actual_c)
                    )
                    if record_prefix:
                        out.append(f"{record_prefix}.{q_actual}")
                    else:
                        out.append(f"{self._q(tk.text)}.{q_actual}")
                    cursor = toks[i + 2].end + 1
                    i += 3
                    continue
            if _is_word_or_ident_token(tk):
                is_after_dot = (i > 0 and toks[i - 1].token_type == SQLGlotTokenType.DOT)
                is_before_dot = (i + 1 < n and toks[i + 1].token_type == SQLGlotTokenType.DOT)
                is_fn_call = (
                    tk.token_type != SQLGlotTokenType.IDENTIFIER
                    and i + 1 < n
                    and toks[i + 1].token_type == SQLGlotTokenType.L_PAREN
                )
                if not is_after_dot and not is_before_dot and not is_fn_call:
                    w_low = tk.text.lower()
                    # SQLite's rowid is a column of the maintained source although no schema lists it.
                    if w_low in col_names_lower or self._is_implicit_sqlite_rowid(w_low):
                        actual_c = col_names_lower[w_low] if w_low in col_names_lower else w_low
                        q_actual = (
                            '"' + actual_c.replace('"', '""') + '"'
                            if self.dialect == Dialect.POSTGRES and actual_c != actual_c.strip()
                            else self._q(actual_c)
                        )
                        if tk.start > cursor:
                            out.append(expr[cursor:tk.start])
                        if record_prefix:
                            out.append(f"{record_prefix}.{q_actual}")
                        else:
                            out.append(q_actual)
                        cursor = tk.end + 1
                        i += 1
                        continue
                    elif tk.token_type == SQLGlotTokenType.IDENTIFIER:
                        if tk.start > cursor:
                            out.append(expr[cursor:tk.start])
                        out.append(
                            quote_sql_identifier(
                                tk.text,
                                self.dialect,
                                force=(self.dialect == Dialect.POSTGRES),
                                allow_qualified=False,
                            )
                        )
                        cursor = tk.end + 1
                        i += 1
                        continue
            i += 1
        if cursor < len(expr):
            out.append(expr[cursor:])
        rewritten = "".join(out)
        if self.dialect == Dialect.SQLITE and record_prefix and record_prefix.upper() in ("OLD", "NEW"):
            return self._sqlite_exact_row_comparisons(rewritten, record_prefix)
        return rewritten

    def _sqlite_exact_row_comparisons(self, expr: str, record_prefix: str, schema: Optional[TableSchema] = None) -> str:
        """``expr`` (over the trigger row) with its comparisons rewritten to compare as the table's columns do: a trigger
        row has no column affinity, so ``NEW.g = 5`` would be false for a TEXT column holding '5' where ``g = 5`` is
        true (``sqlite_trigger_affinity``). ``schema`` is the table the row is of (default: the view's base table)."""
        schema = schema or self.primary_schema
        columns = {
            name.lower(): (_sqlite_column_affinity(col.data_type, schema is not None and schema.strict), (col.effective_collation or "BINARY").upper())
            for name, col in (schema.columns.items() if schema else ())
        }
        prefix = record_prefix.lower()

        def carried(column: sqlglot_exp.Column) -> Optional[CarriedColumn]:
            if column.table.lower() != prefix:
                return None
            name = column.name.lower()
            found = columns.get(name) or (("INTEGER", "BINARY") if self._is_implicit_sqlite_rowid(name) else None)
            return None if found is None else CarriedColumn(found[0], "NONE", found[1])

        return self._exact_comparisons_or_refusal(expr, carried, f"a column of {self.view.base_table!r}")

    def _exact_comparisons_or_refusal(
        self, expr: str, carried: Carried, what: str, condition: bool = False, row_name: Optional[str] = None
    ) -> str:
        try:
            return exact_comparisons(expr, carried, condition, row_name)
        except ExpressionTooLarge as exc:
            raise UnsupportedMaterializedViewError(
                f"View {self.logical_view_name!r}: an operand of a comparison of {what} is too large to be converted: "
                f"{str(exc)[:120]!r}. Converting an operand as the original view's column does repeats it, and a "
                f"comparison inside an operand is repeated with it (five times per level of nesting), so the "
                f"maintenance SQL would grow without bound. "
                f"Remedy: move the inner expression into a generated column of the table, so that the comparison "
                f"compares a column."
            ) from exc
        except UnfaithfulReading as exc:
            raise UnsupportedMaterializedViewError(
                f"View {self.logical_view_name!r}: the maintenance must edit a comparison of {what}, and sqlglot, which "
                f"reads the view, does not read its expression as SQLite does: {exc}. Editing its tree would not edit the "
                f"expression the engine evaluates. Remedy: write the grouping of the operators with parentheses, as in "
                f"``(a = x) BETWEEN 0 AND 9`` (they change nothing for SQLite), or move the expression into a generated "
                f"column, so that the comparison compares a column."
            ) from exc
        except EmptyListTest as exc:
            raise UnsupportedMaterializedViewError(
                f"View {self.logical_view_name!r}: the test {exc} of {what} is read as a test of truth by SQLite 3.46 and as "
                f"a comparison with the value of the list's operand by SQLite 3.54 when that holds a function call (an "
                f"aggregate is one), and the maintenance cannot tell which operand it reads. "
                f"Remedy: write the test of truth, {exc.remedy}."
            ) from exc
        except AffinityUnresolved as exc:
            raise UnsupportedMaterializedViewError(
                f"View {self.logical_view_name!r}: a comparison of {what} with {exc} needs the affinity of that "
                f"operand, which is not known without running the query, and what the maintenance compares has none "
                f"of its own. Remedy: "
                + (
                    f"write the comparisons out, {exc.remedy} (each value is then compared as ``=`` compares it)."
                    if exc.remedy
                    else "compare with a literal, a column of the same table or CAST(... AS <type>)."
                )
            ) from exc

    _STRICT_INT_BASE_TYPES: frozenset[str] = frozenset(
        {
            "TINYINT",
            "SMALLINT",
            "MEDIUMINT",
            "INT",
            "INTEGER",
            "BIGINT",
            "INT1",
            "INT2",
            "INT3",
            "INT4",
            "INT8",
            "SMALLSERIAL",
            "SERIAL",
            "BIGSERIAL",
            "SERIAL2",
            "SERIAL4",
            "SERIAL8",
        }
    )

    @classmethod
    def _is_strict_integer_type(cls, data_type: str) -> bool:
        """True only for exact integer column types (never INTERVAL, POINT, arrays, or ranges)."""
        shape = _simple_type_shape((data_type or "").upper(), Dialect.SQLITE)
        if shape is None or (shape[2] is not None and len(shape[2]) != 1):
            return False
        if any(w not in ("UNSIGNED", "SIGNED", "ZEROFILL") for w in shape[1]):
            return False
        return shape[0] in cls._STRICT_INT_BASE_TYPES

    def _is_implicit_sqlite_rowid(self, col_name: Optional[str]) -> bool:
        if self.dialect != Dialect.SQLITE or not col_name:
            return False
        low = col_name.lower()
        if low not in ("rowid", "_rowid_", "oid"):
            return False
        ts = self.primary_schema
        return ts is None or all(c.lower() != low for c in ts.columns)

    def _named_implicit_rowids(self) -> Tuple[str, ...]:
        """The SQLite implicit rowid names (`rowid`, `_rowid_`, `oid`) the view spells as a column."""
        if self.dialect != Dialect.SQLITE:
            return ()
        root = parse_sql_ast(self.view.raw_select_sql, dialect=self.dialect)
        return tuple(sorted({c.name.lower() for c in root.find_all(sqlglot_exp.Column)} & {"rowid", "_rowid_", "oid"}))

    def _quote_pk_range_col(self, col_name: str) -> str:
        if self._is_implicit_sqlite_rowid(col_name):
            return col_name.lower()
        return self._q(col_name)

    def _resolve_pk_range_column(
        self,
        *,
        allow_sqlite_rowid: bool = True,
        require_non_composite_for_rowid: bool = False,
    ) -> Optional[str]:
        """Return the single non-null exact-integer column suitable for pk_range_fold
        backfill and watermark trigger gating, or None when pk_range_fold is unsafe."""
        ts = self.primary_schema
        if ts is None:
            return "rowid" if (allow_sqlite_rowid and self.dialect == Dialect.SQLITE) else None
        pk_defs = [c for c in ts.columns.values() if c.primary_key]
        if len(pk_defs) == 1:
            pk_c = pk_defs[0]
            if self.dialect == Dialect.SQLITE:
                # On SQLite, non-STRICT INT/BIGINT/WITHOUT ROWID PKs only have
                # integer affinity and accept REAL (2.5) or TEXT ('abc'), which
                # would truncate or raise ValueError during pk_range_fold.
                # Only a true INTEGER PRIMARY KEY rowid alias, or a NOT NULL
                # integer PK on a STRICT table, is guaranteed 64-bit integer.
                if pk_c.is_rowid_alias or (
                    ts.strict and pk_c.not_null and self._is_strict_integer_type(pk_c.data_type)
                ):
                    return pk_c.name
            else:
                # PostgreSQL and MySQL/MariaDB enforce NOT NULL and strict
                # integer typing on single-column integer PRIMARY KEY columns.
                if self._is_strict_integer_type(pk_c.data_type):
                    return pk_c.name
        if (
            allow_sqlite_rowid
            and self.dialect == Dialect.SQLITE
            and not ts.without_rowid
            and (not require_non_composite_for_rowid or len(pk_defs) <= 1)
        ):
            user_cols_lower = {c.lower() for c in ts.columns}
            for alias in ("rowid", "_rowid_", "oid"):
                if alias not in user_cols_lower:
                    return alias
        return None

    def _referenced_columns_for_table(self, table_name: str) -> List[str]:
        """The columns of ``table_name`` an UPDATE of which can change the
        view: those named like a column the engine reports read (of any
        table the view reads: a superset), every column where the engine does
        not report them all (or offline), and every column of a table read
        with no column named (its updates are then skipped only when no
        column changes)."""
        ts = self._schemas_lower.get(table_name.lower())
        if not ts:
            return []
        read = self.view.engine_read_columns
        found = [c for c in ts.columns if read is not None and c.lower() in read]
        return found if found else list(ts.columns.keys())

