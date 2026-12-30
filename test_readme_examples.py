#!/usr/bin/env python3
"""Execute the user documentation's examples and check its links and CI matrix.

The documents are README.md, GUIDE.md, CONTRIBUTING.md and docs/internal-api.md
(``DOCS``). Their fenced-code convention (documented in CONTRIBUTING.md, "Executable
documentation"):

* Every ``python``, ``sh``, ``bash`` or ``console`` block must carry either
  ``run`` or ``no-run`` in its info string. An unmarked block fails this test,
  so no example is silently unverified.
* ``python run`` blocks are executed one by one, each in a fresh interpreter
  (``sys.executable``) with the repository root on ``PYTHONPATH``, in a
  temporary working directory. They must be self-contained.
* ``sh run`` blocks of one document are executed in document order by
  ``bash -euo pipefail`` in one shared temporary working directory (state such
  as ``app.db`` carries over between them). ``python3`` resolves to
  ``sys.executable``, the repository root is on ``PYTHONPATH`` and
  ``matview_sync.py`` is linked into the working directory, as if the commands
  ran from a checkout.
* A ``sql file=NAME`` block is written to ``NAME`` in that document's shared
  directory before the first ``sh run`` block executes.
* A ``text output`` block directly after a ``run`` block holds that block's
  exact expected standard output (trailing whitespace on each line ignored).
* ``no-run`` blocks are only syntax-checked (``compile()`` for Python,
  ``bash -n`` for shell).

Links are checked in every document: internal anchors, relative file links
(including the anchor when the target is one of ``DOCS``) and links to
``TODO.md`` items by exact title. The CI matrix tables in GUIDE.md
(between ``<!-- BEGIN GENERATED: ci-matrix -->`` and
``<!-- END GENERATED: ci-matrix -->``) must equal the rendering of
.github/workflows/ci.yml, ci-extended.yml and ci-deferred.yml produced here; run
``python3 test_readme_examples.py --print-matrix`` to regenerate them.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
README = ROOT / "README.md"
GUIDE = ROOT / "GUIDE.md"
CONTRIBUTING = ROOT / "CONTRIBUTING.md"
INTERNAL_API = ROOT / "docs" / "internal-api.md"
DOCS = (README, GUIDE, CONTRIBUTING, INTERNAL_API)
TODO = ROOT / "TODO.md"
TODO_DONE = ROOT / "TODO-DONE.md"
WORKFLOWS = ROOT / ".github" / "workflows"
EXEC_LANGS = {"python", "sh", "bash", "console"}
SHELL_LANGS = {"sh", "bash", "console"}
MATRIX_BEGIN = "<!-- BEGIN GENERATED: ci-matrix -->"
MATRIX_END = "<!-- END GENERATED: ci-matrix -->"
ENGINES_BEGIN = "<!-- BEGIN GENERATED: engines -->"
ENGINES_END = "<!-- END GENERATED: engines -->"
# README.md is the user-facing front page, not a reference: it has a hard size
# cap, and the patterns below (progress notes, PR numbers, dates, the internal
# Python API) belong in GUIDE.md, CONTRIBUTING.md, docs/ or TODO.md.
README_MAX_LINES = 300
# Flags of other tools that the documents mention: `pg_restore` and
# `scripts/sql_showcase.py` (`--write` regenerates the showcase pages).
EXTERNAL_FLAGS = frozenset({"--disable-triggers", "--write"})
README_BANNED = (
    (r"\bReview\s+\d+\b", "a numbered review note"),
    (r"\bPR\s*#\s*\d+", "a PR number"),
    (r"\b(?:pull request|issue)\s+#\d+", "a PR or issue number"),
    (r"\b20\d\d-\d\d-\d\d\b", "a date"),
    (r"(?i)\b(?:progress note|work in progress|FIXME|XXX)\b|\bTODO:", "progress or TODO-like text"),
    (r"(?i)\bStage\s+\d+\b", "an implementation-stage name"),
    (r"MaterializedViewManager|register_view\(|\bimport matview\b|\bplan\.", "the internal Python API"),
)
EXAMPLE_TIMEOUT_S = 300


@dataclass(frozen=True)
class Block:
    lang: str
    attrs: Tuple[str, ...]
    body: str
    line: int  # 1-based line of the opening fence

    @property
    def runs(self) -> bool:
        return "run" in self.attrs

    def attr_value(self, key: str) -> Optional[str]:
        for a in self.attrs:
            if a.startswith(key + "="):
                return a[len(key) + 1 :]
        return None


_FENCE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")


def parse_blocks(text: str) -> List[Block]:
    """Return the fenced code blocks of a Markdown document, in order."""
    blocks: List[Block] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        m = _FENCE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        fence, info = m.group(1), m.group(2).strip()
        start = i
        body: List[str] = []
        i += 1
        while i < len(lines) and not (
            lines[i].startswith(fence[0] * len(fence)) and lines[i].strip() == lines[i].strip()[0] * len(lines[i].strip())
        ):
            body.append(lines[i])
            i += 1
        if i >= len(lines):
            raise ValueError(f"line {start + 1}: unterminated code fence")
        words = info.split()
        lang = words[0].lower() if words else ""
        blocks.append(Block(lang, tuple(words[1:]), "\n".join(body) + "\n", start + 1))
        i += 1
    return blocks


def _strip_prose_only(text: str) -> str:
    """Text with Markdown link targets removed (they can contain `--` in anchors)."""
    return re.sub(r"\]\([^)]*\)", "]", text)


def _expected_output(blocks: Sequence[Block], idx: int) -> Optional[str]:
    if idx + 1 < len(blocks):
        nxt = blocks[idx + 1]
        if nxt.lang == "text" and "output" in nxt.attrs:
            return nxt.body
    return None


def _normalize(out: str) -> str:
    return "\n".join(line.rstrip() for line in out.strip("\n").split("\n"))


def _write_sqlite3_stand_in(path: Path) -> None:
    """Write an executable `sqlite3 DB "SQL"` stand-in on the Python module.

    It executes each statement as soon as `sqlite3.complete_statement` reports
    it complete (as the CLI does), so a `;` inside a `CREATE TRIGGER ... BEGIN
    ... END` body or a string literal does not end the statement.
    """
    path.write_text(
        f'#!{sys.executable}\nimport sqlite3, sys\n'
        "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "cur = c.cursor()\n"
        "pending = ''\n"
        "for char in sys.argv[2]:\n"
        "    pending += char\n"
        "    if char == ';' and sqlite3.complete_statement(pending):\n"
        "        for row in cur.execute(pending):\n"
        "            print('|'.join('' if v is None else str(v) for v in row))\n"
        "        pending = ''\n"
        "if pending.strip():\n"
        "    for row in cur.execute(pending):\n"
        "        print('|'.join('' if v is None else str(v) for v in row))\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _env(workdir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    shim = workdir / ".bin"
    shim.mkdir(exist_ok=True)
    for name in ("python3", "python"):
        # A wrapper, not a symlink: a symlink to a virtualenv's interpreter
        # resolves to the base interpreter and loses the venv's packages.
        wrapper = shim / name
        if not wrapper.exists():
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
    if shutil.which("sqlite3") is None:
        # The examples write with the `sqlite3` shell; where it is not
        # installed, a minimal stand-in on the Python module gives the same
        # `sqlite3 DB "SQL"` behaviour (rows printed `|`-separated).
        stand_in = shim / "sqlite3"
        if not stand_in.exists():
            _write_sqlite3_stand_in(stand_in)
    env["PATH"] = f"{shim}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.pop("POSTGRES_DSN", None)
    env.pop("MYSQL_DSN", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(cmd: Sequence[str], workdir: Path, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        cwd=workdir,
        env=_env(workdir),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=EXAMPLE_TIMEOUT_S,
    )


# --------------------------------------------------------------------------
# GitHub-style heading anchors and link checks
# --------------------------------------------------------------------------


def github_slug(heading: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def heading_anchors(text: str) -> List[str]:
    anchors: List[str] = []
    seen: Dict[str, int] = {}
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
        if not m:
            continue
        slug = github_slug(m.group(2))
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        anchors.append(slug if n == 0 else f"{slug}-{n}")
    return anchors


def _strip_code(text: str) -> str:
    out: List[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append("")
            continue
        out.append("" if in_fence else line)
    return "\n".join(out)


_LINK_RE = re.compile(r"(?<!!)\[((?:[^\[\]]|`[^`]*`)+)\]\(([^)\s]+)\)")


def markdown_links(text: str) -> List[Tuple[str, str]]:
    return _LINK_RE.findall(_strip_code(text))


def todo_titles(todo_text: str) -> List[str]:
    return re.findall(r"^- \[[ x]\] \*\*(.+?)\*\*", todo_text, flags=re.MULTILINE)


# --------------------------------------------------------------------------
# CI matrix rendering
# --------------------------------------------------------------------------


def load_workflow(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except ImportError:
        from test_strength_reporting import _stdlib_yaml_parse

        return _stdlib_yaml_parse(text)


_EXPR_RE = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}")


def _subst(value: Any, row: Dict[str, Any]) -> str:
    # GitHub Actions evaluates an undefined matrix property to ''.
    def repl(m: "re.Match[str]") -> str:
        return str(row.get(m.group(1), ""))

    return _EXPR_RE.sub(repl, str(value))


# Matrix axes that only split one job's work into parallel shards (for
# example the scale-3 fuzz `--seed-shard` index). The README lists such a job
# once, with the axis rendered as its value range ("0-10"), not once per shard.
_WORK_SPLIT_AXES = frozenset({"shard", "part"})


def _split_axis_label(values: List[Any]) -> str:
    ints = [v for v in values if isinstance(v, int) and not isinstance(v, bool)]
    if values and len(ints) == len(values) and ints == list(range(ints[0], ints[0] + len(ints))):
        return f"{ints[0]}-{ints[-1]}" if len(ints) > 1 else str(ints[0])
    return ",".join(str(v) for v in values)


def _matrix_rows(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Matrix combinations with GitHub's `include` semantics: an include entry
    extends every combination whose axis values it does not overwrite, and is
    a combination of its own when it extends none."""
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    if not matrix:
        return [{}]
    if "exclude" in matrix:
        raise ValueError("matrix exclude is not supported by the README renderer")
    axes = {k: v for k, v in matrix.items() if k != "include"}
    rows: List[Dict[str, Any]] = [{}]
    for key, values in axes.items():
        if key in _WORK_SPLIT_AXES:
            rows = [dict(r, **{key: _split_axis_label(list(values))}) for r in rows]
        else:
            rows = [dict(r, **{key: v}) for r in rows for v in values]
    if not axes:
        rows = []
    added: List[Dict[str, Any]] = []
    for entry in matrix.get("include") or []:
        extended = False
        for row in rows:
            if all(row.get(k) == v for k, v in entry.items() if k in axes):
                row.update(entry)
                extended = True
        if not extended:
            added.append(dict(entry))
    return rows + added


