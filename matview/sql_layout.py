"""Whitespace-only SQL layout for human readers.

``layout_sql`` re-flows SQL text: one clause per line, a fixed indent, lists and
long expressions broken to fit a maximum width, and ``CASE`` / subquery /
``CTE`` / trigger bodies laid out consistently.  It is a *token-level*
formatter built on the tokenizer of ``sqlglot`` (the parser the rest of the
package uses), not on regular expressions, and it can only change whitespace:
every token keeps its exact source text and order.  This is not assumed but
checked: after laying out, the output is tokenized again and its token
signature must equal the input's, otherwise ``SqlLayoutError`` is raised.

Because only whitespace changes, the layout works for statements that have no
SQL AST at all (``CREATE TRIGGER ... BEGIN ... END``, procedural bodies,
engine-specific forms); constructs the layout does not understand degrade to
plain wrapped text instead of failing.  ``sqlglot``'s own pretty-printer is
deliberately not used: it re-renders the AST (case, quoting, parentheses,
``ON CONFLICT(...)`` spacing), cannot parse trigger bodies and breaks one token
per line.

The design is a Wadler/Prettier style document printer (``group`` fits on the
line or breaks as a whole; ``fill`` wraps continuation lines) driven by a small
clause grammar:

* statement clauses (``SELECT``, ``FROM``, ``WHERE``, ``GROUP BY``, ``ORDER BY``,
  ``HAVING``, ``VALUES``, ``SET``, ``ON CONFLICT ... DO UPDATE SET``, joins,
  set operators, ``INSERT INTO``, ``UPDATE``, ``DELETE FROM``, ``WITH``) start on
  their own line; a list body is one item per line when it does not fit;
* boolean expressions break before ``AND`` / ``OR`` (``OR`` binds looser);
* parenthesised groups, function calls and subqueries break their contents
  between the parentheses;
* ``CASE`` puts each ``WHEN`` / ``ELSE`` on its own line and ``END`` aligned;
* ``CREATE TRIGGER`` puts timing, ``FOR EACH ROW``, ``WHEN`` and ``BEGIN`` on
  separate lines and indents the body statements.

A line can exceed ``width`` only when a single unbreakable token (identifier
chain, string literal, comment) is longer than the space left.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple, Union

from sqlglot.dialects.dialect import Dialect as _SqlglotDialect
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType  # pyright: ignore[reportPrivateImportUsage]  # public sqlglot API

from .engines import Dialect, EngineSubdialect, EngineVersion, _sqlglot_dialect

DEFAULT_WIDTH = 88
INDENT = 4

__all__ = ["DEFAULT_WIDTH", "INDENT", "SqlLayoutError", "layout_sql", "sql_signature"]


class SqlLayoutError(ValueError):
    """The SQL could not be laid out (it did not tokenize or is unbalanced)."""


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tok:
    text: str  # exact source text
    word: str  # upper-cased text when it is a bare word, else ""
    gap: bool  # whitespace or a comment preceded it in the source
    comment: bool = False
    ends_line: bool = False  # a line comment: nothing may follow on its line
    command: bool = False  # sqlglot treats the rest of the statement as raw text
    start: int = 0  # offsets of the token in the source (inclusive end)
    end: int = -1


def _is_bare_word(text: str) -> bool:
    """A keyword or unquoted identifier (letters, digits, underscore)."""
    return text.replace("_", "a").isalnum() and not text[0].isdigit()


def _canonical(text: str) -> str:
    """Collapse the whitespace inside a multi-word keyword token (``ORDER  BY``,
    ``PRIMARY KEY``); every other token is returned unchanged."""
    parts = text.split()
    if len(parts) > 1 and all(_is_bare_word(p) for p in parts):
        return " ".join(parts)
    return text


def _tokenize(sql: str, dialect: Any) -> List[_Tok]:
    try:
        raw = _SqlglotDialect.get_or_raise(_sqlglot_dialect(dialect)).tokenize(sql)
    except SqlglotError as exc:
        raise SqlLayoutError(f"cannot tokenize SQL: {exc}") from exc
    toks: List[_Tok] = []
    prev_end = -1
    for t in raw:
        if t.start <= prev_end:
            raise SqlLayoutError("overlapping tokens")
        gap = sql[prev_end + 1 : t.start]
        if gap.strip():
            text = gap.strip()
            # A chunk that may end in a line comment gets a newline after it
            # (conservative: a block comment mentioning "--" merely gets one too).
            line = "--" in text or "#" in text or "\n" in text
            toks.append(_Tok(text, "", True, comment=True, ends_line=line, start=prev_end + 1, end=t.start - 1))
        text = _canonical(sql[t.start : t.end + 1])
        word = text.upper() if all(_is_bare_word(p) for p in text.split()) else ""
        # The layout always puts a space after a comma, so treat one as present:
        # that keeps the layout of its own output unchanged (idempotent).
        after_comma = bool(toks) and toks[-1].text == "," and not toks[-1].comment
        toks.append(
            _Tok(text, word, bool(gap) or after_comma, command=t.token_type == TokenType.COMMAND, start=t.start, end=t.end)
        )
        prev_end = t.end
    tail = sql[prev_end + 1 :]
    if tail.strip():
        text = tail.strip()
        toks.append(_Tok(text, "", True, comment=True, ends_line=True, start=prev_end + 1, end=len(sql) - 1))
    return toks


def sql_signature(sql: str, dialect: Any = Dialect.SQLITE) -> Tuple[str, ...]:
    """The token texts (comments included) of ``sql``, without any whitespace.

    Two SQL texts with the same signature differ only in whitespace."""
    return tuple(t.text for t in _tokenize(sql, dialect))


# ---------------------------------------------------------------------------
# Bracket tree
# ---------------------------------------------------------------------------

_OPEN = {"(": ")", "[": "]"}
_CLOSE = {")", "]"}


@dataclass
class _Atom:
    tok: _Tok

    @property
    def gap(self) -> bool:
        return self.tok.gap

    @property
    def word(self) -> str:
        return self.tok.word


@dataclass
class _Bracket:
    open: _Tok
    items: List["_Node"]
    close: _Tok
    force_break: bool = False  # CREATE TABLE column list: one item per line

    @property
    def gap(self) -> bool:
        return self.open.gap

    @property
    def word(self) -> str:
        return ""


_Node = Union[_Atom, _Bracket]


def _build_tree(toks: Sequence[_Tok]) -> List[_Node]:
    root: List[_Node] = []
    stack: List[Tuple[_Tok, List[_Node]]] = []
    cur = root
    for t in toks:
        if t.comment:
            cur.append(_Atom(t))
        elif t.text in _OPEN:
            stack.append((t, cur))
            cur = []
        elif t.text in _CLOSE:
            if not stack or _OPEN[stack[-1][0].text] != t.text:
                raise SqlLayoutError("unbalanced brackets")
            opener, parent = stack.pop()
            parent.append(_Bracket(opener, cur, t))
            cur = parent
        else:
            cur.append(_Atom(t))
    if stack:
        raise SqlLayoutError("unbalanced brackets")
    return root


# ---------------------------------------------------------------------------
# Document model and printer
#
#   str                      text
#   list                     concatenation
#   ("nest", n, doc)         indent continuation lines by n
#   ("group", doc, forced)   flat when it fits, otherwise its lines break
#   ("line",)                space when flat, newline when broken
#   ("soft",)                nothing when flat, newline when broken
#   ("hard",)                always a newline (forces enclosing groups to break)
#   ("fill", [doc, ...])     items separated by a space, wrapped as needed
#   ("fillnext", items, k, i)  printer-internal continuation of a fill
# ---------------------------------------------------------------------------

Doc = Any
_LINE: Doc = ("line",)
_SOFT: Doc = ("soft",)
_HARD: Doc = ("hard",)
_BLANK: Doc = ("blank",)  # a newline and an empty line (between statements)


def _has_hard(d: Doc) -> bool:
    if isinstance(d, str):
        return "\n" in d
    if isinstance(d, list):
        return any(_has_hard(x) for x in d)
    tag = d[0]
    if tag in ("hard", "blank"):
        return True
    if tag == "nest":
        return _has_hard(d[2])
    if tag == "group":
        return d[2]
    if tag == "fill":
        return any(_has_hard(x) for x in d[1])
    return False


def _group(d: Doc) -> Doc:
    return ("group", d, _has_hard(d))


def _nest(d: Doc) -> Doc:
    return ("nest", INDENT, d)


def _fits(rem: int, work: List[Tuple[int, bool, Doc]], rest: List[Tuple[int, bool, Doc]]) -> bool:
    """Whether ``work`` (flat) plus the rest of the line (up to the first
    possible newline of ``rest``) fits in ``rem`` columns."""
    stack = list(work)
    ri = len(rest)
    while rem >= 0:
        if not stack:
            if ri == 0:
                return True
            ri -= 1
            stack.append(rest[ri])
            continue
        ind, flat, d = stack.pop()
        if isinstance(d, str):
            if "\n" in d:
                return rem - len(d.split("\n", 1)[0]) >= 0
            rem -= len(d)
        elif isinstance(d, list):
            stack.extend((ind, flat, x) for x in reversed(d))
        else:
            tag = d[0]
            if tag == "nest":
                stack.append((ind, flat, d[2]))
            elif tag == "group":
                stack.append((ind, flat and not d[2], d[1]))
            elif tag == "line":
                if not flat:
                    return True
                rem -= 1
            elif tag == "soft":
                if not flat:
                    return True
            elif tag in ("hard", "blank"):
                return True
            elif tag == "fill":
                if flat:
                    items = d[1]
                    for i in range(len(items) - 1, -1, -1):
                        stack.append((ind, True, items[i]))
                        if i:
                            stack.append((ind, True, " "))
                else:
                    stack.append((ind, False, d[1][0]))
            elif tag == "fillnext":
                return True
    return False


def _first_width(d: Doc) -> int:
    """Width of the first line of ``d`` when its groups are broken."""
    width = 0
    stack: List[Doc] = [d]
    while stack:
        x = stack.pop()
        if isinstance(x, str):
            if "\n" in x:
                return width + len(x.split("\n", 1)[0])
            width += len(x)
        elif isinstance(x, list):
            stack.extend(reversed(x))
        else:
            tag = x[0]
            if tag == "nest":
                stack.append(x[2])
            elif tag == "group":
                stack.append(x[1])
            elif tag in ("line", "soft", "hard", "blank"):
                return width
            elif tag == "fill":
                stack.append(x[1][0])
    return width


def _render(doc: Doc, width: int) -> str:
    out: List[str] = []
    pos = 0
    stack: List[Tuple[int, bool, Doc]] = [(0, False, doc)]
    while stack:
        ind, flat, d = stack.pop()
        if isinstance(d, str):
            out.append(d)
            nl = d.rfind("\n")
            pos = len(d) - nl - 1 if nl >= 0 else pos + len(d)
        elif isinstance(d, list):
            stack.extend((ind, flat, x) for x in reversed(d))
        else:
            tag = d[0]
            if tag == "nest":
                stack.append((ind + d[1], flat, d[2]))
            elif tag == "group":
                if flat:
                    stack.append((ind, True, d[1]))
                elif d[2]:
                    stack.append((ind, False, d[1]))
                elif _fits(width - pos, [(ind, True, d[1])], stack):
                    stack.append((ind, True, d[1]))
                else:
                    stack.append((ind, False, d[1]))
            elif tag == "line" and flat:
                out.append(" ")
                pos += 1
            elif tag == "soft" and flat:
                pass
            elif tag in ("line", "soft", "hard", "blank"):
                while out and out[-1] == " ":
                    out.pop()  # no trailing blanks (text atoms are left alone)
                if out and out[-1].startswith("\n") and not out[-1].strip():
                    out.pop()  # never leave an accidental empty line
                out.append("\n\n" if tag == "blank" else "\n" + " " * ind)
                pos = 0 if tag == "blank" else ind
            elif tag == "fill":
                items = d[1]
                if flat:
                    for i in range(len(items) - 1, -1, -1):
                        stack.append((ind, True, items[i]))
                        if i:
                            stack.append((ind, True, " "))
                elif len(items) == 1:
                    stack.append((ind, False, items[0]))
                else:
                    stack.append((ind, False, ("fillnext", items, 1, ind)))
                    stack.append((ind, False, items[0]))
            else:  # fillnext: wrap before the next item unless its first line fits
                items, k, line_ind = d[1], d[2], d[3]
                item = items[k]
                if _first_width(item) <= width - pos - 1:
                    sep: Doc = " "
                else:
                    line_ind = ind + INDENT
                    sep = _HARD
                if k + 1 < len(items):
                    stack.append((ind, False, ("fillnext", items, k + 1, line_ind)))
                stack.append((line_ind, False, item))
                stack.append((line_ind, True, sep))
    while out and not out[-1].strip():
        out.pop()  # a final line comment's newline is not part of the text
    return "".join(out)


# ---------------------------------------------------------------------------
# Layout rules
# ---------------------------------------------------------------------------


@dataclass
class _Leaf:
    doc: Doc
    gap: bool
    word: str = ""  # bare upper-cased word for atoms
    text: str = ""  # source text for atoms
    ends_line: bool = False


# Binary operators and operator-like words a long operand may wrap before.
_WRAP_BEFORE_SYMBOLS = {"=", "<>", "!=", "<", ">", "<=", ">=", "+", "-", "*", "/", "%", "||"}
_WRAP_BEFORE_WORDS = {"IS", "IN", "LIKE", "GLOB", "BETWEEN", "ON", "USING", "COLLATE", "AS"}


def _leaves(nodes: Sequence[_Node]) -> List[_Leaf]:
    out: List[_Leaf] = []
    i = 0
    n = len(nodes)
    while i < n:
        node = nodes[i]
        if isinstance(node, _Bracket):
            out.append(_Leaf(_bracket_doc(node), node.gap))
        elif node.tok.comment:
            out.append(_Leaf(node.tok.text, True, ends_line=node.tok.ends_line))
        elif node.word == "CASE":
            end = _matching_end(nodes, i)
            if end is None:
                out.append(_Leaf(node.tok.text, node.gap, node.word, node.tok.text))
            else:
                out.append(_Leaf(_case_doc(node, nodes[i + 1 : end], nodes[end]), node.gap))
                i = end
        else:
            out.append(_Leaf(node.tok.text, node.gap, node.word, node.tok.text))
        i += 1
    return out


def _matching_end(nodes: Sequence[_Node], start: int) -> Optional[int]:
    depth = 0
    for j in range(start, len(nodes)):
        w = nodes[j].word
        if w == "CASE":
            depth += 1
        elif w == "END":
            depth -= 1
            if depth == 0:
                return j
    return None


def _seq(leaves: Sequence[_Leaf]) -> Doc:
    """Leaves joined by a space where the source had whitespace."""
    out: List[Doc] = []
    for k, leaf in enumerate(leaves):
        if k and leaf.gap and not leaves[k - 1].ends_line:
            out.append(" ")
        out.append(leaf.doc)
        if leaf.ends_line:
            out.append(_HARD)
    return out


def _is_wrap_point(leaves: Sequence[_Leaf], k: int) -> bool:
    leaf = leaves[k]
    if k == 0 or not leaf.gap or leaves[k - 1].ends_line:
        return False
    if leaf.text in _WRAP_BEFORE_SYMBOLS:
        return k + 1 < len(leaves) and leaves[k + 1].gap
    return leaf.word in _WRAP_BEFORE_WORDS


def _operand(leaves: Sequence[_Leaf]) -> Doc:
    """One boolean operand: wraps before binary operators when too long."""
    if not leaves:
        return ""
    cuts = [k for k in range(1, len(leaves)) if _is_wrap_point(leaves, k)]
    if not cuts:
        return _seq(leaves)
    bounds = [0, *cuts, len(leaves)]
    pieces: List[Doc] = []
    for a, b in zip(bounds, bounds[1:]):
        piece = _seq(leaves[a:b])
        pieces.append(piece)
    return ("fill", pieces)


def _split_leaves(leaves: Sequence[_Leaf], word: str) -> List[List[_Leaf]]:
    """Split before ``word`` (AND / OR); an AND of BETWEEN ... AND ... stays."""
    parts: List[List[_Leaf]] = [[]]
    between = False
    for k, leaf in enumerate(leaves):
        if leaf.word == "BETWEEN":
            between = True
        if leaf.word == word and leaf.gap and parts[-1] and k + 1 < len(leaves):
            if word == "AND" and between:
                between = False
            else:
                parts.append([])
                parts[-1].append(leaf)
                continue
        parts[-1].append(leaf)
    return parts


def _expr(nodes: Sequence[_Node]) -> Doc:
    """A scalar or boolean expression."""
    leaves = _leaves(nodes)
    ors = _split_leaves(leaves, "OR")
    if len(ors) > 1:
        return _group(_join_chain(ors, "OR", _and_level))
    return _and_level(leaves)


def _and_level(leaves: Sequence[_Leaf]) -> Doc:
    ands = _split_leaves(leaves, "AND")
    if len(ands) > 1:
        return _group(_join_chain(ands, "AND", _operand))
    return _operand(leaves)


def _join_chain(parts: Sequence[Sequence[_Leaf]], word: str, make: Any) -> Doc:
    out: List[Doc] = []
    for k, part in enumerate(parts):
        body = list(part)
        if k:
            # The part still starts with its AND / OR leaf: print it as a keyword
            # on the continuation line and lay out what follows.
            out.append(_LINE)
            out.append(body[0].text + " ")
            body = body[1:]
        out.append(make(body))
    return out


def _split_commas(nodes: Sequence[_Node]) -> List[List[_Node]]:
    parts: List[List[_Node]] = [[]]
    for node in nodes:
        if isinstance(node, _Atom) and node.tok.text == "," and not node.tok.comment:
            parts.append([])
        else:
            parts[-1].append(node)
    return parts


def _comma_items(nodes: Sequence[_Node]) -> List[Doc]:
    return [_expr(part) for part in _split_commas(nodes)]


def _comma_join(items: Sequence[Doc]) -> Doc:
    out: List[Doc] = []
    for k, item in enumerate(items):
        if k:
            out += [",", _LINE]
        out.append(item)
    return out


def _tx(node: _Node) -> str:
    """Source text of a keyword node (layout never changes a token's case)."""
    return node.tok.text if isinstance(node, _Atom) else ""


def _case_doc(case: _Node, inner: Sequence[_Node], end: _Node) -> Doc:
    """``CASE`` ... ``END`` (``inner`` excludes both keywords)."""
    # Split at WHEN / ELSE of this CASE (nested CASE blocks are skipped).
    marks: List[int] = []
    depth = 0
    for j, node in enumerate(inner):
        w = node.word
        if w == "CASE":
            depth += 1
        elif w == "END":
            depth -= 1
        elif depth == 0 and w in ("WHEN", "ELSE") and node.gap:
            marks.append(j)
    if not marks:
        return [_tx(case), " ", _expr(inner), " ", _tx(end)]
    head = inner[: marks[0]]
    branches: List[Doc] = []
    for a, b in zip(marks, [*marks[1:], len(inner)]):
        seg = inner[a:b]
        if seg[0].word == "ELSE":
            branches.append([_tx(seg[0]), " ", _expr(seg[1:])])
            continue
        then = _first_top(seg, "THEN")
        if then is None:
            branches.append(_group([_tx(seg[0]), " ", _expr(seg[1:])]))
        else:
            cond = seg[1:then]
            cond_doc = _expr(cond)
            if not (len(cond) == 1 and isinstance(cond[0], _Bracket)):
                cond_doc = _nest(cond_doc)  # hang AND / OR continuation lines
            branches.append(
                _group([_tx(seg[0]), " ", cond_doc, _LINE, _tx(seg[then]), " ", _expr(seg[then + 1 :])])
            )
    body: List[Doc] = []
    for br in branches:
        body += [_LINE, br]
    first: Doc = [_tx(case), " ", _expr(head)] if head else _tx(case)
    return _group([first, _nest(body), _LINE, _tx(end)])


def _first_top(nodes: Sequence[_Node], word: str) -> Optional[int]:
    depth = 0
    for j, node in enumerate(nodes):
        w = node.word
        if w == "CASE":
            depth += 1
        elif w == "END":
            depth -= 1
        elif depth == 0 and w == word:
            return j
    return None


_SUBQUERY_STARTS = {"SELECT", "WITH", "VALUES"}


def _bracket_doc(b: _Bracket) -> Doc:
    o, c = b.open.text, b.close.text
    if not b.items:
        return o + c
    first = b.items[0]
    if isinstance(first, _Atom) and first.word in _SUBQUERY_STARTS and o == "(":
        inner = _statement(b.items, nested=True)
    else:
        inner = _comma_join(_comma_items(b.items))
    doc = [o, _nest([_SOFT, inner]), _SOFT, c]
    return ("group", doc, True) if b.force_break else _group(doc)


# --- statement clauses -----------------------------------------------------

_JOIN_MODIFIERS = {"NATURAL", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS"}


@dataclass
class _Clause:
    kind: str  # lead | list | expr | inline | values | upsert | bare
    head: str
    body: List[_Node]


def _word(nodes: Sequence[_Node], i: int) -> str:
    return nodes[i].word if 0 <= i < len(nodes) else ""


def _clause_head(nodes: Sequence[_Node], i: int, first: bool) -> Optional[Tuple[str, int]]:
    """``(kind, number of head words)`` when a clause starts at ``i``."""
    w = nodes[i].word
    if not w:
        return None
    nxt = _word(nodes, i + 1)
    if w == "SELECT":
        n = 2 if nxt in ("DISTINCT", "ALL") else 1
        return "list", n
    if w == "FROM":
        return ("list", 1) if _word(nodes, i - 1) != "DISTINCT" else None
    if w in ("WHERE", "HAVING", "QUALIFY", "LIMIT", "OFFSET", "FETCH"):
        return "expr", 1
    if w in ("GROUP BY", "ORDER BY"):
        return "list", 1
    if w in ("UNION", "INTERSECT", "EXCEPT", "MINUS"):
        return "bare", 2 if nxt in ("ALL", "DISTINCT") else 1
    if w == "VALUES":
        # ``VALUES (...)`` is a clause; a glued ``values(a)`` is a function call.
        return ("values", 1) if i + 1 < len(nodes) and nodes[i + 1].gap else None
    if w == "SET":
        return "list", 1
    if w == "RETURNING":
        return "list", 1
    if w == "WINDOW":
        return "list", 1
    if w == "WITH" and first:
        return "list", 2 if nxt == "RECURSIVE" else 1
    if w in ("INSERT", "REPLACE"):
        for k in range(i + 1, min(i + 5, len(nodes))):
            cand = nodes[k]
            if not isinstance(cand, _Atom) or cand.tok.comment:
                break  # the head is words only
            if _word(nodes, k) == "INTO":
                return "inline", k - i + 1
        return None
    if w == "UPDATE" and first:
        return "inline", 1
    if w == "DELETE" and nxt == "FROM":
        return "inline", 2
    if w == "ON" and nxt == "CONFLICT":
        return "upsert", 2
    if w == "ON" and nxt == "DUPLICATE" and _word(nodes, i + 2) == "KEY" and _word(nodes, i + 3) == "UPDATE":
        return "list", 4
    if w in _JOIN_MODIFIERS or w == "JOIN":
        k = i
        while k < len(nodes) and _word(nodes, k) in _JOIN_MODIFIERS:
            k += 1
        if _word(nodes, k) == "JOIN":
            return "inline", k - i + 1
    return None


def _clauses(nodes: Sequence[_Node]) -> List[_Clause]:
    out: List[_Clause] = []
    cur: Optional[_Clause] = None
    i = 0
    in_upsert = False
    while i < len(nodes):
        found = _clause_head(nodes, i, first=(i == 0)) if i == 0 or nodes[i].gap else None
        if found and in_upsert and found[0] == "list" and nodes[i].word == "SET":
            found = None
        if found:
            kind, n = found
            head = " ".join(_tx(nodes[i + k]) for k in range(n))
            cur = _Clause(kind, head, [])
            out.append(cur)
            in_upsert = kind == "upsert"
            i += n
            continue
        if cur is None:
            cur = _Clause("lead", "", [])
            out.append(cur)
        cur.body.append(nodes[i])
        i += 1
    return out


def _clause_doc(c: _Clause) -> Doc:
    body = c.body
    if c.kind == "lead":
        return _expr_comma_free(body)
    if not body:
        return c.head
    if c.kind == "list":
        parts = _split_commas(body)
        if c.head.upper() == "FROM" and len(parts) == 1 and isinstance(parts[0][0], _Bracket):
            return [c.head, " ", _expr(parts[0])]  # FROM (subquery) hugs its parenthesis
        return _group([c.head, _nest([_LINE, _comma_join(_comma_items(body))])])
    if c.kind == "expr":
        return _group([c.head, _nest([_LINE, _expr(body)])])
    if c.kind == "values":
        items = _comma_items(body)
        if len(items) == 1:
            return [c.head, " ", items[0]]
        return _group([c.head, _nest([_LINE, _comma_join(items)])])
    if c.kind == "upsert":
        for k, node in enumerate(body):
            if node.word == "SET":
                prefix = _expr(body[:k])
                items = _comma_join(_comma_items(body[k + 1 :]))
                return _group([c.head, " ", prefix, " ", _tx(body[k]), _nest([_LINE, items])])
        return [c.head, " ", _expr(body)]
    return [c.head, " ", _expr(body)]  # inline


def _expr_comma_free(nodes: Sequence[_Node]) -> Doc:
    """Text before the first clause keyword (``CREATE VIEW v AS``): a wrapped
    run of words and brackets, with comma-separated items kept together."""
    parts = _split_commas(nodes)
    if len(parts) == 1:
        return _operand(_leaves(nodes))
    return ("fill", [[_operand(_leaves(p)), "," if k + 1 < len(parts) else ""] for k, p in enumerate(parts)])


def _statement(nodes: Sequence[_Node], nested: bool) -> Doc:
    docs = [_clause_doc(c) for c in _clauses(nodes)]
    if not docs:
        return ""
    sep = _LINE if nested else _HARD
    out: List[Doc] = []
    for k, d in enumerate(docs):
        if k:
            out.append(sep)
        out.append(d)
    return _group(out) if nested else out


# --- CREATE TRIGGER --------------------------------------------------------

_TRIGGER_BREAKS = {"AFTER", "BEFORE", "INSTEAD", "REFERENCING", "FOR", "WHEN", "EXECUTE", "BEGIN"}


def _is_trigger(nodes: Sequence[_Node]) -> bool:
    return _word(nodes, 0) == "CREATE" and "TRIGGER" in [_word(nodes, k) for k in range(1, min(6, len(nodes)))]


def _split_top(nodes: Sequence[_Node], words: set[str]) -> List[List[_Node]]:
    """Split before each top-level word in ``words`` (CASE blocks are skipped)."""
    parts: List[List[_Node]] = [[]]
    depth = 0
    for node in nodes:
        w = node.word
        if w == "CASE":
            depth += 1
        elif w == "END":
            depth -= 1
        if depth == 0 and w in words and parts[-1]:
            parts.append([])
        parts[-1].append(node)
    return parts


def _split_statements(nodes: Sequence[_Node]) -> List[Tuple[List[_Node], bool]]:
    """Split on top-level ``;`` (CASE blocks skipped); returns (nodes, had ';')."""
    out: List[Tuple[List[_Node], bool]] = []
    cur: List[_Node] = []
    depth = 0
    for node in nodes:
        w = node.word
        if w == "CASE":
            depth += 1
        elif w == "END" and depth:
            depth -= 1
        if isinstance(node, _Atom) and node.tok.text == ";" and depth == 0:
            out.append((cur, True))
            cur = []
        else:
            cur.append(node)
    if cur:
        out.append((cur, False))
    return out


def _trigger(nodes: Sequence[_Node]) -> Optional[Doc]:
    begin = next((k for k, n in enumerate(nodes) if n.word == "BEGIN"), None)
    body: Optional[List[_Node]] = None
    header = list(nodes)
    if begin is not None:
        last = len(nodes) - 1
        if nodes[last].word != "END":
            return None
        header = list(nodes[:begin])
        body = list(nodes[begin + 1 : last])
    segs = _split_top(header, _TRIGGER_BREAKS - {"BEGIN"})
    lines: List[Doc] = []
    for seg in segs:
        if seg[0].word == "WHEN":
            lines.append(_group([_tx(seg[0]), _nest([_LINE, _expr(seg[1:])])]))
        else:
            lines.append(_expr_comma_free(seg))
    out: List[Doc] = []
    for k, line in enumerate(lines):
        if k:
            out.append(_HARD)
        out.append(line)
    if body is not None and begin is not None:
        last = len(nodes) - 1
        out += [_HARD, _tx(nodes[begin])]
        stmts: List[Doc] = []
        for part, semi in _split_statements(body):
            stmts += [_HARD, _statement(part, nested=False) if part else "", ";" if semi else ""]
        out.append(_nest(stmts))
        out += [_HARD, _tx(nodes[last])]
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _top_statements(toks: Sequence[_Tok]) -> List[Tuple[List[_Tok], bool]]:
    """Split on top-level ``;`` (bracket, CASE and CREATE ... BEGIN ... END aware)."""
    out: List[Tuple[List[_Tok], bool]] = []
    cur: List[_Tok] = []
    brackets = 0
    blocks = 0
    for t in toks:
        w = t.word
        if t.text in _OPEN:
            brackets += 1
        elif t.text in _CLOSE:
            brackets -= 1
        elif w == "CASE":
            blocks += 1
        elif w == "BEGIN" and next((x.word for x in cur if not x.comment), "") == "CREATE":
            blocks += 1
        elif w == "END" and blocks:
            blocks -= 1
        if t.text == ";" and not t.comment and brackets == 0 and blocks == 0:
            out.append((cur, True))
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append((cur, False))
    return out


def _statement_doc(toks: List[_Tok]) -> Doc:
    nodes = _build_tree(toks)
    if _word(nodes, 0) == "CREATE" and "TABLE" in [_word(nodes, k) for k in range(1, min(4, len(nodes)))]:
        for node in nodes:
            if isinstance(node, _Bracket):
                node.force_break = True  # one column / constraint per line
                break
    if _is_trigger(nodes):
        doc = _trigger(nodes)
        if doc is not None:
            return doc
    return _statement(nodes, nested=False)


def layout_sql(
    sql: str,
    dialect: Union[Dialect, EngineSubdialect, EngineVersion, str, None] = Dialect.SQLITE,
    *,
    width: int = DEFAULT_WIDTH,
) -> str:
    """Lay ``sql`` out for human readers; only whitespace changes.

    Statements are separated by a blank line.  Raises ``SqlLayoutError`` when the
    text does not tokenize, has unbalanced brackets, or (a defect guard) when the
    laid-out text would not have the same token signature as the input."""
    toks = _tokenize(sql, dialect)
    _reject_unsafe_input(toks)
    try:
        text = _layout(sql, toks, dialect, width)
    except RecursionError as exc:
        raise SqlLayoutError("SQL is nested too deeply to lay out") from exc
    if sql_signature(text, dialect) != sql_signature(sql, dialect):
        raise SqlLayoutError("layout changed the token stream (this is a bug)")
    return text


def _reject_unsafe_input(toks: Sequence[_Tok]) -> None:
    """Refuse input whose whitespace is significant or ambiguous: client commands
    (psql backslash commands, ``DELIMITER``), ``COPY ... FROM STDIN`` data and a
    glued ``--``."""
    stmt: List[_Tok] = []
    prev: Optional[_Tok] = None
    for t in [*toks, _Tok(";", "", False)]:
        if t.comment:
            prev = None
            continue
        if prev is not None and prev.text == "-" and t.text == "-" and not t.gap:
            # MySQL starts a comment at "--" followed by a blank, so a re-flow
            # that moves the next token to a new line could comment it out.
            raise SqlLayoutError("glued '--' is ambiguous across dialects; not laid out")
        prev = t
        if t.text != ";":
            stmt.append(t)
            continue
        if stmt and (stmt[0].text.startswith("\\") or stmt[0].word == "DELIMITER"):
            raise SqlLayoutError("client-side command; not laid out")
        if stmt and stmt[0].word == "COPY" and any(x.word == "STDIN" for x in stmt):
            raise SqlLayoutError("COPY ... FROM STDIN carries data; not laid out")
        stmt = []


def _layout(sql: str, toks: List[_Tok], dialect: Any, width: int) -> str:
    blocks: List[Doc] = []
    for stmt, semi in _top_statements(toks):
        leading: List[Doc] = []
        k = 0
        while k < len(stmt) and stmt[k].comment:
            leading += [stmt[k].text, _HARD]
            k += 1
        rest = stmt[k:]
        if not rest:
            blocks.append(leading + [";"] if semi else leading[:-1])
            continue
        if any(t.command for t in rest):
            # ``DO``, ``SHOW`` ...: sqlglot reads the rest of the statement as raw
            # text, in which whitespace is data.  Keep it as written.
            doc: Doc = sql[rest[0].start : rest[-1].end + 1]
        else:
            doc = _statement_doc(rest)
        blocks.append(leading + [doc, ";" if semi else ""])
    out: List[Doc] = []
    for k, b in enumerate(blocks):
        if k:
            out.append(_BLANK)
        out.append(b)
    return _render(out, width)
