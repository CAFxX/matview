#!/usr/bin/env python3
"""Ratchet guard: no regex / ad-hoc string parsing of SQL inside ``matview/``.

OWNER STANDING ORDER: never parse or inspect SQL text (queries, view
definitions, expressions, DDL, generated SQL) with regular expressions or
ad-hoc string searching/splitting. Use sqlglot instead: ``parse_sql_ast`` /
``parse_view_ast``, ``exp`` node walking, and the sqlglot tokenizer when
tokens are needed. Generated SQL is built through sqlglot expressions or
structured templates, never post-processed by regex or ``str.replace``.

What this test enforces (statically, with Python's ``ast`` module, no import
of ``matview``):

* Every use of the ``re`` (or third-party ``regex``) module in ``matview/``:
  imports, ``re.<anything>`` attribute uses, names imported from ``re``, and
  method calls on module-level patterns compiled with ``re.compile``.
* String-method inspection of SQL-typed text where detectable: ``.split``,
  ``.find``, ``.index``, ``.replace``, ``.startswith`` ... and ``in`` /
  ``not in`` membership whose receiver/container is a name that denotes SQL
  text (``sql``, ``query``, ``ddl``, ``definition``, ``statement`` ...),
  looking through ``.upper()`` / ``.lower()`` / ``.strip()`` chains.

Each site is counted per (file, enclosing function, kind) and compared with
the explicit RATCHET allowlist below. A new site, or a count above the
allowlisted one, fails with a pointer to the standing order. A count below the
allowlisted one also fails, so the allowlist is shrunk in the same change that
removes a site: the allowlist may only shrink, never grow.

Every allowlist entry is classified:

* ``SQL`` -- SQL-PARSING (touches SQL text in any way, including building
  identifiers or SQL by regex substitution). Scheduled for removal by the
  "no regex SQL parsing" initiative in ``TODO.md``.
* ``NON_SQL`` -- legitimately not SQL (engine version strings, env var names,
  Python identifiers ...). Must carry a one-line justification.

The heuristic for SQL-typed strings cannot see every string, so reviewers
must still reject ad-hoc SQL string inspection the guard misses (see the PR
review checklist in ``AGENTS.md``).
"""

from __future__ import annotations

import ast
import collections
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT / "matview"

STANDING_ORDER = (
    "OWNER STANDING ORDER (AGENTS.md, 'No regex SQL parsing'): do not parse or "
    "inspect SQL with regexes or ad-hoc string searching/splitting. Use sqlglot "
    "(parse_sql_ast / parse_view_ast, exp node walking, the sqlglot tokenizer) "
    "and build generated SQL through sqlglot expressions or structured templates."
)

REGEX_MODULES = frozenset({"re", "regex"})

# str methods that search, split or rewrite text.
STR_METHODS = frozenset(
    {
        "split",
        "rsplit",
        "splitlines",
        "partition",
        "rpartition",
        "find",
        "rfind",
        "index",
        "rindex",
        "count",
        "replace",
        "startswith",
        "endswith",
        "removeprefix",
        "removesuffix",
    }
)
# Calls looked through when deciding what a receiver denotes.
TRANSPARENT_METHODS = frozenset({"upper", "lower", "casefold", "strip", "lstrip", "rstrip"})
# Lower-cased identifier fragments that denote SQL text.
SQL_NAME_FRAGMENTS = (
    "sql",
    "query",
    "ddl",
    "dml",
    "definition",
    "statement",
    "stmt",
    "clause",
    "predicate",
    "raw",
    "expr",
    "tmpl",
    "template",
    "data_type",
)
# Suffixes that denote parsed sqlglot trees, not text (``query_ast.find``).
AST_NAME_SUFFIXES = ("ast", "node", "nodes", "tree", "exp", "expression", "expressions")
# Keywords whose presence in a literal receiver marks it as SQL text.
SQL_KEYWORDS = ("SELECT ", "INSERT ", "UPDATE ", "DELETE ", "CREATE ", " FROM ", " WHERE ", "TRIGGER")
# re attributes that are flags/types rather than matching operations.
REGEX_NON_OPERATIONS = frozenset(
    {"I", "IGNORECASE", "S", "DOTALL", "M", "MULTILINE", "X", "VERBOSE", "A", "ASCII", "Pattern", "Match"}
)