def _job_runs_tests(job: Dict[str, Any]) -> bool:
    # suite_parts.py runs test_matview_sync.py in parts, and gate_commands.py runs
    # the gate's native modules (ci-deferred.yml); the sqlite-mutation job runs only
    # mutation_testing.py.
    return any(any(program in str(s.get("run", "")) for program in
                   ("test_matview_sync.py", "mutation_testing.py", "scripts/suite_parts.py",
                    "scripts/gate_commands.py"))
               for s in job.get("steps") or [])


def _job_python(job: Dict[str, Any], row: Dict[str, Any]) -> str:
    for step in job.get("steps") or []:
        if "setup-python" in str(step.get("uses", "")):
            return _subst((step.get("with") or {}).get("python-version", "?"), row)
    return "runner default"


def _job_database(job: Dict[str, Any], row: Dict[str, Any]) -> str:
    images: List[str] = []
    for svc in (job.get("services") or {}).values():
        images.append(_subst(svc.get("image", ""), row))
    for key in ("image", "pg-image", "mysql-image"):
        if row.get(key):
            images.append(str(row[key]))
    for step in job.get("steps") or []:
        env = step.get("env") or {}
        if "docker run" in str(step.get("run", "")):
            # A server container started by an explicit `docker run` step takes
            # its image from a <ENGINE>_IMAGE step variable (MYSQL_IMAGE,
            # POSTGRES_IMAGE).
            for key, value in env.items():
                if str(key).endswith("_IMAGE"):
                    img = _subst(value, row)
                    if img:
                        images.append(img)
    images = list(dict.fromkeys(i for i in images if i))
    if images:
        return ", ".join(f"`{i}`" for i in images)
    driver = row.get("pip-pkg") or row.get("sqlite-engine") or row.get("engine")
    if not driver and row.get("backend") not in (None, "", "sqlite"):
        driver = row["backend"]
    if driver:  # one package, or several for a cell that runs several drivers
        return "SQLite via " + ", ".join(f"`{d}`" for d in str(driver).split())
    return "SQLite bundled with CPython (`sqlite3`)"


