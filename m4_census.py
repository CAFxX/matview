"""M4 slice S0: characterization census and old-versus-new differential (test side).

``docs/design/m4-compile-from-bound-form.md`` (section 1.2, slice S0) needs two
things before any compile path is replaced:

* a *census*: per (engine target, corpus view) the maintenance strategy, the
  stored column types, the trigger tables and the diagnostic codes the
  compiler produces today, kept as a golden file per engine
  (``fixtures/m4_census/<engine>.json``). The census reuses the compiles the
  suites already perform; it adds no database work.
* ``m4_differential(old, new, ...)``: two compile paths run on the same native
  database state; their outcomes are compared (strategy, stored types, trigger
  tables, diagnostic codes) and the live-view oracle runs on both.

Nothing here changes production behaviour. The recording hook is installed from
outside (``scripts/census_site/sitecustomize.py`` when ``MATVIEW_CENSUS_DIR`` is
set, through ``install``): with the variable unset the module is never imported.

The golden comparison (``check``) fails when support is lost: a corpus view
whose strategy got worse (algebraic delta, group-scoped delta, full refresh,
refused: in that order), or a per-engine count of views at or above a strategy
that dropped. Improvements, new views, vanished views and changes of stored
types, trigger tables or diagnostics are reported, not failed (``--strict``
fails on any difference). ``regen`` rewrites a golden, one view per line, so a
changed golden is reviewed as a line diff. ``regenerate ENGINE`` does both in one
go: it runs the recording pool steps of the CI jobs of that engine (their task
commands, corpus modules only) against the server named by ``POSTGRES_DSN`` /
``MYSQL_DSN`` and rewrites ``fixtures/m4_census/<engine>.json``; with ``--verify``
it compares strictly with the golden instead, to show that the golden reproduces::

    POSTGRES_DSN=postgresql://... python3 m4_census.py regenerate postgres
    POSTGRES_DSN=postgresql://... python3 m4_census.py regenerate postgres --verify --records /tmp/again

Scope. One golden holds every target (engine, version, bound or offline) of one
engine product that its corpus produced. A run is compared only on the
(target, origin module) pairs it exercised, so a CI cell that runs a part of the
corpus, or another engine version, compares exactly what it ran. A golden is of
one engine version (the native target it records): only that CI cell records and
checks it, and a run for a native target the golden lacks fails (``NOT CHECKED``).

Limits. A view is identified by the text the compiler receives (its normalized
SELECT, the referenced tables' schemas, the options and the engine
environment), with the random suffixes of generated names scrubbed. A slice
that changes that text (S4, S6) re-keys the golden: its per-view comparison is
then ``m4_differential``, which keys on the caller's own SELECT, and the golden
is regenerated in that slice. ``test_query_ast_fuzzer`` is in the design's
corpus but compiles nothing, so it contributes no entries.
"""

from __future__ import annotations

import argparse
import collections
import functools
import hashlib
import importlib.abc
import inspect
import itertools
import json
import os
import sys
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ENV_DIR = "MATVIEW_CENSUS_DIR"
GOLDEN_FORMAT = 1

# The corpus: the root test programs whose compiles are recorded (design 1.2:
# the measured modules, plus the rv_* shape grids of test_bulk_changes_safety).
# ``test_query_ast_fuzzer`` is in the design's list but compiles nothing (it
# only generates and executes SQL natively), so it contributes no entries.
CORPUS_MODULES = frozenset({
    "test_matview_sync",
    "test_query_ast_materialization",
    "test_mariadb_fresh_refresh",
    "test_sql_construct_showcase",
    "test_p1_engine_codegen",
    "test_p1_dialect_parsing",
    "test_native_result_types",
    "test_binding",
    "test_engine_dependencies",
    "test_bulk_changes_safety",
})

def strategy_order() -> List[str]:
    """Strategy names in order of decreasing support (the order of
    ``MaintenanceStrategy``, cheapest first), then ``refused`` (a diagnosed
    refusal), then ``crashed`` (any other exception): a larger rank is a loss.
    A strategy added to the enum takes its place without a change here."""
    from matview.engines import MaintenanceStrategy

    return [*(m.value for m in MaintenanceStrategy), "refused", "crashed"]


_DETAIL_FIELDS = ("stored", "trigger_tables", "diagnostics", "limitations", "refusal")
_SQLGLOT_DIALECT = {"sqlite": "sqlite", "postgres": "postgres", "mysql": "mysql"}


# ---------------------------------------------------------------------------
# Outcomes: what one compile produced
# ---------------------------------------------------------------------------


