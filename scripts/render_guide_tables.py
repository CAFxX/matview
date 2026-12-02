#!/usr/bin/env python3
"""Render the GUIDE.md tables that are derived from the code.

``test_readme_examples.py`` fails when a generated block of ``GUIDE.md`` differs
from what this module renders, so these tables cannot go stale. Blocks (each
delimited by ``<!-- BEGIN GENERATED: NAME -->`` / ``<!-- END GENERATED: NAME -->``):

* ``cli-options``: every option of ``matview_sync.py --help`` with its help text.
* ``exit-codes``: the process exit codes (``EXIT_*`` constants of ``matview/cli.py``).
* ``strategies``: the strategy tiers and the names they are announced under.
* ``diagnostics``: the diagnostics catalog (``scripts/guide_diagnostics_catalog.py``, whose
  every entry is compiled through the CLI by the documentation tests).
* ``toc``: the table of contents (every ``##`` and ``###`` heading).
* ``features``: for each SQL feature, the strategy the compiler assigns on each engine,
  obtained by compiling a representative view through the real CLI code path.

Run ``python3 scripts/render_guide_tables.py --check`` to compare with GUIDE.md,
``--write`` to rewrite the blocks in place, or ``--print NAME`` to print one block.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GUIDE = ROOT / "GUIDE.md"

# Engines (and the pinned target versions) the feature table is compiled for.
TARGETS: Tuple[Tuple[str, str], ...] = (
    ("SQLite 3.46", "sqlite:3.46"),
    ("PostgreSQL 17", "postgres:17"),
    ("MySQL 8.4", "mysql:8.4"),
    ("MariaDB 11.8", "mariadb:11.8"),
)

SCHEMA = """
CREATE TABLE t (id INTEGER PRIMARY KEY, g INT NOT NULL, h INT NOT NULL, x INT NOT NULL, y INT, f DOUBLE, s VARCHAR(20) NOT NULL, b INT);
CREATE TABLE d (id INTEGER PRIMARY KEY, name VARCHAR(20) NOT NULL);
CREATE TABLE np (a INT NOT NULL, b INT NOT NULL);
"""

Sql = Dict[str, Optional[str]]  # engine family -> SQL (None: the engine has no such syntax); "*" is the default


def _g(*items: Tuple[str, Sql]) -> List[Tuple[str, Sql]]:
    return list(items)


def _s(sql: Optional[str], **per_engine: Optional[str]) -> Sql:
    d = {"*": sql}
    d.update(per_engine)
    return d


# (category, [(feature label, sql per engine family)]). A family key is "sqlite",
# "postgres", "mysql" (also MariaDB) or "mariadb".
FEATURES: List[Tuple[str, List[Tuple[str, Sql]]]] = [
    (
        "Aggregates (single table, `GROUP BY`)",
        _g(
            ("`COUNT(*)`, `COUNT(col)`", _s("SELECT g, COUNT(*) AS n, COUNT(y) AS c FROM t GROUP BY g")),
            ("`SUM`, `AVG` of integers", _s("SELECT g, SUM(x) AS a, AVG(x) AS b FROM t GROUP BY g")),
            ("`MIN`, `MAX`", _s("SELECT g, MIN(x) AS a, MAX(x) AS b FROM t GROUP BY g")),
            ("`SUM`/`AVG` of approximate values (`DOUBLE`)", _s("SELECT g, SUM(f) AS v FROM t GROUP BY g")),
            ("`COUNT(DISTINCT x)`, `SUM(DISTINCT x)`", _s("SELECT g, COUNT(DISTINCT x) AS a, SUM(DISTINCT x) AS b FROM t GROUP BY g")),
            ("`VAR_POP`, `STDDEV_POP` (integer argument)", _s("SELECT g, VAR_POP(x) AS a, STDDEV_POP(x) AS b FROM t GROUP BY g")),
            ("`BIT_AND`, `BIT_OR`", _s("SELECT g, BIT_AND(x) AS a, BIT_OR(x) AS b FROM t GROUP BY g", sqlite=None)),
            ("`BOOL_AND`, `BOOL_OR`", _s(None, postgres="SELECT g, BOOL_AND(x > 0) AS a, BOOL_OR(x > 0) AS b FROM t GROUP BY g")),
            ("`FILTER (WHERE ...)`", _s("SELECT g, COUNT(*) FILTER (WHERE x > 0) AS v FROM t GROUP BY g", mysql=None, mariadb=None)),
            ("`HAVING`", _s("SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING COUNT(*) > 1")),
            ("Aggregate without `GROUP BY`", _s("SELECT COUNT(*) AS n, SUM(x) AS v FROM t")),
            ("Group by an expression", _s("SELECT x + 1 AS k, COUNT(*) AS n FROM t GROUP BY x + 1")),
            ("String aggregate, unordered", _s("SELECT g, GROUP_CONCAT(s) AS v FROM t GROUP BY g", postgres="SELECT g, STRING_AGG(s, ',') AS v FROM t GROUP BY g")),
            (
                "String aggregate, `ORDER BY` the primary key",
                _s(
                    "SELECT g, GROUP_CONCAT(s ORDER BY id) AS v FROM t GROUP BY g",
                    postgres="SELECT g, STRING_AGG(s, ',' ORDER BY id) AS v FROM t GROUP BY g",
                ),
            ),
            ("`ARRAY_AGG` / JSON array aggregate, ordered by the primary key", _s("SELECT g, JSON_GROUP_ARRAY(s ORDER BY id) AS v FROM t GROUP BY g", postgres="SELECT g, ARRAY_AGG(s ORDER BY id) AS v FROM t GROUP BY g", mysql=None, mariadb="SELECT g, JSON_ARRAYAGG(s ORDER BY id) AS v FROM t GROUP BY g")),
            ("`PERCENTILE_CONT` (ordered-set aggregate)", _s(None, postgres="SELECT g, PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x) AS v FROM t GROUP BY g")),
            ("`ROLLUP`", _s("SELECT g, h, COUNT(*) AS n FROM t GROUP BY ROLLUP (g, h)", sqlite=None, mysql="SELECT g, h, COUNT(*) AS n FROM t GROUP BY g, h WITH ROLLUP", mariadb="SELECT g, h, COUNT(*) AS n FROM t GROUP BY g, h WITH ROLLUP")),
            ("`GROUPING SETS`", _s("SELECT g, h, COUNT(*) AS n FROM t GROUP BY GROUPING SETS ((g), (h))", sqlite=None, mysql=None, mariadb=None)),
        ),
    ),
    (
        "Joins",
        _g(
            ("`INNER JOIN` with an aggregate", _s("SELECT d.name, SUM(t.x) AS v FROM t JOIN d ON t.g = d.id GROUP BY d.name")),
            ("`CROSS JOIN` with an aggregate", _s("SELECT COUNT(*) AS n FROM t CROSS JOIN d")),
            ("`LEFT JOIN` with an aggregate", _s("SELECT d.name, COUNT(t.id) AS v FROM d LEFT JOIN t ON t.g = d.id GROUP BY d.name")),
            ("`RIGHT JOIN` with an aggregate", _s("SELECT d.name, COUNT(t.id) AS v FROM t RIGHT JOIN d ON t.g = d.id GROUP BY d.name")),
            ("`FULL JOIN` with an aggregate", _s("SELECT d.name, COUNT(t.id) AS v FROM t FULL JOIN d ON t.g = d.id GROUP BY d.name", mysql=None, mariadb=None)),
            ("Join projection (no aggregate)", _s("SELECT t.id AS tid, d.name AS n FROM t JOIN d ON t.g = d.id")),
            ("Self-join with an aggregate", _s("SELECT a.g, COUNT(*) AS n FROM t a JOIN t b ON a.g = b.g GROUP BY a.g")),
        ),
    ),
    (
        "Projections and filters",
        _g(
            ("Projection of a table with a primary key", _s("SELECT id, g, x FROM t WHERE x > 0")),
            ("Projection of a table without a primary key", _s("SELECT a, b FROM np")),
            ("`SELECT DISTINCT`", _s("SELECT DISTINCT g, h FROM t")),
            ("`ORDER BY ... LIMIT`", _s("SELECT id, x FROM t ORDER BY x DESC, id LIMIT 5")),
        ),
    ),
    (
        "Window functions",
        _g(
            ("`ROW_NUMBER()` with `PARTITION BY`", _s("SELECT id, ROW_NUMBER() OVER (PARTITION BY g ORDER BY id) AS rn FROM t")),
            ("`SUM() OVER` with `PARTITION BY`", _s("SELECT id, SUM(x) OVER (PARTITION BY g) AS v FROM t")),
            ("`RANK()` without `PARTITION BY`", _s("SELECT id, RANK() OVER (ORDER BY x) AS rk FROM t")),
        ),
    ),
    (
        "Set operations",
        _g(
            ("`UNION`", _s("SELECT g AS k FROM t UNION SELECT id AS k FROM d")),
            ("`UNION ALL` projection", _s("SELECT id AS k FROM t UNION ALL SELECT id AS k FROM d")),
            ("Aggregate over `UNION ALL`", _s("SELECT k, COUNT(*) AS n FROM (SELECT g AS k FROM t UNION ALL SELECT id AS k FROM d) u GROUP BY k")),
            ("`INTERSECT`", _s("SELECT g AS k FROM t INTERSECT SELECT id AS k FROM d", mysql="SELECT g AS k FROM t INTERSECT SELECT id AS k FROM d")),
            ("`EXCEPT`", _s("SELECT g AS k FROM t EXCEPT SELECT id AS k FROM d")),
        ),
    ),
    (
        "CTEs and subqueries",
        _g(
            ("Simple CTE", _s("WITH c AS (SELECT g, x FROM t WHERE x > 0) SELECT g, SUM(x) AS v FROM c GROUP BY g")),
            ("Derived table", _s("SELECT g, SUM(x) AS v FROM (SELECT g, x FROM t WHERE x > 0) q GROUP BY g")),
            ("Subquery in `WHERE` (`IN`)", _s("SELECT id, x FROM t WHERE g IN (SELECT id FROM d)")),
            ("`EXISTS` subquery", _s("SELECT id, x FROM t WHERE EXISTS (SELECT 1 FROM d WHERE d.id = t.g)")),
            ("Scalar subquery in the select list", _s("SELECT id, (SELECT name FROM d WHERE d.id = t.g) AS n FROM t")),
            ("`HAVING` with an aggregate subquery", _s("SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING COUNT(*) > (SELECT SUM(id) FROM d)")),
            ("CTE that aggregates, joined to another table", _s("WITH c AS (SELECT g, SUM(x) AS s FROM t GROUP BY g) SELECT c.g, c.s, d.name FROM c JOIN d ON d.id = c.g")),
            ("Derived table that aggregates", _s("SELECT q.g, q.s FROM (SELECT g, SUM(x) AS s FROM t GROUP BY g) q WHERE q.s > 3")),
            ("Recursive CTE", _s("WITH RECURSIVE r(id, n) AS (SELECT id, 1 FROM d UNION ALL SELECT id, n + 1 FROM r WHERE n < 3) SELECT id, n FROM r")),
        ),
    ),
    (
        "Expressions",
        _g(
            ("`CASE`, `COALESCE`, arithmetic in a group key", _s("SELECT CASE WHEN x > 0 THEN 1 ELSE 0 END AS k, COALESCE(MAX(y), 0) AS v FROM t GROUP BY CASE WHEN x > 0 THEN 1 ELSE 0 END")),
            ("Nullable group key", _s("SELECT y, COUNT(*) AS n FROM t GROUP BY y")),
            ("Text group key", _s("SELECT s, COUNT(*) AS n FROM t GROUP BY s")),
            ("Nondeterministic function (`RANDOM()`, `RAND()`)", _s("SELECT id, RANDOM() AS r FROM t", mysql="SELECT id, RAND() AS r FROM t", mariadb="SELECT id, RAND() AS r FROM t")),
        ),
    ),
]


def _family(spec: str) -> str:
    return spec.split(":")[0]


def _pick(sql: Sql, spec: str) -> Optional[str]:
    fam = _family(spec)
    return sql[fam] if fam in sql else sql["*"]


def _run_cli(argv: Sequence[str], cwd: Path) -> Tuple[int, str, str]:
    from matview import cli

    out, err = io.StringIO(), io.StringIO()
    old = os.getcwd()
    os.chdir(cwd)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:  # argparse
                rc = int(e.code or 0)
    finally:
        os.chdir(old)
    return rc, out.getvalue(), err.getvalue()


# Limitations every MySQL/MariaDB view carries (the table is compiled with --ignore-limitations).
ALWAYS_PRESENT = {"MYSQL_NO_TRUNCATE_TRIGGER"}


def compile_cell(sql: str, spec: str, cwd: Path) -> str:
    """The strategy cell for ``sql`` on ``spec`` (a ``family:version`` target)."""
    view = f"CREATE VIEW v AS {sql}"
    rc, out, err = _run_cli(["diff", "--schema", "schema.sql", "--view", view, "--dialect", spec, "--json", "--ignore-limitations"], cwd)
    if rc == 0:
        d = json.loads(out)["views"]["v"]["diagnostics"]
        blocking = sorted({l["code"] for l in d.get("engine_limitations", [])} - ALWAYS_PRESENT)
        if blocking:
            return "refused (" + ", ".join(f"`{c}`" for c in blocking) + ")"
        return f"tier {d['tier']}"
    codes = re.findall(r"^\s+- \[([A-Z_]+)\]", err, flags=re.M)
    if codes:
        return "refused (" + ", ".join(f"`{c}`" for c in codes) + ")"
    return "not supported"


def render_features() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        (cwd / "schema.sql").write_text(SCHEMA, encoding="utf-8")
        lines: List[str] = []
        head = "| Feature | " + " | ".join(name for name, _ in TARGETS) + " |"
        for cat, items in FEATURES:
            lines.append(f"**{cat}**")
            lines.append("")
            lines.append(head)
            lines.append("| --- |" + " --- |" * len(TARGETS))
            for label, sql in items:
                cells = [("n/a" if _pick(sql, spec) is None else compile_cell(_pick(sql, spec) or "", spec, cwd)) for _, spec in TARGETS]
                lines.append(f"| {label} | " + " | ".join(cells) + " |")
            lines.append("")
        return "\n".join(lines).rstrip("\n")


def _help_text() -> str:
    env_cols = os.environ.get("COLUMNS")
    os.environ["COLUMNS"] = "100"
    try:
        rc, out, err = _run_cli(["--help"], ROOT)
    finally:
        if env_cols is None:
            os.environ.pop("COLUMNS", None)
        else:
            os.environ["COLUMNS"] = env_cols
    assert rc == 0, err
    return out


def cli_options() -> List[Tuple[str, str]]:
    """``(option signature, help text)`` for every option but ``--help``, in ``--help`` order."""
    text = _help_text()
    section = text.split("\noptions:\n", 1)[1]
    items: List[Tuple[str, List[str]]] = []
    for line in section.splitlines():
        if re.match(r"^  -", line):
            sig, _, rest = line[2:].partition("  ")
            items.append((sig.strip(), [rest.strip()] if rest.strip() else []))
        elif line.strip():
            items[-1][1].append(line.strip())
    result = []
    for sig, parts in items:
        if sig.startswith("-h,"):
            continue
        result.append((sig, " ".join(parts)))
    return result


def render_cli_options() -> str:
    rows = ["| Option | Meaning (the `--help` text) |", "| --- | --- |"]
    for sig, help_text in cli_options():
        rows.append(f"| `{sig}` | {help_text.replace('|', chr(92) + '|')} |")
    return "\n".join(rows)


EXIT_MEANINGS: Dict[int, str] = {
    0: "Success (also `diff` without `--exit-code`).",
    1: "`--check-drift` found a view that is not `ok` (and `--repair` was not given), or `diff --exit-code` found pending changes.",
    2: "Usage error, compilation error (`ERROR: ...`), or a refusal (`WARNING: Refusing ...`, `--strict`).",
    3: "A published view cannot be replaced safely; the message says why.",
    4: "The connection's transaction cannot be owned.",
}


def exit_code_constants() -> Dict[str, int]:
    text = (ROOT / "matview" / "cli.py").read_text(encoding="utf-8")
    return {n: int(c) for n, c in re.findall(r"^(EXIT_[A-Z_]+) = (\d+)", text, flags=re.M)}


def render_exit_codes() -> str:
    consts = exit_code_constants()
    assert set(consts.values()) | {0, 1, 2} == set(EXIT_MEANINGS), f"EXIT_MEANINGS out of date: {consts}"
    rows = ["| Exit code | Meaning |", "| --- | --- |"]
    for code in sorted(EXIT_MEANINGS):
        rows.append(f"| {code} | {EXIT_MEANINGS[code]} |")
    return "\n".join(rows)


def render_strategies() -> str:
    from matview.diagnostics import Strategy
    from matview.engines import MaintenanceStrategy

    tiers = {
        MaintenanceStrategy.ALGEBRAIC_DELTA: (1, "Applies the row's delta to the affected result rows.", (Strategy.ALGEBRAIC_DELTA, Strategy.CASCADE_PARENT_REBUILD)),
        MaintenanceStrategy.GROUP_SCOPED_DELTA: (2, "Recomputes the affected groups (or window partitions) from the source tables.", (Strategy.GROUP_SCOPED_RECOMPUTE, Strategy.SCOPED_REFRESH)),
        MaintenanceStrategy.ATOMIC_QUERY_SYNC: (3, "Recomputes the whole result.", (Strategy.FULL_REFRESH,)),
    }
    assert set(tiers) == set(MaintenanceStrategy), "a new MaintenanceStrategy needs a row here"
    rows = ["| Tier | Strategy as printed by `diff` | Announced as | Work per source-row change |", "| --- | --- | --- | --- |"]
    for ms, (tier, work, names) in sorted(tiers.items(), key=lambda kv: kv[1][0]):
        rows.append(f"| {tier} | `{ms.value}` | " + ", ".join(f"`{n.value}`" for n in names) + f" | {work} |")
    return "\n".join(rows)


def slug(heading: str) -> str:
    """GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens."""
    s = re.sub(r"[^\w\- ]", "", heading.strip().lower().replace("`", ""))
    return s.replace(" ", "-")


def guide_headings(text: str) -> List[Tuple[int, str]]:
    """``(level, title)`` of every heading outside fenced code blocks."""
    result: List[Tuple[int, str]] = []
    fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
        elif not fence:
            m = re.match(r"^(#{1,6}) +(.+?)\s*$", line)
            if m:
                result.append((len(m.group(1)), m.group(2)))
    return result


def render_toc() -> str:
    lines: List[str] = []
    for level, title in guide_headings(GUIDE.read_text(encoding="utf-8")):
        if level == 2:
            lines.append(f"- [{title}](#{slug(title)})")
        elif level == 3:
            lines.append(f"  - [{title}](#{slug(title)})")
    return "\n".join(lines)


def emitted_codes() -> Dict[str, str]:
    """Every diagnostic or limitation code the compiler can emit, with where it is defined."""
    found: Dict[str, str] = {}
    for path in sorted((ROOT / "matview").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT).as_posix()
        for m in re.finditer(r'^([A-Z][A-Z0-9_]+) = "\1"', text, flags=re.M):
            found.setdefault(m.group(1), rel)
        for m in re.finditer(r'\bcode="([A-Z][A-Z0-9_]+)"', text):
            found.setdefault(m.group(1), rel)
    from matview.engines import PER_CODE_OPT_IN_LIMITATIONS

    for c in PER_CODE_OPT_IN_LIMITATIONS:
        found.setdefault(c, "matview/engines.py")
    return found


def render_diagnostics() -> str:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import guide_diagnostics_catalog

    return guide_diagnostics_catalog.render()


RENDERERS: Dict[str, Callable[[], str]] = {
    "toc": render_toc,
    "cli-options": render_cli_options,
    "exit-codes": render_exit_codes,
    "strategies": render_strategies,
    "features": render_features,
    "diagnostics": render_diagnostics,
}


def block_bounds(text: str, name: str) -> Optional[Tuple[int, int]]:
    begin = f"<!-- BEGIN GENERATED: {name} -->\n"
    end = f"<!-- END GENERATED: {name} -->"
    i = text.find(begin)
    if i < 0:
        return None
    j = text.index(end, i)
    return i + len(begin), j


def guide_block(text: str, name: str) -> Optional[str]:
    b = block_bounds(text, name)
    return None if b is None else text[b[0] : b[1]].rstrip("\n")


def main(argv: Sequence[str]) -> int:
    text = GUIDE.read_text(encoding="utf-8")
    if "--print" in argv:
        print(RENDERERS[argv[argv.index("--print") + 1]]())
        return 0
    status = 0
    for name, render in RENDERERS.items():
        current = guide_block(text, name)
        want = render().rstrip("\n")
        if current is None:
            print(f"GUIDE.md has no generated block {name}", file=sys.stderr)
            status = 1
        elif current != want:
            if "--write" in argv:
                bounds = block_bounds(text, name)
                assert bounds is not None
                text = text[: bounds[0]] + want + "\n" + text[bounds[1] :]
            else:
                print(f"GUIDE.md block {name} is stale; run scripts/render_guide_tables.py --write", file=sys.stderr)
                status = 1
    if "--write" in argv:
        GUIDE.write_text(text, encoding="utf-8")
        return 0
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