def _identifier(node: ast.AST) -> str | None:
    """Return the identifier a receiver denotes, looking through case/strip calls."""
    while True:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in TRANSPARENT_METHODS
        ):
            node = node.func.value
            continue
        if isinstance(node, ast.Subscript):
            node = node.value
            continue
        break
    if isinstance(node, ast.Call):
        # A call result is named after the callee: ``x.sql(...)``, ``render_sql(...)``.
        node = node.func
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _identifier_plain(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _literal_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    return None


def _is_sql_text(node: ast.AST) -> bool:
    literal = _literal_text(node)
    if literal is not None:
        upper = literal.upper()
        return any(keyword in upper for keyword in SQL_KEYWORDS)
    name = _identifier(node)
    if name is None:
        return False
    lowered = name.lower()
    if lowered.endswith(AST_NAME_SUFFIXES):
        return False
    return any(fragment in lowered for fragment in SQL_NAME_FRAGMENTS)


class _Scanner(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.scope: list[str] = []
        self.regex_aliases: set[str] = set()
        self.regex_names: set[str] = set()
        self.compiled: set[str] = set()
        self.sites: collections.Counter[tuple[str, str, str]] = collections.Counter()
        self.lines: dict[tuple[str, str, str], list[int]] = collections.defaultdict(list)

    # -- bookkeeping ------------------------------------------------------
    def _add(self, kind: str, node: ast.AST) -> None:
        key = (self.rel, ".".join(self.scope) or "<module>", kind)
        self.sites[key] += 1
        self.lines[key].append(getattr(node, "lineno", 0))

    def _scoped(self, name: str, node: ast.AST) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scoped(node.name, node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scoped(node.name, node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(node.name, node)

    # -- regex module -----------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name.split(".")[0] in REGEX_MODULES:
                self.regex_aliases.add(alias.asname or alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if (node.module or "").split(".")[0] in REGEX_MODULES:
            for alias in node.names:
                self.regex_names.add(alias.asname or alias.name)
                self._add("re", node)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            isinstance(node.value, ast.Name)
            and node.value.id in self.regex_aliases
            and node.attr not in REGEX_NON_OPERATIONS
        ):
            self._add("re", node)
        elif _identifier_plain(node.value) in self.compiled and not node.attr.startswith("__"):
            # ``_PAT.search(...)`` / ``self._PAT.sub(...)`` on a compiled pattern.
            self._add("re", node)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if (
            node.id in self.regex_names
            and node.id not in REGEX_NON_OPERATIONS
            and isinstance(node.ctx, ast.Load)
        ):
            self._add("re", node)

    # -- str inspection of SQL text -------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in STR_METHODS and _is_sql_text(func.value):
            self._add("str", node)
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)) and _is_sql_text(right):
                if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
                    self._add("str", node)
        self.generic_visit(node)


def _compiled_names(tree: ast.Module, aliases: set[str], names: set[str]) -> set[str]:
    """Names (variables or class attributes) bound to ``re.compile(...)`` anywhere."""
    out: set[str] = set()
    for stmt in ast.walk(tree):
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        is_compile = (
            isinstance(func, ast.Attribute)
            and func.attr == "compile"
            and isinstance(func.value, ast.Name)
            and func.value.id in aliases
        ) or (isinstance(func, ast.Name) and func.id == "compile" and "compile" in names)
        if is_compile:
            for target in targets:
                if isinstance(target, ast.Name):
                    out.add(target.id)
                elif isinstance(target, ast.Attribute):
                    out.add(target.attr)
    return out


def scan(package: Path = PACKAGE) -> tuple[collections.Counter[tuple[str, str, str]], dict]:
    """Return per-(file, function, kind) site counts and their line numbers."""
    total: collections.Counter[tuple[str, str, str]] = collections.Counter()
    lines: dict[tuple[str, str, str], list[int]] = {}
    parsed: list[tuple[str, ast.Module, set[str]]] = []
    compiled_anywhere: set[str] = set()
    for path in sorted(package.rglob("*.py")):
        rel = path.relative_to(package.parent).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        # Pass 1: regex module aliases and module-level compiled patterns.
        aliases: set[str] = set()
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update(
                    a.asname or a.name for a in node.names if a.name.split(".")[0] in REGEX_MODULES
                )
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in REGEX_MODULES:
                names.update(a.asname or a.name for a in node.names)
        compiled_anywhere |= _compiled_names(tree, aliases, names)
        parsed.append((rel, tree, aliases))
    # Pass 2: count. A compiled pattern is tracked in every module that uses
    # (imports) it under the same name.
    for rel, tree, aliases in parsed:
        scanner = _Scanner(rel)
        scanner.regex_aliases = aliases
        scanner.compiled = compiled_anywhere
        scanner.visit(tree)
        total.update(scanner.sites)
        lines.update(scanner.lines)
    return total, lines


# ---------------------------------------------------------------------------
# RATCHET allowlist: (file, function, kind) -> (count, category, justification)
# kind: "re" (regex module use) or "str" (str-method inspection of SQL text).
# category: "SQL" (SQL-PARSING, to be removed) or "NON_SQL" (with justification).
# This table may only shrink. Never add an entry: use sqlglot instead.
# ---------------------------------------------------------------------------
SQL = "SQL"
NON_SQL = "NON_SQL"

ALLOWLIST: dict[tuple[str, str, str], tuple[int, str, str]] = {
    # matview/cli.py
    ('matview/cli.py', 'main._read_sql_arg', 're'): (1, SQL, ''),
    # matview/compiler.py
    ('matview/compiler.py', 'IncrementalViewCompiler._build_compilation_context', 'str'): (1, NON_SQL, 'strips the object-name prefix from a view name, not SQL text'),
    # matview/connectivity.py
    ('matview/connectivity.py', '_format_sa_column_type', 'str'): (5, SQL, ''),
    ('matview/connectivity.py', 'introspect_database_schemas', 're'): (1, SQL, ''),
    ('matview/connectivity.py', 'introspect_sqlite_schemas', 're'): (4, SQL, ''),
    ('matview/connectivity.py', 'introspect_sqlite_schemas', 'str'): (1, SQL, ''),
    ('matview/connectivity.py', 'normalize_sqlalchemy_url', 'str'): (2, NON_SQL, 'inspects a SQLAlchemy connection URL and its query map, not SQL'),
    ('matview/connectivity.py', 'render_parameterized_sql', 'str'): (1, SQL, ''),
    # matview/dialects/base.py
    ('matview/dialects/base.py', 'DialectBaseMixin', 're'): (8, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._avg_native_sum_scale', 're'): (4, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._bounded_ident', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._canonical_group_pk_expr._clean_pk_arg', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type', 're'): (8, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._attach_coll', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._fsp', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._mysql_bin_info', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._mysql_num_kind', 're'): (5, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._mysql_str_info', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._pg_base_token', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._pg_norm_branch_type', 're'): (3, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._common_storage_type._pg_norm_coll_key', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._create_table_ddl', 're'): (9, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._exact_numeric_precision_scale.infer', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._exact_numeric_precision_scale.infer', 'str'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._group_by_exprs_for_query', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._group_by_exprs_for_query._clean_grp', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._group_col_alias', 'str'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._group_key_collation', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_int_expr_shape.shape', 're'): (2, SQL, 'relocated from _mariadb_int_arithmetic_length.shape by a master refactor'),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_int_expr_shape.shape_from_dtype', 're'): (2, SQL, 'relocated from _mysql_group_key_narrow_integer_type.shape by a master refactor'),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type._pg_canonical_arr_elem', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type._pg_strip_arr_elem_mod', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.canonical_type', 're'): (14, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.canonical_type', 'str'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.infer', 're'): (11, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.infer', 'str'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.infer._infer_arr_elem', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.merge', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_ast_expr_storage_type.merge._my_str_w', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_cte_or_subquery_col_type', 'str'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_cte_or_subquery_col_type._infer_relation_branches_col_type', 're'): (3, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_expr_storage_type_or_none', 're'): (16, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_expr_storage_type_or_none', 'str'): (10, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_pg_expr_collation_and_strength._extract_from_dt', 're'): (3, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._infer_pg_expr_collation_and_strength._norm_coll_key', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._is_case_over_int_literals.small_int', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._is_pg_pseudotype', 're'): (4, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._is_strict_integer_type', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._key_col_collate_suffix', 'str'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._key_collation_fallback_reason', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._literal_storage_type', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._minmax_result_type', 're'): (6, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._minmax_result_type', 'str'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_derived_minmax_type', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_group_key_narrow_integer_type.resolved_group_exprs', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_has_timestamp_minmax_groupby', 're'): (4, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_inject_big_result_if_needed', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_widened_minmax_type', 're'): (3, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._mysql_window_minmax_string_type', 're'): (4, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._normalize_dialect_type', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._numeric_precision_scale_from_type', 're'): (10, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_canonical_compare_type', 're'): (7, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_offset_order_expr', 're'): (5, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_refuse_lossy_setop_conversion', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_split_type_and_collation', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_string_result_type', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_string_result_type_from_name', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_type_has_variable_numeric_scale', 're'): (3, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._pg_type_supports_collation', 're'): (4, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._reads_recursive_cte', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._reads_setop_cte_or_derived', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._sqlite_canonical_pk_term', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._sqlite_parse_col_defs', 're'): (4, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._sqlite_row_width_estimate', 're'): (1, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._sqlite_strict_columns', 're'): (2, SQL, ''),
    ('matview/dialects/base.py', 'DialectBaseMixin._sum_result_storage_type', 're'): (6, SQL, ''),
    # matview/dialects/emitters.py
    ('matview/dialects/emitters.py', 'DialectEmitMixin._build_dialect_incremental_populate_sqls', 're'): (6, SQL, ''),
    ('matview/dialects/emitters.py', 'DialectEmitMixin._build_dialect_incremental_populate_sqls', 'str'): (6, SQL, ''),
    ('matview/dialects/emitters.py', 'DialectEmitMixin._build_dialect_incremental_populate_sqls._bound_follow_up_templates', 're'): (1, SQL, ''),
    ('matview/dialects/emitters.py', 'DialectEmitMixin._emit_dialect_triggers_for_table._to_sqlite_values_upsert', 're'): (1, SQL, ''),
    # matview/dialects/mysql.py
    ('matview/dialects/mysql.py', 'MySQLDialectMixin._mariadb_statistical_result_scale', 're'): (4, SQL, ''),
    ('matview/dialects/mysql.py', 'MySQLDialectMixin._mariadb_unreproducible_statistics', 're'): (1, SQL, ''),
    ('matview/dialects/mysql.py', 'MySQLDialectMixin._mysql_untyped_minmax_uses', 're'): (1, SQL, ''),
    # matview/dialects/pg_statement.py
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_collation_guard_ddl', 're'): (1, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_join_stage_table_ddls', 're'): (1, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_probe_queries._combine_with_prefixes', 're'): (2, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_probe_queries._probe_query_output_columns', 'str'): (1, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_rewrite_vgen_expr', 're'): (1, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_signed_rows_sql', 're'): (1, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_signed_rows_sql._select_list', 're'): (4, SQL, ''),
    ('matview/dialects/pg_statement.py', 'PgStatementMaintenanceMixin._pg_stage_sqls_for_table._branch_select', 're'): (1, SQL, ''),
    # matview/dialects/postgres.py
    ('matview/dialects/postgres.py', '<module>', 're'): (4, SQL, ''),
    ('matview/dialects/postgres.py', 'PostgresDialectMixin._enforce_pg_no_pseudotype_outputs._ctx_for_select', 're'): (1, SQL, ''),
    ('matview/dialects/postgres.py', '_pg_is_safe_temporal_literal', 're'): (5, SQL, ''),
    ('matview/dialects/postgres.py', '_pg_normalize_type_str', 're'): (7, SQL, ''),
    # matview/dialects/sqlite.py
    ('matview/dialects/sqlite.py', 'SQLiteDialectMixin._enforce_nonstandard_statistics_refusal', 're'): (1, SQL, ''),
    ('matview/dialects/sqlite.py', 'SQLiteDialectMixin._rewrite_sqlite_total_in_sql', 'str'): (1, SQL, ''),
    ('matview/dialects/sqlite.py', 'SQLiteDialectMixin._sqlite_m2_agg_sql', 're'): (8, SQL, ''),
    # matview/engines.py
    ('matview/engines.py', '<module>', 're'): (1, SQL, ''),
    ('matview/engines.py', '_extract_packaging_and_tuple', 're'): (12, NON_SQL, 'parses engine server version banners (version() output), not SQL'),
    # matview/key_collation.py
    ('matview/key_collation.py', '<module>', 're'): (4, SQL, '2 of the 4 compile MariaDB collation-name patterns (NON_SQL) and share this scope with 2 SQL type-text patterns'),
    ('matview/key_collation.py', '<module>', 'str'): (1, NON_SQL, 'splits a literal word list into a set of function names'),
    ('matview/key_collation.py', 'mysql_collation_has_unsound_weights', 're'): (2, NON_SQL, 'matches MariaDB collation names from the catalog, not SQL text'),
    ('matview/key_collation.py', 'mysql_column_is_character', 're'): (2, SQL, ''),
    # matview/logical_ir.py
    ('matview/logical_ir.py', 'ColumnDef.effective_collation', 're'): (1, SQL, ''),
    ('matview/logical_ir.py', 'MaterializedViewPlan.get_populate_statements', 're'): (3, SQL, ''),
    ('matview/logical_ir.py', 'MaterializedViewPlan.logical_view_name', 'str'): (1, NON_SQL, 'strips the object-name prefix from a view name, not SQL text'),
    ('matview/logical_ir.py', '_normalize_index_column_key', 're'): (3, SQL, ''),
    # matview/maintenance/join.py
    ('matview/maintenance/join.py', '<module>', 're'): (1, SQL, ''),
    ('matview/maintenance/join.py', 'Tier1JoinMixin._compile_tier1_join_algebraic', 're'): (1, SQL, ''),
    ('matview/maintenance/join.py', 'Tier1JoinMixin._compile_tier1_join_algebraic', 'str'): (1, SQL, ''),
    ('matview/maintenance/join.py', 'Tier1JoinMixin._compile_tier1_join_algebraic._substitute_delta_refs', 're'): (2, SQL, ''),
    ('matview/maintenance/join.py', 'Tier1JoinMixin._is_unique_pk_lookup_join._collect_eqs', 're'): (4, SQL, ''),
    # matview/maintenance/single.py
    ('matview/maintenance/single.py', 'Tier1SingleMixin._apply_where_guard_to_stmt', 're'): (3, SQL, ''),
    ('matview/maintenance/single.py', 'Tier1SingleMixin._compile_tier1_algebraic', 're'): (1, SQL, ''),
    ('matview/maintenance/single.py', 'Tier1SingleMixin._compile_tier1_algebraic', 'str'): (1, SQL, ''),
    ('matview/maintenance/single.py', 'Tier1SingleMixin._pg_numeric_scale_is_fixed.fixed', 're'): (3, SQL, ''),
    # matview/maintenance/tier2.py
    ('matview/maintenance/tier2.py', 'Tier2Mixin._tier2_ident_expr', 're'): (1, SQL, ''),
    ('matview/maintenance/tier2.py', 'Tier2Mixin._tier2_typed_null_node', 're'): (1, SQL, ''),
    # matview/maintenance/tier3.py
    ('matview/maintenance/tier3.py', 'Tier3Mixin._compile_tier3_atomic_sync', 'str'): (1, SQL, ''),
    ('matview/maintenance/tier3.py', 'Tier3Mixin._compile_tier3_atomic_sync._parse_and_expand_setop_branches', 're'): (2, SQL, ''),
    # matview/maintenance/union_all_agg.py
    ('matview/maintenance/union_all_agg.py', 'Tier1UnionAllAggMixin._compile_tier1_union_all_agg_with_context', 're'): (5, SQL, ''),
    ('matview/maintenance/union_all_agg.py', 'Tier1UnionAllAggMixin._compile_tier1_union_all_agg_with_context', 'str'): (1, SQL, ''),
    # matview/maintenance/zset.py
    ('matview/maintenance/zset.py', 'Tier1ZSetMixin._projection_row_pk_expr._clean', 're'): (2, SQL, ''),
    ('matview/maintenance/zset.py', 'Tier1ZSetMixin._table_pk_is_nonnull', 're'): (1, SQL, ''),
    # matview/manager.py
    ('matview/manager.py', 'MaterializedViewManager', 're'): (9, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._backfill_incrementally_with_cursor', 'str'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._bulk_refresh', 'str'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._bulk_shadow_swap', 're'): (11, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._bulk_shadow_swap', 'str'): (2, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._bulk_shadow_swap.any_quoting', 're'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._join_source_order_drift', 're'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._make_replace_view_ddl', 're'): (5, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._mysql_maintenance_trigger_first', 're'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._pg_parse_expected_functions', 're'): (7, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._pg_parse_expected_functions', 'str'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._pg_parse_expected_triggers', 're'): (5, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._pg_subscription_targets', 'str'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._repair_view_contents', 'str'): (1, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._sqlite_trigger_order_drift', 're'): (2, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._sqlite_trigger_order_drift.head_and_body', 're'): (3, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager._sqlite_trigger_order_drift.reaches_source', 're'): (2, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager.diff_views', 're'): (8, SQL, ''),
    ('matview/manager.py', 'MaterializedViewManager.drop_view', 're'): (2, SQL, ''),
    ('matview/manager.py', '_definition_digest', 're'): (1, SQL, ''),
    ('matview/manager.py', '_stored_select_sql', 're'): (2, SQL, ''),
    # matview/native_functions.py
    ('matview/native_functions.py', '_all_pg_modelled_function_names', 're'): (1, SQL, ''),
    ('matview/native_functions.py', '_all_pg_modelled_function_names', 'str'): (1, SQL, ''),
    ('matview/native_functions.py', '_modelled_function_names', 're'): (1, SQL, ''),
    ('matview/native_functions.py', '_modelled_function_names', 'str'): (1, SQL, ''),
    # matview/planner.py
    ('matview/planner.py', '<module>', 're'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._auto_backing_extra_index_cols._add_candidate', 're'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._build_all_index_ddls', 're'): (2, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._build_all_index_ddls', 'str'): (1, NON_SQL, 'object-name prefix check on an index name, not SQL text'),
    ('matview/planner.py', 'PlannerMixin._decompose_compound_aggregates_and_having', 'str'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._detect_limitations', 're'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._extract_index_col_base_ident', 're'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._pg_plan_prologue', 're'): (3, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._resolve_effective_group_by_exprs', 're'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._try_unwrap_simple_cte_or_derived_view', 're'): (1, SQL, ''),
    ('matview/planner.py', 'PlannerMixin._try_unwrap_simple_cte_or_derived_view', 'str'): (4, SQL, ''),
    ('matview/planner.py', '_minmax_index_type_blocker', 're'): (3, SQL, ''),
    ('matview/planner.py', '_mysql_key_bytes', 're'): (2, SQL, ''),
    ('matview/planner.py', '_pg_key_bytes', 're'): (7, SQL, ''),
    # matview/planner_exact_routing.py
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._aggregate_call_storage_type', 're'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._arg_storage_type', 're'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._equality_binds_key', 're'): (2, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._equality_binds_key.base', 're'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._equality_binds_key.is_int', 're'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._item_function_names', 'str'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._routed_expr_storage_type', 're'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', 'ExactAggregateRoutingMixin._routed_expr_storage_type._norm_pg_t', 're'): (1, SQL, ''),
    ('matview/planner_exact_routing.py', '_pg_drop_typmod', 're'): (5, SQL, ''),
    # matview/sql_frontend.py
    ('matview/sql_frontend.py', '<module>', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_ast_needs_quotes', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_contains_aggregate_call._is_non_pg_catalog_qualified_fn', 'str'): (2, SQL, ''),
    ('matview/sql_frontend.py', '_extract_created_object', 're'): (3, SQL, ''),
    ('matview/sql_frontend.py', '_extract_created_object._extract_leaf', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_extract_declared_types_and_sanitized_ddl', 're'): (3, SQL, ''),
    ('matview/sql_frontend.py', '_find_pg_balanced_paren_span', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_find_pg_balanced_paren_span', 'str'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_is_pg_builtin_fn_token', 'str'): (2, SQL, ''),
    ('matview/sql_frontend.py', '_is_pg_catalog_ident_token', 'str'): (2, SQL, ''),
    ('matview/sql_frontend.py', '_mysql_default_mode_declared_type', 're'): (2, SQL, ''),
    ('matview/sql_frontend.py', '_normalize_pg_virtual_generated_ddl', 're'): (5, SQL, ''),
    ('matview/sql_frontend.py', '_parse_index_col_ast', 're'): (2, SQL, ''),
    ('matview/sql_frontend.py', '_pg_default_function_col_name', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_pg_default_function_col_name', 'str'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_tokenize_sql._dollar_spans', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', '_tokenize_sql._dollar_spans', 'str'): (5, SQL, ''),
    ('matview/sql_frontend.py', '_unwrap_pg_catalog_agg_node', 'str'): (2, SQL, ''),
    ('matview/sql_frontend.py', 'build_create_index_sql', 'str'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'build_create_view_sql', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'format_sql', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'format_sql', 'str'): (2, SQL, ''),
    ('matview/sql_frontend.py', 'inline_plain_views._needs_ident_quote', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'parse_table_schema', 're'): (12, SQL, ''),
    ('matview/sql_frontend.py', 'parse_table_schema', 'str'): (3, SQL, ''),
    ('matview/sql_frontend.py', 'parse_view_definitions', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'quote_sql_identifier', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'resolve_statistical_aggregate_aliases', 'str'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'tokenize_sql', 're'): (1, SQL, ''),
    ('matview/sql_frontend.py', 'tokenize_sql', 'str'): (1, SQL, ''),
}


def _format(key: tuple[str, str, str], lines: dict) -> str:
    rel, func, kind = key
    where = ",".join(str(n) for n in lines.get(key, []))
    return f"  {rel}::{func} [{kind}] lines {where}"


class NoRegexSqlParsingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        start = time.process_time()
        cls.sites, cls.lines = scan()
        cls.elapsed = time.process_time() - start

    def test_no_new_sites(self) -> None:
        new = []
        for key, count in sorted(self.sites.items()):
            allowed = ALLOWLIST.get(key, (0, SQL, ""))[0]
            if count > allowed:
                new.append(f"{_format(key, self.lines)}: {count} found, {allowed} allowlisted")
        if new:
            self.fail(
                "New regex / ad-hoc string SQL parsing sites in matview/:\n"
                + "\n".join(new)
                + "\n\n"
                + STANDING_ORDER
                + "\nThe allowlist in test_no_regex_sql_parsing.py may only shrink; do not add entries.",
            )

    def test_allowlist_is_tight(self) -> None:
        stale = []
        for key, (allowed, _category, _why) in sorted(ALLOWLIST.items()):
            count = self.sites.get(key, 0)
            if count < allowed:
                stale.append(f"  {key}: allowlisted {allowed}, found {count}")
        if stale:
            self.fail(
                "Allowlist entries exceed the actual sites; shrink them (ratchet) in this change:\n"
                + "\n".join(stale),
            )

    def test_allowlist_entries_classified(self) -> None:
        bad = []
        for key, (count, category, why) in ALLOWLIST.items():
            if count <= 0:
                bad.append(f"  {key}: count must be positive (delete the entry instead)")
            if category not in (SQL, NON_SQL):
                bad.append(f"  {key}: category must be SQL or NON_SQL")
            if category == NON_SQL and (not why.strip() or "\n" in why):
                bad.append(f"  {key}: NON_SQL entries need a one-line justification")
            if key[2] not in ("re", "str") or not key[0].startswith("matview/"):
                bad.append(f"  {key}: key must be (matview/<file>, <function>, re|str)")
        if bad:
            self.fail("Malformed allowlist entries:\n" + "\n".join(bad))

    def test_ceilings(self) -> None:
        # Second tripwire: the per-category totals may only go down.
        totals = collections.Counter()
        for count, category, _why in ALLOWLIST.values():
            totals[category] += count
        self.assertLessEqual(totals[SQL], SQL_CEILING, "SQL-PARSING allowlist total grew")
        self.assertLessEqual(totals[NON_SQL], NON_SQL_CEILING, "NON_SQL allowlist total grew")

    def test_scanner_detects_representative_faults(self) -> None:
        # Fault injection: the guard itself must flag each forbidden shape.
        import tempfile

        samples = {
            "a.py": "import re\ndef f(sql):\n    return re.sub(r'x', '', sql)\n",
            "b.py": "import re as _re\n_P = _re.compile('x')\ndef g(q):\n    return _P.search(q)\n",
            "c.py": "from re import sub\ndef h(s):\n    return sub('a', 'b', s)\n",
            "d.py": "def k(view_sql):\n    return view_sql.upper().split(' FROM ')\n",
            "e.py": "def m(query):\n    return 'UNION' in query.upper()\n",
            "f.py": "def n(ddl_text):\n    return ddl_text.replace('TABLE', 'VIEW')\n",
            "g.py": "from matview.b import _P\ndef u(name):\n    return _P.match(name)\n",
            "i.py": "import re\nclass C:\n    _R = re.compile('x')\n    def w(self, s):\n        return self._R.sub('', s)\n",
            "h.py": "def v(node, d):\n    return node.sql(dialect=d).split('(', 1)[0]\n",
            "ok.py": "def ok(version, query_ast):\n    return version.split('.'), query_ast.find(int)\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "matview"
            pkg.mkdir()
            for name, src in samples.items():
                (pkg / name).write_text(src)
            found, _ = scan(pkg)
        files = {key[0] for key in found}
        for name in ("a.py", "b.py", "c.py", "d.py", "e.py", "f.py", "g.py", "h.py", "i.py"):
            self.assertIn(f"matview/{name}", files, name)
        self.assertNotIn("matview/ok.py", files)
        self.assertEqual(found[("matview/b.py", "g", "re")], 1)
        self.assertEqual(found[("matview/b.py", "<module>", "re")], 1)
        self.assertEqual(found[("matview/i.py", "C.w", "re")], 1)

    def test_fast(self) -> None:
        # CPU time, not wall time: a loaded CI host must not make the budget flaky.
        self.assertLess(self.elapsed, 2.0, f"scan took {self.elapsed:.2f}s of CPU")


# Totals at the time the guard landed; lower them as sites are removed, never raise them.
SQL_CEILING = 509
NON_SQL_CEILING = 20


if __name__ == "__main__":
    if "--dump" in sys.argv:
        sites, lines = scan()
        for key, count in sorted(sites.items()):
            print(f"{count:3d} {_format(key, lines)}")
        sys.exit(0)
    unittest.main()