# Words that start a table-level item of a CREATE TABLE column list, and words
# that end a column's type (its first constraint); COLLATE belongs to the type.
_TABLE_ITEM_WORDS = frozenset({
    "PRIMARY KEY", "FOREIGN KEY", "CONSTRAINT", "UNIQUE", "CHECK", "KEY", "INDEX", "EXCLUDE", "FULLTEXT", "SPATIAL",
})
_END_OF_TYPE_WORDS = frozenset({
    "NOT", "NULL", "PRIMARY KEY", "DEFAULT", "UNIQUE", "CHECK", "REFERENCES", "GENERATED", "AS", "CONSTRAINT",
    "AUTOINCREMENT", "AUTO_INCREMENT", "ON", "COMMENT", "INVISIBLE", "VISIBLE",
})


def _tables(ddl: str, dialect: str) -> Optional[List[str]]:
    """The tables a DDL text creates, each as ``name TYPE, name TYPE, ...`` in
    declaration order, the types as the DDL spells them (collation included;
    sqlglot's AST cannot hold a SQLite STRICT ``ANY`` column, and renames
    types). Other statements, such as the seed ``INSERT`` of a lock table, are
    ignored; None when the text does not tokenize."""
    import sqlglot
    from sqlglot.tokens import TokenType

    from matview.sql_frontend import _tokenize_sql

    try:
        tokens = _tokenize_sql(ddl, read=dialect, commands=False)
    except sqlglot.errors.SqlglotError:
        return None
    statements: List[List[Any]] = [[]]
    for token in tokens:
        if token.token_type == TokenType.SEMICOLON:
            statements.append([])
        else:
            statements[-1].append(token)
    tables: List[str] = []
    for statement in statements:
        opening = next((i for i, t in enumerate(statement) if t.token_type == TokenType.L_PAREN), None)
        head = [t.text.upper() for t in statement[:opening]]
        if opening is None or head[:1] != ["CREATE"] or "TABLE" not in head or "INDEX" in head:
            continue
        items: List[List[Any]] = [[]]
        depth = 0
        for token in statement[opening + 1:]:
            depth += (token.token_type == TokenType.L_PAREN) - (token.token_type == TokenType.R_PAREN)
            if depth < 0:
                break
            if depth == 0 and token.token_type == TokenType.COMMA:
                items.append([])
            else:
                items[-1].append(token)
        columns = []
        for item in items:
            if not item or (item[0].token_type != TokenType.IDENTIFIER and item[0].text.upper() in _TABLE_ITEM_WORDS):
                continue
            end = 1
            depth = 0
            while end < len(item) and (depth or item[end].text.upper() not in _END_OF_TYPE_WORDS):
                depth += (item[end].token_type == TokenType.L_PAREN) - (item[end].token_type == TokenType.R_PAREN)
                end += 1
            declared = " ".join(ddl[item[1].start:item[end - 1].end + 1].split()) if end > 1 else ""
            columns.append(f"{ddl[item[0].start:item[0].end + 1]} {declared}".rstrip())
        tables.append(", ".join(columns))
    return tables


def _stored(plan: Any) -> Dict[str, Any]:
    """The stored column types the plan's DDL declares: the backing table, and
    the auxiliary tables in plan order. ``unparsed`` (visible in the golden,
    never silent) when the backing DDL is not one table."""
    dialect = plan.dialect.value
    backing = _tables(plan.backing_table_ddl, dialect)
    auxiliary: List[str] = []
    for ddl in plan.auxiliary_table_ddls:
        tables = _tables(ddl, dialect)
        auxiliary += ["unparsed"] if tables is None else tables
    return {"backing": backing[0] if backing and len(backing) == 1 else "unparsed", "auxiliary": auxiliary}


def _table_name(relation: str, dialect: str) -> str:
    """A trigger source as the DDL names it, without its schema (the schema of
    a PostgreSQL source is the test's private one)."""
    from sqlglot import exp

    return exp.to_table(relation, dialect=_SQLGLOT_DIALECT[dialect]).name


def outcome_of_plan(plan: Any) -> Dict[str, Any]:
    """The comparable facts of a compiled ``MaterializedViewPlan``."""
    dialect = plan.dialect.value
    return {
        "strategy": plan.strategy.value,
        "stored": _stored(plan),
        "trigger_tables": sorted({_table_name(t, dialect) for t in plan.trigger_sources}),
        "diagnostics": sorted({d.code for d in plan.strategy_diagnostics}),
        "limitations": sorted({lim.code for lim in plan.limitations}),
    }


def outcome_of_refusal(exc: BaseException) -> Dict[str, Any]:
    """A compile that raised: the exception type and, when it carries one, the
    diagnostic code (the message is not recorded: it embeds names). A diagnosed
    refusal is ``refused``; any other exception is ``crashed``, which ranks below
    it, so a refusal turning into a crash is a regression."""
    diagnostic = getattr(exc, "diagnostic", None)
    return {
        "strategy": "refused" if is_refusal(exc) else "crashed",
        "stored": None,
        "trigger_tables": [],
        "diagnostics": [diagnostic.code] if diagnostic is not None else [],
        "limitations": [],
        "refusal": type(exc).__name__,
    }