def gate_server_flags(workflow: Dict[str, Any]) -> Dict[str, Tuple[str, ...]]:
    """Server arguments each PR-gate `docker run` step passes after its image.

    Maps the rendered image (e.g. ``postgres:15``) to the argument tuple that
    follows ``"$<ENGINE>_IMAGE"`` on the step's (continuation-joined)
    ``docker run`` command line."""
    flags: Dict[str, Tuple[str, ...]] = {}
    for job in (workflow.get("jobs") or {}).values():
        if not _job_runs_tests(job):
            continue
        for row in _matrix_rows(job):
            for step in job.get("steps") or []:
                lines = str(step.get("run", "")).replace("\\\n", " ").splitlines()
                run_lines = [ln for ln in lines if re.match(r"\s*docker\s+run\b", ln)]
                for key, value in (step.get("env") or {}).items():
                    if not str(key).endswith("_IMAGE"):
                        continue
                    for ln in run_lines:
                        tokens = shlex.split(ln)
                        if f"${key}" in tokens:
                            flags[_subst(value, row)] = tuple(tokens[tokens.index(f"${key}") + 1:])
    return flags


def render_matrix_rows(workflow: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    rows: List[Tuple[str, str, str]] = []
    for job in (workflow.get("jobs") or {}).values():
        if not _job_runs_tests(job):
            continue
        for row in _matrix_rows(job):
            rows.append((_subst(job.get("name", ""), row), _job_python(job, row), _job_database(job, row)))
    return rows


def render_matrix() -> str:
    parts: List[str] = []
    for title, fname in (
        ("PR gate ([`ci.yml`](.github/workflows/ci.yml); required, every pull request; fixed fuzz seeds only)", "ci.yml"),
        ("Extended random-seed fuzz ([`ci-extended.yml`](.github/workflows/ci-extended.yml); every push to master (a burst runs its newest tip), every 6 hours and on demand; not a merge gate, failures open an issue)", "ci-extended.yml"),
        ("Deferred compatibility sweep ([`ci-deferred.yml`](.github/workflows/ci-deferred.yml); nightly, scale-3 fuzz weekly; not a merge gate, scheduled failures open an issue)", "ci-deferred.yml"),
    ):
        parts.append(f"{title}:\n")
        parts.append("| CI job | Python | Database |")
        parts.append("| --- | --- | --- |")
        for name, py, db in render_matrix_rows(load_workflow(WORKFLOWS / fname)):
            parts.append(f"| {name} | {py} | {db} |")
        parts.append("")
    return "\n".join(parts).rstrip("\n")


def readme_matrix_section(text: str) -> str:
    start = text.index(MATRIX_BEGIN) + len(MATRIX_BEGIN)
    end = text.index(MATRIX_END)
    return text[start:end].strip("\n")


_SERVER_IMAGES = (
    # (image name, product, label prefix) - most specific first
    ("percona/percona-distribution-postgresql", "PostgreSQL", "Percona "),
    ("percona/percona-server", "MySQL", "Percona "),
    ("postgres", "PostgreSQL", ""),
    ("mysql", "MySQL", ""),
    ("mariadb", "MariaDB", ""),
)


def _version_key(v: str) -> Tuple[Any, ...]:
    return tuple(int(x) if x.isdigit() else x for x in re.split(r"[.]", v))


def _engine_cells(rows: Sequence[Tuple[str, str, str]]) -> Tuple[Dict[str, List[str]], List[str]]:
    """Per product, the server versions (or SQLite builds) and the Python versions of workflow rows."""
    products: Dict[str, List[str]] = {"SQLite": [], "PostgreSQL": [], "MySQL": [], "MariaDB": []}
    pythons: List[str] = []
    for _, py, db in rows:
        if re.fullmatch(r"\d+\.\d+", py) and py not in pythons:
            pythons.append(py)
        images = re.findall(r"`([^`:]+):([^`]+)`", db)
        if not images:
            labels = ["Python `sqlite3`"] if "bundled with CPython" in db else db.removeprefix("SQLite via ").split(", ")
            products["SQLite"] += [label for label in labels if label not in products["SQLite"]]
            continue
        for image, tag in images:
            for name, product, prefix in _SERVER_IMAGES:
                if image == name:
                    if prefix + tag not in products[product]:
                        products[product].append(prefix + tag)
                    break
            else:
                raise AssertionError(f"unknown server image {image!r} in the CI workflows: extend _SERVER_IMAGES")
    return products, pythons


def render_engines() -> str:
    gate, gate_py = _engine_cells(render_matrix_rows(load_workflow(WORKFLOWS / "ci.yml")))
    nightly, nightly_py = _engine_cells(render_matrix_rows(load_workflow(WORKFLOWS / "ci-deferred.yml")))
    lines = ["| Database | Tested on every pull request | Also tested nightly |", "| --- | --- | --- |"]
    for product in ("SQLite", "PostgreSQL", "MySQL", "MariaDB"):
        sort = (lambda xs: xs) if product == "SQLite" else (lambda xs: sorted(xs, key=lambda x: _version_key(x.split()[-1])))
        extra = [v for v in nightly[product] if v not in gate[product]]
        fmt = lambda v: v  # noqa: E731
        lines.append(
            f"| {product} | {', '.join(fmt(v) for v in sort(gate[product]))} | {', '.join(fmt(v) for v in sort(extra))} |"
        )
    pythons = sorted(set(gate_py) | set(nightly_py), key=_version_key)
    lines += [
        "",
        f"Python versions: {', '.join(pythons)}. Server versions are the tags of the images CI runs, so each is the current patch release of that line; the SQLite version is whatever the Python build or driver bundles. Generated from the workflow files and checked by `test_readme_examples.py`: [CI matrix](GUIDE.md#ci-matrix).",
    ]
    return "\n".join(lines)


def readme_engines_section(text: str) -> str:
    start = text.index(ENGINES_BEGIN) + len(ENGINES_BEGIN)
    end = text.index(ENGINES_END)
    return text[start:end].strip("\n")


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


_SQLITE_OPENERS = ("sqlite3 ", "sqlite3.connect(")
_SQLITE_WRITE_WORDS = ("insert", "update", "delete", "replace", "executemany", "executescript")
_SQLITE_WRITER_SETUP = ("recursive_triggers = on", "configure_sqlite_connection(")


def unconfigured_sqlite_writers(body: str) -> List[str]:
    """Return the first line of each segment of ``body`` (one per ``sqlite3``
    CLI invocation, the rest being one segment) that opens a SQLite connection
    (the ``sqlite3`` CLI or ``sqlite3.connect(``), writes, and does not first enable
    ``PRAGMA recursive_triggers = ON`` (directly or through
    ``configure_sqlite_connection``). Every connection that writes source
    tables needs it; read-only connections do not."""
    segments: List[str] = []
    for line in body.split("\n"):
        if line.startswith("sqlite3 ") or not segments:
            segments.append("")
        segments[-1] += line + "\n"
    bad: List[str] = []
    for seg in segments:
        low = seg.lower()
        if not any(o in low for o in _SQLITE_OPENERS):
            continue
        writes = [low.index(w) for w in _SQLITE_WRITE_WORDS if w in low]
        setup = [low.index(w) for w in _SQLITE_WRITER_SETUP if w in low]
        if writes and (not setup or min(setup) > min(writes)):
            bad.append(seg.strip().split("\n")[0])
    return bad


class DocBlocks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = {d.name: parse_blocks(d.read_text(encoding="utf-8")) for d in DOCS}

    def test_every_executable_block_is_marked(self) -> None:
        for doc, blocks in self.docs.items():
            for b in blocks:
                if b.lang in EXEC_LANGS:
                    with self.subTest(doc=doc, line=b.line):
                        marks = {"run", "no-run"} & set(b.attrs)
                        self.assertEqual(len(marks), 1, f"{doc}:{b.line}: ```{b.lang} block needs exactly one of run/no-run")

    def test_sqlite_writer_examples_enable_recursive_triggers(self) -> None:
        # The detector must flag a writer that omits the setting or sets it too
        # late, and accept read-only connections and configured writers.
        self.assertEqual(unconfigured_sqlite_writers('sqlite3 a.db "INSERT INTO t VALUES (1)"'), ['sqlite3 a.db "INSERT INTO t VALUES (1)"'])
        self.assertEqual(len(unconfigured_sqlite_writers('sqlite3 a.db "INSERT INTO t VALUES (1); PRAGMA recursive_triggers = ON"')), 1)
        self.assertEqual(len(unconfigured_sqlite_writers('c = sqlite3.connect("a")\nc.executemany("INSERT INTO t VALUES (?)", [])')), 1)
        self.assertEqual(unconfigured_sqlite_writers('sqlite3 a.db "SELECT * FROM t"'), [])
        self.assertEqual(unconfigured_sqlite_writers('sqlite3 a.db "PRAGMA recursive_triggers = ON; INSERT INTO t VALUES (1)"'), [])
        self.assertEqual(unconfigured_sqlite_writers('c = M.configure_sqlite_connection(sqlite3.connect("a"))\nc.execute("INSERT INTO t VALUES (1)")'), [])
        for doc, blocks in self.docs.items():
            for b in blocks:
                if b.lang in EXEC_LANGS:
                    with self.subTest(doc=doc, line=b.line):
                        self.assertEqual(unconfigured_sqlite_writers(b.body), [], f"{doc}:{b.line}: SQLite writer without PRAGMA recursive_triggers = ON")

    def test_output_blocks_follow_a_run_block(self) -> None:
        for doc, blocks in self.docs.items():
            for i, b in enumerate(blocks):
                if b.lang == "text" and "output" in b.attrs:
                    with self.subTest(doc=doc, line=b.line):
                        self.assertTrue(i > 0 and blocks[i - 1].runs, f"{doc}:{b.line}: output block without a preceding run block")

    def test_there_are_runnable_examples(self) -> None:
        everything = [b for blocks in self.docs.values() for b in blocks]
        # The command line is the product: its examples are the primary check.
        # The internal Python API keeps its own executed examples.
        self.assertGreaterEqual(sum(1 for b in everything if b.lang in SHELL_LANGS and b.runs), 8)
        self.assertGreaterEqual(sum(1 for b in self.docs[INTERNAL_API.name] if b.lang == "python" and b.runs), 1)
        readme = self.docs[README.name]
        self.assertGreaterEqual(sum(1 for b in readme if b.lang in SHELL_LANGS and b.runs), 5)
        self.assertEqual([b.line for b in readme if b.lang == "python"], [], "README.md is CLI-first: no Python examples")
        self.assertEqual(
            [b.line for b in self.docs[GUIDE.name] if b.lang == "python"],
            [],
            "GUIDE.md documents the command line: Python examples belong in docs/internal-api.md",
        )

    def test_python_examples(self) -> None:
        for doc, blocks in self.docs.items():
            for i, b in enumerate(blocks):
                if b.lang != "python" or not b.runs:
                    continue
                with self.subTest(doc=doc, line=b.line), tempfile.TemporaryDirectory() as tmp:
                    res = _run([sys.executable, "-"], Path(tmp), stdin=b.body)
                    self.assertEqual(res.returncode, 0, f"{doc}:{b.line} failed:\n{res.stdout}\n{res.stderr}")
                    expected = _expected_output(blocks, i)
                    if expected is not None:
                        self.assertEqual(_normalize(res.stdout), _normalize(expected), f"{doc}:{b.line}: output differs")

    def test_shell_examples(self) -> None:
        for doc, blocks in self.docs.items():
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                (work / "matview_sync.py").symlink_to(ROOT / "matview_sync.py")
                for b in blocks:
                    name = b.attr_value("file")
                    if name is not None:
                        self.assertNotIn("/", name)
                        (work / name).write_text(b.body, encoding="utf-8")
                for i, b in enumerate(blocks):
                    if b.lang not in SHELL_LANGS or not b.runs:
                        continue
                    with self.subTest(doc=doc, line=b.line):
                        res = _run(["bash", "-euo", "pipefail", "-c", b.body], work)
                        self.assertEqual(res.returncode, 0, f"{doc}:{b.line} failed:\n{res.stdout}\n{res.stderr}")
                        expected = _expected_output(blocks, i)
                        if expected is not None:
                            self.assertEqual(_normalize(res.stdout), _normalize(expected), f"{doc}:{b.line}: output differs")

    def test_no_run_blocks_are_syntactically_valid(self) -> None:
        for doc, blocks in self.docs.items():
            for b in blocks:
                if b.runs or b.lang not in EXEC_LANGS:
                    continue
                with self.subTest(doc=doc, line=b.line):
                    if b.lang == "python":
                        compile(b.body, f"{doc}:{b.line}", "exec")
                    else:
                        res = subprocess.run(["bash", "-n"], input=b.body, capture_output=True, text=True)
                        self.assertEqual(res.returncode, 0, f"{doc}:{b.line}: {res.stderr}")


class DocLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.texts = {d.name: d.read_text(encoding="utf-8") for d in DOCS}
        cls.anchors = {name: set(heading_anchors(text)) for name, text in cls.texts.items()}
        cls.links = {name: markdown_links(text) for name, text in cls.texts.items()}

    def test_internal_anchors_exist(self) -> None:
        for doc, links in self.links.items():
            for _, target in links:
                if target.startswith("#"):
                    with self.subTest(doc=doc, target=target):
                        self.assertIn(target[1:], self.anchors[doc])

    def test_relative_file_links_exist(self) -> None:
        by_path = {d.resolve(): self.anchors[d.name] for d in DOCS}
        for d in DOCS:
            for _, target in self.links[d.name]:
                if target.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                path, _, anchor = target.partition("#")
                resolved = (d.parent / path).resolve()
                with self.subTest(doc=d.name, target=target):
                    self.assertTrue(resolved.exists(), f"{d.name} links to missing {path}")
                    if anchor and resolved in by_path:
                        self.assertIn(anchor, by_path[resolved], f"{d.name} links to a missing anchor in {path}")

    def test_todo_links_name_existing_items(self) -> None:
        named_total = 0
        for backlog in (TODO, TODO_DONE):
            titles = todo_titles(backlog.read_text(encoding="utf-8"))
            for doc, links in self.links.items():
                named = [label for label, target in links if Path(target).name == backlog.name and Path(label).name != backlog.name and not label.startswith("`")]
                named_total += len(named)
                for label in named:
                    with self.subTest(doc=doc, label=label):
                        self.assertIn(label, titles, f"{doc} names a {backlog.name} item that does not exist (by exact title)")
        self.assertGreater(named_total, 0)


class ReadmeScope(unittest.TestCase):
    """README.md is the short user-facing front page; details live elsewhere.

    Rule (AGENTS.md "Documentation"): reference material goes to GUIDE.md,
    internals and design to CONTRIBUTING.md and docs/, open work to TODO.md.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = README.read_text(encoding="utf-8")

    def test_readme_stays_short(self) -> None:
        n = len(self.text.splitlines())
        self.assertLessEqual(
            n,
            README_MAX_LINES,
            f"README.md has {n} lines (cap {README_MAX_LINES}): move reference material to GUIDE.md, "
            "internals to CONTRIBUTING.md or docs/, open work to TODO.md",
        )

    def test_readme_has_no_progress_notes_or_internals(self) -> None:
        for pattern, what in README_BANNED:
            for m in re.finditer(pattern, self.text):
                line = self.text.count("\n", 0, m.start()) + 1
                with self.subTest(pattern=pattern, line=line):
                    self.fail(f"README.md:{line} contains {what} ({m.group(0)!r}); it belongs in GUIDE.md, CONTRIBUTING.md, docs/ or TODO.md")

    def test_guide_has_no_progress_notes_either(self) -> None:
        text = GUIDE.read_text(encoding="utf-8")
        for pattern, what in README_BANNED[:4]:
            for m in re.finditer(pattern, text):
                line = text.count("\n", 0, m.start()) + 1
                with self.subTest(pattern=pattern, line=line):
                    self.fail(f"GUIDE.md:{line} contains {what} ({m.group(0)!r}): describe behaviour, not history")

    def test_banned_patterns_detect_what_they_name(self) -> None:
        samples = ["Review 12 progress", "see PR #314", "pull request #5", "as of 2026-11-24", "TODO: fix", "Stage 3 bracket", "manager = MaterializedViewManager(conn)", "plan.strategy"]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(any(re.search(pat, sample) for pat, _ in README_BANNED), sample)

    def test_readme_links_the_reference_documents(self) -> None:
        for target in ("GUIDE.md", "CONTRIBUTING.md", "docs/", "TODO.md"):
            with self.subTest(target=target):
                self.assertIn(f"]({target}", self.text)

    def test_engine_table_matches_ci(self) -> None:
        self.assertEqual(
            readme_engines_section(self.text),
            render_engines(),
            "README.md engine table is stale; regenerate with: python3 test_readme_examples.py --print-engines",
        )

    def test_engine_renderer_reflects_workflow_changes(self) -> None:
        rows = [("x", "3.12", "`postgres:99`"), ("y", "3.9", "SQLite via `apsw`")]
        cells, pythons = _engine_cells(rows)
        self.assertEqual(cells["PostgreSQL"], ["99"])
        self.assertEqual(cells["SQLite"], ["`apsw`"])
        self.assertEqual(pythons, ["3.12", "3.9"])
        with self.assertRaises(AssertionError):
            _engine_cells([("z", "3.12", "`unknownsql:1`")])


class CliDocsAgree(unittest.TestCase):
    """The documented command line is the real one (`--help` is the source of truth)."""

    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run([sys.executable, str(ROOT / "matview_sync.py"), "--help"], Path(tmp))
        assert res.returncode == 0, res.stderr
        cls.help_text = res.stdout
        cls.flags = set(re.findall(r"--[a-z][a-z-]*", res.stdout)) - {"--help"}

    def test_documented_flags_exist(self) -> None:
        for doc in (README, GUIDE):
            text = _strip_prose_only(doc.read_text(encoding="utf-8"))
            for flag in sorted(set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", text)) - {"--help", "--no-run"} - EXTERNAL_FLAGS):
                with self.subTest(doc=doc.name, flag=flag):
                    self.assertIn(flag, self.flags, f"{doc.name} documents {flag}, which `matview_sync.py --help` does not list")

    def test_every_flag_is_in_the_guide_option_reference(self) -> None:
        text = GUIDE.read_text(encoding="utf-8")
        start = text.index("### Options")
        section = text[start : text.index("\n### ", start + 1)]
        for flag in sorted(self.flags):
            with self.subTest(flag=flag):
                self.assertIn(flag, section, f"GUIDE.md '### Options' does not document {flag}")

    def test_documented_exit_codes_are_the_cli_constants(self) -> None:
        cli = (ROOT / "matview" / "cli.py").read_text(encoding="utf-8")
        guide = GUIDE.read_text(encoding="utf-8")
        for name, code in re.findall(r"^(EXIT_[A-Z_]+) = (\d+)", cli, flags=re.MULTILINE):
            with self.subTest(constant=name):
                self.assertRegex(guide, rf"\| {code} \|", f"GUIDE.md exit-code table lacks {code} ({name})")


class MakefileCoverage(unittest.TestCase):
    def test_local_regression_target_runs_every_root_test_module(self) -> None:
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        match = re.search(r"(?ms)^test-regressions:\n(.*?)(?=^[A-Za-z0-9_.-]+:|\Z)", makefile)
        self.assertIsNotNone(match, "Makefile must define test-regressions")
        recipe = match.group(1) if match else ""
        listed = re.search(r"(?ms)^REGRESSION_TESTS = \\\n(.*?)(?=^test:)", makefile)
        self.assertIsNotNone(listed, "Makefile must declare the regression test list")
        regression_list = listed.group(1) if listed else ""
        # Discovery-based: every root test module must be run by `make test`
        # (its own recipe lines or REGRESSION_TESTS), so a new module that is
        # not added to the Makefile fails here instead of silently never
        # running locally.
        test_match = re.search(r"(?ms)^test:\n(.*?)(?=^[A-Za-z0-9_.-]+:|\Z)", makefile)
        self.assertIsNotNone(test_match)
        runnable = regression_list + (test_match.group(1) if test_match else "") + recipe
        modules = sorted(p.name for p in ROOT.glob("test_*.py"))
        self.assertGreater(len(modules), 30)
        pytest_case = re.search(r"([\w.]+\.py(?:\|[\w.]+\.py)*)\)[\s\\]*\$\(PYTHON\) -m pytest", recipe)
        self.assertIsNotNone(pytest_case, "recipe must route pytest-only modules through pytest")
        pytest_modules = set((pytest_case.group(1) if pytest_case else "").split("|"))
        for module in modules:
            with self.subTest(module=module):
                self.assertIn(module, runnable, f"{module} is not run by `make test`")
                # A module without a __main__ runner would be a silent no-op when
                # executed as a script, so it must be routed through pytest.
                src = (ROOT / module).read_text(encoding="utf-8")
                if "__main__" not in src:
                    self.assertIn(module, pytest_modules, f"{module} has no __main__ runner; run it under pytest")
        self.assertIn("test_strength_reporting.py", recipe)
        self.assertIn('case "$$test" in', recipe)
        self.assertIn('$(PYTHON) -m pytest -v "$$test"', recipe)
        self.assertIn('$(PYTHON) "$$test"', recipe)
        self.assertIn("$(MAKE) test-regressions", test_match.group(1) if test_match else "")


class ReadmeMatrix(unittest.TestCase):
    def test_matrix_matches_workflows(self) -> None:
        text = GUIDE.read_text(encoding="utf-8")
        self.assertEqual(
            readme_matrix_section(text),
            render_matrix(),
            "GUIDE.md CI matrix is stale; regenerate with: python3 test_readme_examples.py --print-matrix",
        )

    def test_renderer_reflects_workflow_changes(self) -> None:
        wf = load_workflow(WORKFLOWS / "ci.yml")
        before = render_matrix_rows(wf)
        wf["jobs"]["postgres"]["strategy"]["matrix"]["pg-version"] = ["15", "99"]
        after = render_matrix_rows(wf)
        self.assertIn(("PostgreSQL 99 (suites,modules)", "3.12", "`postgres:99`"), after)
        self.assertNotEqual(before, after)

    def test_stdlib_parser_renders_the_same_matrix(self) -> None:
        try:
            import yaml  # type: ignore  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not installed; the stdlib parser is already the one in use")
        from test_strength_reporting import _stdlib_yaml_parse

        for fname in ("ci.yml", "ci-extended.yml", "ci-deferred.yml"):
            with self.subTest(workflow=fname):
                path = WORKFLOWS / fname
                self.assertEqual(
                    render_matrix_rows(_stdlib_yaml_parse(path.read_text(encoding="utf-8"))),
                    render_matrix_rows(load_workflow(path)),
                )

    def test_docker_compose_images_are_the_pr_gate_servers(self) -> None:
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        compose_images = set(re.findall(r"^\s+image:\s*([^\s#]+)", compose, flags=re.MULTILINE))
        gate_images = set()
        for _, _, db in render_matrix_rows(load_workflow(WORKFLOWS / "ci.yml")):
            gate_images.update(re.findall(r"`([^`]+:[^`]+)`", db))
        self.assertEqual(compose_images - {i for i in compose_images if not i.startswith(("postgres", "mysql", "mariadb"))}, gate_images)

    def test_docker_compose_server_flags_match_the_pr_gate(self) -> None:
        # The compose environment must start each server the way the PR gate
        # does (character set, durability, max_prepared_transactions, ...), or a
        # local run silently skips/behaves differently from CI.
        gate = gate_server_flags(load_workflow(WORKFLOWS / "ci.yml"))
        self.assertTrue(gate, "no server flags found in the PR-gate docker run steps")
        compose = load_workflow(ROOT / "docker-compose.yml")  # same YAML loader
        by_image = {str(svc.get("image")): svc for svc in compose["services"].values() if svc.get("image")}
        for image, flags in gate.items():
            with self.subTest(image=image):
                self.assertIn(image, by_image, f"docker-compose.yml has no service for {image}")
                self.assertEqual(tuple(str(c) for c in by_image[image].get("command") or ()), flags)


    def test_postgres_lock_table_headroom_is_configured(self) -> None:
        gate = gate_server_flags(load_workflow(WORKFLOWS / "ci.yml"))
        for image in ("postgres:15", "postgres:18"):
            with self.subTest(image=image):
                self.assertIn(image, gate)
                self.assertIn("max_locks_per_transaction=256", gate[image])


class SqliteCliStandInTests(unittest.TestCase):
    """The fallback CLI must execute SQL the way the `sqlite3` shell does."""

    def _run_stand_in(self, sql: str) -> List[str]:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            stand_in = workdir / "sqlite3"
            # The helper `_env` uses, called directly so the test runs the
            # stand-in even on hosts that have the real CLI.
            _write_sqlite3_stand_in(stand_in)
            result = subprocess.run(
                [str(stand_in), str(workdir / "t.db"), sql],
                cwd=workdir, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

    def test_multi_statement_trigger_is_one_statement(self) -> None:
        sql = (
            "CREATE TABLE source(id INTEGER PRIMARY KEY, value INTEGER);"
            "CREATE TABLE audit(value INTEGER);"
            "CREATE TRIGGER source_ai AFTER INSERT ON source BEGIN "
            "INSERT INTO audit VALUES (NEW.value); "
            "UPDATE source SET value = value + 1 WHERE id = NEW.id; "
            "END;"
            "INSERT INTO source VALUES (1, 40);"
            "SELECT value FROM audit;"
            "SELECT value FROM source;"
        )
        self.assertEqual(self._run_stand_in(sql), ["40", "41"])

    def test_semicolon_in_literal_and_unterminated_last_statement(self) -> None:
        sql = "CREATE TABLE t(s TEXT); INSERT INTO t VALUES ('a;b'), (NULL); SELECT s FROM t ORDER BY s"
        self.assertEqual(self._run_stand_in(sql), ["", "a;b"])


class ConventionParserSelfTest(unittest.TestCase):
    """The parser and link checks must detect the faults they exist for."""

    def test_unmarked_block_is_reported(self) -> None:
        blocks = parse_blocks("```python\nprint(1)\n```\n")
        self.assertEqual(blocks[0].attrs, ())
        self.assertFalse({"run", "no-run"} & set(blocks[0].attrs))

    def test_attributes_and_output_pairing(self) -> None:
        blocks = parse_blocks("```python run\nprint(1)\n```\n\n```text output\n1\n```\n```sql file=a.sql\nSELECT 1;\n```\n")
        self.assertTrue(blocks[0].runs)
        self.assertEqual(_expected_output(blocks, 0), "1\n")
        self.assertEqual(blocks[2].attr_value("file"), "a.sql")

    def test_slugs(self) -> None:
        self.assertEqual(github_slug("Transactions and drivers"), "transactions-and-drivers")
        self.assertEqual(github_slug("`bulk_changes()`"), "bulk_changes")
        self.assertEqual(github_slug("Replacement, schema changes & repair"), "replacement-schema-changes--repair")
        self.assertEqual(heading_anchors("# A\n## A\n```\n# B\n```\n"), ["a", "a-1"])

    def test_links_inside_code_are_ignored(self) -> None:
        self.assertEqual(markdown_links("```\n[x](#nope)\n```\n[y](#yes)\n"), [("y", "#yes")])


def main(argv: Sequence[str]) -> int:
    if "--print-engines" in argv:
        print(ENGINES_BEGIN)
        print(render_engines())
        print(ENGINES_END)
        return 0
    if "--print-matrix" in argv:
        print(MATRIX_BEGIN)
        print(render_matrix())
        print(MATRIX_END)
        return 0
    return 0 if unittest.main(argv=[argv[0], "-v"], exit=False).result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