def rank(outcome: Mapping[str, Any]) -> int:
    return strategy_order().index(outcome["strategy"])


def is_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is a diagnosed refusal of the view (as opposed to a
    crash or a mistake of the caller)."""
    from matview.engines import EngineLimitationError, StrictCompilationError, UnsupportedMaterializedViewError

    return isinstance(exc, (UnsupportedMaterializedViewError, EngineLimitationError, StrictCompilationError))


# ---------------------------------------------------------------------------
# Recording (installed into a test process from outside)
# ---------------------------------------------------------------------------


def _target(engine_version: Any, bound: bool) -> str:
    """``postgres-18``, ``mysql-8.4``, ``mariadb-11.8``, ``sqlite``; ``-offline``
    for a compile that was not bound to a live engine."""
    sub = engine_version.subdialect.value
    major, minor = engine_version.version[0], engine_version.version[1]
    version = "" if sub == "sqlite" else f"-{major}" if sub == "postgres" else f"-{major}.{minor}"
    return f"{sub}{version}" + ("" if bound else "-offline")


def _engine_environment(engine_version: Any) -> Dict[str, Any]:
    """What the connection told the compile about the engine beyond its
    version (probed extensions, session settings): it changes the outcome, so it
    is part of what identifies a compile."""
    return {
        "nonstandard_statistics": sorted(engine_version.sqlite_nonstandard_statistics),
        "statistics_unprobed": engine_version.sqlite_statistics_unprobed,
        "connection_collation": engine_version.mysql_connection_collation,
        "div_precision_increment": engine_version.mariadb_div_precision_increment,
        "pg_nondeterministic_collations": sorted(engine_version.pg_nondeterministic_collations),
        "pg_nondeterministic_types": sorted(engine_version.pg_nondeterministic_types),
    }


_HEX = frozenset("0123456789abcdef")


def scrub_random_names(text: str) -> str:
    """``text`` with the random suffix of generated identifiers replaced by
    ``H``: the tests name schemas and tables ``prefix_<uuid4 hex[:N]>``
    (N from 6 to 12), which would make every run a different census. A suffix is
    a lowercase hexadecimal segment of 6 to 16 digits that follows an underscore
    inside an identifier-like run; scrubbing only merges names, never splits
    them."""
    out = []
    for is_word, chars in itertools.groupby(text, lambda c: c.isalnum() or c == "_"):
        run = "".join(chars)
        if is_word:
            first, *rest = run.split("_")
            run = "_".join([first, *("H" if 6 <= len(seg) <= 16 and _HEX.issuperset(seg) else seg for seg in rest)])
        out.append(run)
    return "".join(out)


def _view_signature(view_spec: Any, schemas: Mapping[str, Any]) -> Dict[str, Any]:
    """The view text and the base tables it reads, as the compile saw them
    (before the PostgreSQL schema qualification: the schemas of a test are
    private)."""
    wanted = {t.lower() for t in (*view_spec.referenced_tables, view_spec.base_table) if t}
    tables = []
    for name in sorted(schemas, key=str.lower):
        if name.lower() not in wanted:
            continue
        ts = schemas[name]
        tables.append([
            ts.name,
            [[c.name, c.data_type, c.not_null, c.primary_key] for c in ts.columns.values()],
            list(ts.pk_columns), ts.strict, ts.without_rowid,
        ])
    return {"sql": scrub_random_names(" ".join(view_spec.raw_select_sql.split())), "tables": tables}


def _origin() -> str:
    """The program the compile belongs to: the outermost root ``test_*.py`` on
    the stack, whichever helper module performed it. ``test_matview_sync`` is
    sharded by its arguments across CI tasks (and jobs), so its origin carries
    them: a run is compared on the shards it ran."""
    origin = "other"
    frame = sys._getframe(1)
    while frame is not None:
        name = os.path.basename(frame.f_code.co_filename)
        if name.startswith("test_") and name.endswith(".py"):
            origin = name[:-3]
        frame = frame.f_back
    if origin == "test_matview_sync" and os.path.basename(sys.argv[0]) == "test_matview_sync.py":
        origin = " ".join([origin, *sys.argv[1:]])
    return origin


class Recorder:
    """Appends one JSON line per new (compile key, origin) to a file of this
    process in ``directory``. The first compile of a key is summarized; repeats
    cost one hash."""

    def __init__(self, directory: str, corpus: Optional[frozenset] = None) -> None:
        self.corpus = corpus  # the programs to record; None: ``CORPUS_MODULES``
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, f"{os.getpid()}-{uuid.uuid4().hex[:8]}.jsonl")
        self._summaries: Dict[Tuple[str, Any], Dict[str, Any]] = {}
        self._written: set = set()

    def fail(self) -> None:
        """Note an error of the recording itself without disturbing the test
        process; ``check`` and ``regen`` refuse a records directory that has one."""
        with open(self.path[: -len(".jsonl")] + ".errors", "a", encoding="utf-8") as fh:
            fh.write(traceback.format_exc() + "\n")

    def record(
        self, arguments: Mapping[str, Any], engine_version: Any, fingerprint: Any, summarize: Callable[[], Dict[str, Any]]
    ) -> None:
        """One compile: the constructor arguments of the compiler, the engine
        it targets, a cheap fingerprint of what it produced, and the function
        that summarizes the outcome. A compile that repeats a (key, fingerprint)
        of this process is not summarized again; one that produces something
        else under the same key is, so a key that does not identify a compile
        shows up as ``variants`` instead of being hidden."""
        origin = _origin()
        if origin.split(" ")[0] not in (CORPUS_MODULES if self.corpus is None else self.corpus):
            return
        view_spec = arguments["view_spec"]
        target = _target(engine_version, bool(view_spec.engine_tables))
        options = [
            bool(arguments["ignore_limitations"]), sorted(str(c) for c in arguments["accept_limitations"] or ()),
            bool(arguments["strict"]), bool(arguments["sqlite_strict_backing"]),
            bool(arguments["sqlite_without_rowid"]), bool(arguments["incremental_backfill"]),
            sorted(str(c) for c in arguments["silence_diagnostics"] or ()),
        ]
        signature = {
            **_view_signature(view_spec, arguments["schemas"]),
            "options": options,
            "engine": _engine_environment(engine_version),
        }
        key = hashlib.sha1(scrub_random_names(json.dumps([target, signature], sort_keys=True)).encode()).hexdigest()[:16]
        outcome = self._summaries.get((key, fingerprint))
        if outcome is None:
            outcome = self._summaries[(key, fingerprint)] = json.loads(scrub_random_names(json.dumps(summarize())))
        written = (key, origin, json.dumps(outcome, sort_keys=True))
        if written in self._written:
            return
        self._written.add(written)
        line = {
            "key": key, "origin": origin, "target": target, "sql": signature["sql"],
            "outcome": outcome, "engine_version": engine_version.raw_version,
        }
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n")


def _plan_fingerprint(plan: Any) -> Any:
    return (
        plan.strategy, plan.backing_table_ddl, tuple(plan.auxiliary_table_ddls), tuple(plan.trigger_sources),
        tuple(d.code for d in plan.strategy_diagnostics), tuple(lim.code for lim in plan.limitations),
    )


def _refusal_fingerprint(exc: BaseException) -> Any:
    return (type(exc), getattr(getattr(exc, "diagnostic", None), "code", None))


def _engine_version_of(arguments: Mapping[str, Any]) -> Any:
    """The engine a compiler constructed with ``arguments`` targets (the
    constructor resolves it the same way, but a refused construction has no
    context to read it from)."""
    from matview.engines import EngineVersion, parse_engine_version

    dialect, version = arguments["dialect"], arguments["engine_version"]
    if version is None:
        return parse_engine_version(dialect)
    return parse_engine_version(
        version, default_dialect=dialect.dialect if isinstance(dialect, EngineVersion) else dialect
    )


def _patch_compiler(module: Any, recorder: Recorder) -> Callable[[], None]:
    """Record the compiles of ``module.IncrementalViewCompiler`` (a refusal
    raised by its constructor or by ``compile``); returns the function that
    restores the class. Patches nest: each recorder sees every compile."""
    cls = module.IncrementalViewCompiler
    original_init, original_compile = cls.__init__, cls.compile
    signature = inspect.signature(original_init)

    @functools.wraps(original_init)  # keeps the signature visible to inspection (and to a nested patch)
    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        try:
            bound = signature.bind(self, *args, **kwargs)
        except TypeError:
            return original_init(self, *args, **kwargs)  # raises the caller's mistake as it is
        bound.apply_defaults()
        # The view as given, before the compile qualifies PostgreSQL sources
        # with the (test-private) schemas of the connection.
        arguments = {k: v for k, v in bound.arguments.items() if k != "self"}
        self._m4_census_arguments = arguments
        try:
            original_init(self, *args, **kwargs)
        except Exception as exc:
            try:  # recording never replaces the caller's exception
                recorder.record(
                    arguments, _engine_version_of(arguments), _refusal_fingerprint(exc), functools.partial(outcome_of_refusal, exc)
                )
            except Exception:
                recorder.fail()
            raise

    @functools.wraps(original_compile)
    def compile(self: Any) -> Any:
        arguments = getattr(self, "_m4_census_arguments", None)
        try:
            plan = original_compile(self)
        except Exception as exc:
            if arguments is not None:
                try:
                    recorder.record(
                        arguments, self._context.engine_version, _refusal_fingerprint(exc),
                        functools.partial(outcome_of_refusal, exc),
                    )
                except Exception:
                    recorder.fail()
            raise
        if arguments is not None:
            try:
                recorder.record(
                    arguments, self._context.engine_version, _plan_fingerprint(plan), functools.partial(outcome_of_plan, plan)
                )
            except Exception:
                recorder.fail()
        return plan

    cls.__init__, cls.compile = __init__, compile  # pyright: ignore[reportAttributeAccessIssue]  # test-side instrumentation of a class from outside

    def restore() -> None:
        cls.__init__, cls.compile = original_init, original_compile

    return restore


class _PatchOnImport(importlib.abc.MetaPathFinder):
    """Patches ``matview.compiler`` right after it is first imported, so that
    the recording process does not import matview before the test does."""

    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname != "matview.compiler":
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None:
                break
        else:
            return None
        loader, recorder = spec.loader, self.recorder
        exec_module = loader.exec_module

        def patched_exec_module(module: Any) -> None:
            exec_module(module)
            _patch_compiler(module, recorder)

        loader.exec_module = patched_exec_module  # pyright: ignore[reportAttributeAccessIssue]  # per-instance wrapper of the real loader
        return spec


def install(directory: str) -> Recorder:
    """Start recording the compiles of this process into ``directory``."""
    recorder = Recorder(directory)
    if "matview.compiler" in sys.modules:
        _patch_compiler(sys.modules["matview.compiler"], recorder)
    else:
        sys.meta_path.insert(0, _PatchOnImport(recorder))
    return recorder


def install_from_env() -> None:
    directory = os.environ.get(ENV_DIR)
    if directory:
        install(directory)


# ---------------------------------------------------------------------------
# Golden files
# ---------------------------------------------------------------------------


def load_records(directory: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """The entries of every record file in ``directory``, by key (the origins
    seen; for a key with differing outcomes the worst one, the others under
    ``variants``), and the engine version text seen for each target."""
    merged: Dict[str, Dict[str, Any]] = {}
    versions: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(directory, name), encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                entry = merged.setdefault(rec["key"], {
                    "origins": [], "outcome": rec["outcome"], "sql": rec["sql"], "target": rec["target"],
                })
                if rec["origin"] not in entry["origins"]:
                    entry["origins"].append(rec["origin"])
                if rec["outcome"] != entry["outcome"]:
                    variants = entry.setdefault("variants", [])
                    worse = rank(rec["outcome"]) > rank(entry["outcome"])
                    losing = entry["outcome"] if worse else rec["outcome"]
                    if worse:
                        entry["outcome"] = rec["outcome"]
                    if losing not in variants:
                        variants.append(losing)
                if rec["engine_version"]:
                    versions[rec["target"]][rec["engine_version"]] += 1
    for entry in merged.values():
        entry["origins"].sort()
        if "variants" in entry:
            entry["variants"].sort(key=lambda o: json.dumps(o, sort_keys=True))
    return merged, {t: c.most_common(1)[0][0] for t, c in versions.items()}


def recorder_errors(directory: str) -> List[str]:
    """The errors the recording processes noted in ``directory``."""
    found = []
    for name in sorted(os.listdir(directory)):
        if name.endswith(".errors"):
            with open(os.path.join(directory, name), encoding="utf-8") as fh:
                found.append(f"{name}: {fh.read().strip()}")
    return found


def dump_golden(path: str, product: str, entries: Mapping[str, Mapping[str, Any]], versions: Mapping[str, str]) -> None:
    """One entry per line, sorted by key; the ``meta`` block (engine versions
    the golden was generated on) is not compared."""
    meta = {"engine_versions": dict(sorted(versions.items())), "format": GOLDEN_FORMAT, "product": product}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    lines = [json.dumps(entries[k], sort_keys=True, separators=(",", ":")) for k in sorted(entries)]
    body = ",\n".join(f'"{k}":{ln}' for k, ln in zip(sorted(entries), lines))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            '{\n"meta":' + json.dumps(meta, sort_keys=True, separators=(",", ":")) + ',\n"entries":{\n'
            + (body + "\n" if body else "") + "}\n}\n"
        )


def load_golden(path: str) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if data["meta"]["format"] != GOLDEN_FORMAT:
        raise ValueError(f"{path}: golden format {data['meta']['format']}, expected {GOLDEN_FORMAT}")
    return data["meta"], data["entries"]


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _cumulative(entries: Iterable[Mapping[str, Any]]) -> List[int]:
    """Views at or above each strategy: [algebraic, + group-scoped, + full refresh]
    (the last is the number of views the product supports at all)."""
    counts = collections.Counter(rank(e["outcome"]) for e in entries)
    refused = strategy_order().index("refused")
    return [sum(counts[r] for r in range(upto + 1)) for upto in (0, 1, refused - 1)]


def _extremes(entry: Mapping[str, Any]) -> Tuple[Mapping[str, Any], Mapping[str, Any]]:
    """The best and the worst outcome of an entry."""
    outcomes = [entry["outcome"], *entry.get("variants", ())]
    return min(outcomes, key=rank), max(outcomes, key=rank)


@dataclass
class Comparison:
    regressions: List[Tuple[str, Mapping[str, Any], Mapping[str, Any]]] = field(default_factory=list)
    improvements: List[Tuple[str, Mapping[str, Any], Mapping[str, Any]]] = field(default_factory=list)
    changed: List[Tuple[str, Tuple[str, ...]]] = field(default_factory=list)
    lost: List[str] = field(default_factory=list)
    new: List[str] = field(default_factory=list)
    # native targets the run compiled for that the golden has no entry for: the
    # run was compared with nothing (the golden is of another engine version)
    uncovered: List[str] = field(default_factory=list)
    # target -> (golden, run) cumulative counts
    counts: Dict[str, Tuple[List[int], List[int]]] = field(default_factory=dict)
    entries: Dict[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def count_drops(self) -> List[str]:
        names = ("algebraic", "incremental (algebraic + group-scoped)", "supported (incremental + full refresh)")
        return [
            f"{target}: {names[i]} {before[i]} -> {after[i]}"
            for target, (before, after) in sorted(self.counts.items())
            for i in range(3)
            if after[i] < before[i]
        ]

    @property
    def failed(self) -> bool:
        return bool(self.regressions or self.count_drops or self.uncovered)

    def strict_failed(self) -> bool:
        return self.failed or bool(self.improvements or self.changed or self.lost or self.new)


def compare(golden: Mapping[str, Mapping[str, Any]], run: Mapping[str, Mapping[str, Any]]) -> Comparison:
    """Compare a run with a golden on what the run exercised: the golden
    entries of a (target, origin program) pair that the run compiled for."""
    targets = {e["target"] for e in run.values()}
    exercised = {(e["target"], o) for e in run.values() for o in e["origins"]}
    expected = {
        k: e for k, e in golden.items()
        if any((e["target"], o) in exercised for o in e["origins"])
    }
    result = Comparison(entries={**golden, **run})
    for key in sorted(expected):
        if key not in run:
            result.lost.append(key)
            continue
        # A key that compiled differently in different processes (``variants``)
        # is compared on both its best and its worst outcome.
        want_best, want_worst = _extremes(expected[key])
        got_best, got_worst = _extremes(run[key])
        if rank(got_best) > rank(want_best):
            result.regressions.append((key, want_best, got_best))
        elif rank(got_worst) > rank(want_worst):
            result.regressions.append((key, want_worst, got_worst))
        elif rank(got_best) < rank(want_best) or rank(got_worst) < rank(want_worst):
            result.improvements.append((key, want_worst, got_worst))
        else:
            want, got = expected[key]["outcome"], run[key]["outcome"]
            differing = tuple(f for f in _DETAIL_FIELDS if want.get(f) != got.get(f))
            if differing:
                result.changed.append((key, differing))
    covered = {e["target"] for e in golden.values()}
    result.uncovered = sorted(t for t in targets if not t.endswith("-offline") and t not in covered)
    result.new = sorted(k for k, e in run.items() if k not in expected and k not in golden)
    for target in sorted(targets):
        result.counts[target] = (
            _cumulative(e for e in expected.values() if e["target"] == target),
            _cumulative(e for e in run.values() if e["target"] == target),
        )
    return result


def format_report(cmp: Comparison, limit: int = 15) -> str:
    out: List[str] = []
    for target, (before, after) in sorted(cmp.counts.items()):
        out.append(f"{target}: golden algebraic/incremental/supported {before}, run {after}")

    def view(key: str) -> str:
        e = cmp.entries[key]
        return f"{key} [{','.join(e['origins'])}] {e['sql'][:110]}"

    for title, items in (("REGRESSION", cmp.regressions), ("improved", cmp.improvements)):
        for key, want, got in items[:limit]:
            out.append(f"  {title}: {want['strategy']} -> {got['strategy']}: {view(key)}")
        if len(items) > limit:
            out.append(f"  ... {len(items) - limit} more {title}")
    out.append(
        f"regressions {len(cmp.regressions)}, improvements {len(cmp.improvements)}, "
        f"changed details {len(cmp.changed)}, vanished {len(cmp.lost)}, new {len(cmp.new)}"
    )
    for key, fields in cmp.changed[:limit]:
        out.append(f"  changed {'/'.join(fields)}: {view(key)}")
    for drop in cmp.count_drops:
        out.append(f"  SUPPORT LOST: {drop}")
    for target in cmp.uncovered:
        out.append(f"  NOT CHECKED: the golden has no entry for {target}; check it only on the engine version it was generated on")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Differential: two compile paths on one native state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompilePath:
    """A way of compiling and installing a view: ``register(name, select)``
    registers ``select`` as materialized view ``name`` on the shared
    connection and returns its plan (raising the refusal when it refuses)."""

    name: str
    register: Callable[[str, str], Any]


@dataclass
class DifferentialReport:
    views: Dict[str, Tuple[Mapping[str, Any], Mapping[str, Any]]] = field(default_factory=dict)
    regressions: List[str] = field(default_factory=list)
    improvements: List[str] = field(default_factory=list)
    changed: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    oracle_failures: List[str] = field(default_factory=list)
    oracle_checks: int = 0

    @property
    def ok(self) -> bool:
        return not self.regressions and not self.oracle_failures


def m4_differential(
    old: CompilePath,
    new: CompilePath,
    *,
    conn: Any,
    views: Mapping[str, str],
    statements: Sequence[str] = (),
) -> DifferentialReport:
    """Compile every view of ``views`` (name -> SELECT) through both paths on
    the same database, compare the outcomes (strategy, stored types, trigger
    tables, diagnostics), then run the live-view oracle on both after the
    initial population and after each of ``statements`` (committed one by one).

    The oracle is the original SELECT executed natively on ``conn``
    (``test_native_bulk_statements._relation``: exact multiset, value types,
    column names); a materialized view that differs from it, on either path,
    is reported under ``oracle_failures``. A path that refuses a view has no
    materialized view to check."""
    from test_native_bulk_statements import _relation

    report = DifferentialReport()
    installed: List[Tuple[str, str, str]] = []  # (path, mv name, select)
    for view, select in views.items():
        outcomes = []
        for path in (old, new):
            name = f"{view}_{path.name}"
            try:
                outcome = outcome_of_plan(path.register(name, select))
                installed.append((path.name, name, select))
            except Exception as exc:
                if not is_refusal(exc):
                    raise
                outcome = outcome_of_refusal(exc)
            outcomes.append(outcome)
        report.views[view] = (outcomes[0], outcomes[1])
        if rank(outcomes[1]) > rank(outcomes[0]):
            report.regressions.append(view)
        elif rank(outcomes[1]) < rank(outcomes[0]):
            report.improvements.append(view)
        else:
            differing = tuple(f for f in _DETAIL_FIELDS if outcomes[0].get(f) != outcomes[1].get(f))
            if differing:
                report.changed[view] = differing

    def check(step: str) -> None:
        cur = conn.cursor()
        for path_name, mv, select in installed:
            report.oracle_checks += 1
            mv_cols, mv_rows = _relation(cur, f"SELECT * FROM {mv}")
            live_cols, live_rows = _relation(cur, select)
            if mv_cols != live_cols or mv_rows != live_rows:
                report.oracle_failures.append(f"{path_name}: {mv} after {step}")
        conn.commit()

    check("initial population")
    for statement in statements:
        cur = conn.cursor()
        cur.execute(statement)
        conn.commit()
        check(statement)
    return report


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _belongs(product: str, target: str) -> bool:
    """Whether a compile target is kept by the golden of ``product``: its own
    native compiles, and (SQLite's golden only) every offline compile, which
    does not depend on the job's server and which SQLite jobs run the most of."""
    if target.endswith("-offline"):
        return product == "sqlite"
    return target.split("-")[0] == product


def golden_content(
    run: Mapping[str, Mapping[str, Any]], versions: Mapping[str, str], product: str
) -> Tuple[Dict[str, Mapping[str, Any]], Dict[str, str]]:
    """What the golden of ``product`` keeps of a run (a job also compiles on
    SQLite and offline)."""
    entries = {k: e for k, e in run.items() if _belongs(product, e["target"])}
    kept = {e["target"] for e in entries.values()}
    return entries, {t: v for t, v in versions.items() if t in kept}


# The CI jobs whose pool steps record, per engine product (the golden is
# fixtures/m4_census/<product>.json).
ENGINE_JOBS = {
    "sqlite": ("sqlite", "sqlite-mutation"),
    "postgres": ("postgres",),
    "mysql": ("mysql",),
    "mariadb": ("mysql-compat",),
}
ROOT = os.path.dirname(os.path.abspath(__file__))


def recording_steps(workflow: Mapping[str, Any], engine: str) -> List[Tuple[str, Mapping[str, Any]]]:
    """(job, step) of every CI pool step of ``engine`` that switches the recording on (from its
    script, in the one matrix cell that has a golden)."""
    return [(job, step) for job in ENGINE_JOBS[engine] for step in workflow["jobs"][job]["steps"]
            if f"{ENV_DIR}=" in str(step.get("run", ""))]


def regenerate(engine: str, jobs: int, records: str, all_tasks: bool, verify: bool) -> int:
    """Run the recording pool steps of the CI jobs of ``engine`` (their task
    commands, from ``.github/workflows/ci.yml``) against the servers named by
    ``POSTGRES_DSN`` / ``MYSQL_DSN``, then rewrite the golden (with ``verify``:
    compare strictly with it instead, to prove a golden reproduces). Only the
    tasks of corpus modules run unless ``all_tasks``."""
    import shlex
    import subprocess

    import yaml

    with open(os.path.join(ROOT, ".github", "workflows", "ci.yml"), encoding="utf-8") as fh:
        workflow = yaml.safe_load(fh)
    if os.path.isdir(records) and any(n.endswith(".jsonl") for n in os.listdir(records)):
        raise SystemExit(f"{records} holds records of an earlier run: remove it or choose another --records")
    os.makedirs(records, exist_ok=True)
    for job, step in recording_steps(workflow, engine):
        tokens = shlex.split(step["run"].replace("\\\n", " "))
        args: List[str] = []
        for flag, value in zip(tokens[1:], tokens[2:]):
            if flag in ("--task", "--serial") and (all_tasks or any(f"{m}.py" in value for m in CORPUS_MODULES)):
                args += ["--task", value]  # a serial task runs in the pool too: the census needs no timing isolation
            elif flag == "--one-at-a-time":
                args += [flag, value]
        env = {**os.environ, **workflow["env"]}
        env.update({k: v for k, v in step.get("env", {}).items() if "${{" not in str(v)})
        env.update({k: os.environ[k] for k in ("POSTGRES_DSN", "MYSQL_DSN") if k in os.environ})  # the step names CI's server
        env["MATVIEW_FUZZ_TARGET"] = f"census {engine}"
        env[ENV_DIR] = records
        env["PYTHONPATH"] = os.path.join(ROOT, "scripts", "census_site")
        env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env["PATH"]
        command = [
            sys.executable, os.path.join(ROOT, "scripts", "ci_parallel.py"), "--jobs", str(jobs),
            "--task-timeout", "7200", *args,  # a local machine may be slower than a CI runner
        ]
        print(f"census: {job}: {step['name']}: {len(args) // 2} tasks", flush=True)
        if subprocess.run(command, env=env, cwd=ROOT, check=False).returncode:
            raise SystemExit(f"census: the pool of {job} failed; no golden written")
    golden = os.path.join(ROOT, "fixtures", "m4_census", f"{engine}.json")
    if verify:
        return check(records, golden, strict=True)
    return write_golden(records, golden)


def write_golden(records: str, golden: str) -> int:
    run, versions = load_records(records)
    if not run:
        raise SystemExit(f"no census records in {records}: the recording hook did not run")
    if errors := recorder_errors(records):
        raise SystemExit("the recording failed in a test process:\n" + "\n".join(errors))
    product = os.path.splitext(os.path.basename(golden))[0]
    if product not in ENGINE_JOBS:
        raise SystemExit(f"{golden}: a golden is named after its engine product, one of {sorted(ENGINE_JOBS)}")
    entries, kept_versions = golden_content(run, versions, product)
    if os.path.exists(golden):
        before = load_golden(golden)[1]
        print(f"golden {golden}: {len(before)} -> {len(entries)} entries "
              f"({len(set(entries) - set(before))} added, {len(set(before) - set(entries))} removed)")
    dump_golden(golden, product, entries, kept_versions)
    print(f"wrote {len(entries)} entries to {golden} ({kept_versions})")
    return 0


def check(records: str, golden_path: str, strict: bool) -> int:
    run, versions = load_records(records)
    if not run:
        raise SystemExit(f"no census records in {records}: the recording hook did not run")
    if errors := recorder_errors(records):
        raise SystemExit("the recording failed in a test process:\n" + "\n".join(errors))
    meta, golden = load_golden(golden_path)
    run = golden_content(run, versions, meta["product"])[0]
    cmp = compare(golden, run)
    print(f"census {golden_path} (generated on {meta['engine_versions']}; this run {versions})")
    print(format_report(cmp))
    return 1 if (cmp.strict_failed() if strict else cmp.failed) else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "regen"):
        p = sub.add_parser(name, help="compare records with a golden" if name == "check" else "rewrite a golden from records")
        p.add_argument("--records", required=True, help="directory the recording processes wrote to")
        p.add_argument("--golden", required=True, help="fixtures/m4_census/<engine>.json")
        if name == "check":
            p.add_argument("--strict", action="store_true", help="fail on any difference, not only on lost support")
    p = sub.add_parser("regenerate", help="run the CI pool steps of an engine against its server, then rewrite the golden")
    p.add_argument("engine", choices=sorted(ENGINE_JOBS))
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--records", default=os.path.join(os.environ.get("TMPDIR", "/tmp"), "m4-census"))
    p.add_argument("--all-tasks", action="store_true", help="run every task of the steps, not only the corpus modules")
    p.add_argument("--verify", action="store_true", help="compare strictly with the golden instead of rewriting it")
    args = parser.parse_args(argv)
    if args.command == "regenerate":
        return regenerate(args.engine, args.jobs, args.records, args.all_tasks, args.verify)
    if not os.path.isdir(args.records):
        raise SystemExit(f"no census records in {args.records}: the recording hook did not run")
    if args.command == "regen":
        return write_golden(args.records, args.golden)
    return check(args.records, args.golden, args.strict)


if __name__ == "__main__":
    sys.exit(main())
