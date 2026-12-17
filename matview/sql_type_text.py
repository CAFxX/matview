"""Token-level structure of SQL type text (``varchar(10) COLLATE "C"``, ``int[]``, ...).

Declared, introspected and inferred column types reach the planner as text.
`parse_type_text` splits such text into its parts with the dialect's sqlglot
tokenizer, never with regexes or string searching (see "No regex SQL parsing"
in ``AGENTS.md``)::

    <head words> [ ( <params> ) ] [ <modifier words> ] [ [ ] ... ] [ COLLATE <collation> ]

``exp.DataType.build`` is not used because it canonicalises the spelling
(``INT4`` -> ``INT``, ``CHARACTER VARYING`` -> ``VARCHAR``, a quoted ``"char"``
-> ``CHAR``) and rejects COLLATE clauses, while callers here classify and
rebuild the text exactly as the engine reported it.

The tokenizer is the dialect's own with its multi-word keywords removed, so
every bare word is one token whose text is its source (``character varying`` is
two words, not one ``CHARACTER VARYING`` token), and a quoted identifier
(``"char"``) is never mistaken for the bare keyword of the same name.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple, Union

import sqlglot
import sqlglot.errors
from sqlglot import TokenType

from .engines import Dialect, _sqlglot_dialect
from .sql_frontend import _is_plain_ascii_identifier, _is_word_or_ident_token

_WORD_TOKENIZER_CLASSES: Dict[str, Any] = {}


def _word_tokenizer(sg_read: str) -> Any:
    """A new instance of the word tokenizer. Only the class is cached: a sqlglot
    tokenizer keeps its scan state on the instance (not thread-safe to share)."""
    tokenizer_cls = _WORD_TOKENIZER_CLASSES.get(sg_read)
    if tokenizer_cls is None:
        base = sqlglot.Dialect.get_or_raise(sg_read).tokenizer_class

        class _WordTokenizer(base):
            # Keyword-table keys, not SQL text: drop the multi-word entries.
            KEYWORDS = {k: v for k, v in base.KEYWORDS.items() if " " not in k}
            COMMANDS: Set[Any] = set()

        tokenizer_cls = _WordTokenizer
        _WORD_TOKENIZER_CLASSES[sg_read] = tokenizer_cls
    return tokenizer_cls(dialect=sg_read)


def _type_tokens(text: str, dialect: Union[Dialect, str]) -> Optional[List[Any]]:
    try:
        return list(_word_tokenizer(_sqlglot_dialect(dialect)).tokenize(text))
    except sqlglot.errors.SqlglotError:
        return None


def _is_bare_word(tok: Any) -> bool:
    return tok.token_type != TokenType.IDENTIFIER and _is_word_or_ident_token(tok)


def _collapsed(text: str, toks: Sequence[Any]) -> str:
    """Source text of `toks` with each whitespace/comment run between them collapsed to one space."""
    parts: List[str] = []
    prev_end = -1
    for tok in toks:
        if parts and tok.start > prev_end + 1:
            parts.append(" ")
        parts.append(text[tok.start : tok.end + 1])
        prev_end = tok.end
    return "".join(parts)


@dataclass(frozen=True)
class TypeText:
    """The parts of one SQL type text; see the module docstring."""

    head: str
    """Head words in source spelling, whitespace collapsed (``character varying``, ``pg_catalog.int4``)."""
    head_tokens: Tuple[Any, ...]
    """The head's tokens, dots included (never mutated)."""
    head_words: Tuple[str, ...]
    """Upper-cased head lexemes; a quoted identifier keeps its quotes (``'"CHAR"'``)."""
    qualified: bool
    """True when the head is dot-qualified (``pg_catalog.int4``)."""
    plain_head: bool
    """True when the head is only bare ASCII words (no quoted identifier, qualifier or non-ASCII letter)."""
    params: Optional[Tuple[Tuple[Any, ...], ...]]
    """Tokens of each comma-separated type modifier argument; None without parentheses."""
    flat_params: bool
    """False when a type modifier argument has parentheses of its own."""
    modifiers: Tuple[str, ...]
    """Upper-cased words after the parenthesised modifiers (``WITH TIME ZONE``, ``UNSIGNED``)."""
    array_dims: int
    array_sized: bool
    """True when an array suffix has a bound (``[3]``)."""
    collation: Optional[str]
    """Source text of the COLLATE operand, whitespace collapsed."""
    without_collation: str
    """The source text up to the last token before ``COLLATE`` (the whole text without one)."""
    after_params: str
    """The source text after the parenthesised modifiers (after the head without
    them), unstripped: ``' CHARACTER SET utf8mb4'`` for ``char(5) CHARACTER SET utf8mb4``."""

    @property
    def name(self) -> str:
        return self.head.upper()

    @property
    def words(self) -> Tuple[str, ...]:
        """Head words then modifier words, as the type reads without its parenthesised modifiers."""
        return self.head_words + self.modifiers

    def param_int(self, idx: int, *, signed: bool = False) -> Optional[int]:
        """The integer value of type-modifier argument `idx` (an unsigned integer
        literal, or a negated one when `signed`), or None."""
        if self.params is None or idx >= len(self.params):
            return None
        return _int_literal(self.params[idx], signed=signed)

    @property
    def params_are_ints(self) -> bool:
        return self.params is not None and all(_int_literal(p) is not None for p in self.params)


def _int_literal(toks: Sequence[Any], *, signed: bool = False) -> Optional[int]:
    neg = False
    if signed and len(toks) == 2 and toks[0].token_type == TokenType.DASH and toks[1].start == toks[0].end + 1:
        neg = True
        toks = toks[1:]
    if len(toks) != 1 or toks[0].token_type != TokenType.NUMBER:
        return None
    lexeme = toks[0].text
    if not (lexeme.isascii() and lexeme.isdigit()):
        return None
    return -int(lexeme) if neg else int(lexeme)


@functools.lru_cache(maxsize=4096)
def type_head_word(text: str, dialect: Union[Dialect, str]) -> Optional[str]:
    """Upper-cased first bare word of a type text (``CHARACTER`` for
    ``character varying(5)``), or None when it starts with anything else."""
    toks = _type_tokens(text, dialect)
    if not toks or not _is_bare_word(toks[0]):
        return None
    return toks[0].text.upper()


@functools.lru_cache(maxsize=4096)
def parse_type_text(text: str, dialect: Union[Dialect, str]) -> Optional[TypeText]:
    """Split a type text into its parts, or None when it does not have the shape
    of a type (or does not tokenize). Cached: the result is immutable (frozen
    dataclass of tuples; its param tokens are never mutated)."""
    toks = _type_tokens(text, dialect)
    if not toks:
        return None
    n = len(toks)
    i = 0

    def _is_collate(tok: Any) -> bool:
        return _is_bare_word(tok) and tok.text.upper() == "COLLATE"

    # Head: words and quoted identifiers, dot-separated qualifiers allowed.
    head: List[Any] = []
    while i < n:
        tok = toks[i]
        if _is_collate(tok):
            break
        if tok.token_type == TokenType.IDENTIFIER or _is_bare_word(tok):
            head.append(tok)
            i += 1
            continue
        if tok.token_type == TokenType.DOT and head and head[-1].token_type != TokenType.DOT:
            head.append(tok)
            i += 1
            continue
        break
    if not head or head[-1].token_type == TokenType.DOT:
        return None

    params: Optional[Tuple[Tuple[Any, ...], ...]] = None
    if i < n and toks[i].token_type == TokenType.L_PAREN:
        depth = 0
        groups: List[List[Any]] = [[]]
        j = i
        while j < n:
            tok = toks[j]
            if tok.token_type == TokenType.L_PAREN:
                depth += 1
                if depth > 1:
                    groups[-1].append(tok)
            elif tok.token_type == TokenType.R_PAREN:
                depth -= 1
                if depth == 0:
                    break
                groups[-1].append(tok)
            elif tok.token_type == TokenType.COMMA and depth == 1:
                groups.append([])
            else:
                groups[-1].append(tok)
            j += 1
        if j >= n:
            return None
        if len(groups) > 1 and any(not g for g in groups):
            return None  # an empty argument: `(1,)`
        params = tuple(tuple(g) for g in groups if g)
        i = j + 1
    after_params = text[toks[i - 1].end + 1 :]

    modifiers: List[str] = []
    while i < n and _is_bare_word(toks[i]) and not _is_collate(toks[i]):
        modifiers.append(toks[i].text.upper())
        i += 1

    array_dims = 0
    array_sized = False
    while i < n and toks[i].token_type == TokenType.L_BRACKET:
        if i + 1 < n and toks[i + 1].token_type == TokenType.R_BRACKET:
            i += 2
        elif (
            i + 2 < n
            and toks[i + 1].token_type == TokenType.NUMBER
            and toks[i + 2].token_type == TokenType.R_BRACKET
        ):
            array_sized = True
            i += 3
        else:
            return None
        array_dims += 1

    last_type_tok = toks[i - 1]
    collation: Optional[str] = None
    if i < n:
        if not _is_collate(toks[i]) or i + 1 >= n:
            return None
        collation = _collapsed(text, toks[i + 1 :])
        i = n

    head_words = tuple(
        text[t.start : t.end + 1].upper() if t.token_type == TokenType.IDENTIFIER else t.text.upper()
        for t in head
        if t.token_type != TokenType.DOT
    )
    return TypeText(
        head=_collapsed(text, head),
        head_tokens=tuple(head),
        head_words=head_words,
        qualified=any(t.token_type == TokenType.DOT for t in head),
        plain_head=all(_is_bare_word(t) and _is_plain_ascii_identifier(t.text) for t in head),
        params=params,
        flat_params=params is None or not any(
            t.token_type in (TokenType.L_PAREN, TokenType.R_PAREN) for g in params for t in g
        ),
        modifiers=tuple(modifiers),
        array_dims=array_dims,
        array_sized=array_sized,
        collation=collation,
        without_collation=text[: last_type_tok.end + 1],
        after_params=after_params,
    )


def strip_type_collation(type_text: str, dialect: Union[Dialect, str]) -> str:
    """`type_text` without its trailing ``COLLATE <name>`` clause (unchanged when it has none)."""
    tt = parse_type_text(type_text, dialect)
    if tt is None or tt.collation is None:
        return type_text
    return tt.without_collation


def _is_collate_word(tok: Any) -> bool:
    return _is_bare_word(tok) and tok.text.upper() == "COLLATE"


def _is_collation_name_token(tok: Any) -> bool:
    """A quoted identifier, or a bare ASCII identifier (``$`` allowed after the first character)."""
    if tok.token_type == TokenType.IDENTIFIER:
        return True
    return _is_bare_word(tok) and _is_plain_ascii_identifier(tok.text, allow_dollar=True)


def _is_collation_name(tail: Sequence[Any]) -> bool:
    """`tail` is ``<name>`` or ``<schema> . <name>`` (each a quoted or bare ASCII identifier)."""
    if len(tail) not in (1, 3):
        return False
    return all(
        tok.token_type == TokenType.DOT if pos == 1 else _is_collation_name_token(tok)
        for pos, tok in enumerate(tail)
    )


def _trailing_collate_index(stripped: str, toks: Optional[List[Any]]) -> Optional[int]:
    """Index of the ``COLLATE`` token of a trailing ``COLLATE [<schema>.]<name>``
    clause that follows at least one other token, or None."""
    if not toks:
        return None
    for tail_len in (3, 1):
        k = len(toks) - tail_len - 1
        if k >= 1 and _is_collate_word(toks[k]) and _is_collation_name(toks[k + 1 :]):
            return k
    return None


@functools.lru_cache(maxsize=4096)
def trailing_collation_name(text: str, dialect: Union[Dialect, str]) -> Optional[Tuple[Tuple[str, str, bool], ...]]:
    """The name parts of the trailing collation clause `split_trailing_collate`
    finds, as ``(source text, identifier text, quoted)`` per dot-separated part:
    ``(('pg_catalog', 'pg_catalog', False), ('"C"', 'C', True))``. None without one."""
    stripped = text.strip()
    toks = _type_tokens(stripped, dialect)
    k = _trailing_collate_index(stripped, toks)
    if k is None or toks is None:
        return None
    return tuple(
        (stripped[t.start : t.end + 1], t.text, t.token_type == TokenType.IDENTIFIER)
        for t in toks[k + 1 :]
        if t.token_type != TokenType.DOT
    )


@functools.lru_cache(maxsize=4096)
def split_trailing_collate(text: str, dialect: Union[Dialect, str]) -> Tuple[str, str]:
    """Split ``<type> COLLATE <name>`` (``<name>`` optionally schema-qualified)
    into the stripped type part and the collation tail, which keeps the
    whitespace before ``COLLATE`` (``("varchar(5)", ' COLLATE "C"')``; one space
    when there is none).

    The clause must end the text; otherwise the result is ``(text.strip(), "")``.
    Unlike `parse_type_text`, the part before the clause can be any token
    sequence. `collation_clause_name` accepts the same clause shapes."""
    stripped = text.strip()
    toks = _type_tokens(stripped, dialect)
    k = _trailing_collate_index(stripped, toks)
    if k is None or toks is None:
        return stripped, ""
    prev_end = toks[k - 1].end + 1
    tail = stripped[prev_end:]
    # `varchar(5)COLLATE "C"`: the tail is appended to other type text, so it
    # always starts with whitespace.
    return stripped[:prev_end], (" " + tail if toks[k].start == prev_end else tail)


@functools.lru_cache(maxsize=4096)
def split_array_suffix(text: str, dialect: Union[Dialect, str]) -> Tuple[str, str]:
    """Split a trailing run of unbounded array brackets off a type text:
    ``("numeric(10,2)", "[][]")`` for ``numeric(10,2)[][]``. The brackets must
    be adjacent ``[]`` pairs that end the stripped text; otherwise the
    result is ``(text.strip(), "")``. The element part is stripped."""
    stripped = text.strip()
    toks = _type_tokens(stripped, dialect)
    if not toks:
        return stripped, ""
    i = len(toks)
    end = len(stripped)
    while (
        i >= 2
        and toks[i - 1].token_type == TokenType.R_BRACKET
        and toks[i - 2].token_type == TokenType.L_BRACKET
        and toks[i - 1].start == toks[i - 2].end + 1
        and toks[i - 1].end + 1 == end
    ):
        end = toks[i - 2].start
        i -= 2
    if i == len(toks):
        return stripped, ""
    return stripped[:end].strip(), stripped[end:]


@functools.lru_cache(maxsize=4096)
def collapse_type_spacing(text: str, dialect: Union[Dialect, str]) -> str:
    """The stripped text with each whitespace (or comment) run between tokens
    collapsed to one space; quoted identifiers and literals keep their text.
    Text that does not tokenize is only stripped."""
    toks = _type_tokens(text, dialect)
    if toks is None:
        return text.strip()
    return _collapsed(text, toks)


@functools.lru_cache(maxsize=4096)
def type_base_upper(text: str, dialect: Union[Dialect, str]) -> str:
    """Upper-cased type text without its parenthesised type modifiers, spacing
    collapsed: ``TIMESTAMP WITH TIME ZONE`` for ``timestamp (3)  with time zone``,
    ``NUMERIC[]`` for ``numeric(10, 2)[]``. A token directly after a removed
    modifier group is separated by one space only when whitespace precedes it
    in the source. Text that does not tokenize is only stripped and upper-cased."""
    toks = _type_tokens(text, dialect)
    if toks is None:
        return text.strip().upper()
    parts: List[str] = []
    depth = 0
    prev_end = -1
    for tok in toks:
        gap = tok.start > prev_end + 1
        prev_end = tok.end
        if tok.token_type == TokenType.L_PAREN:
            depth += 1
            continue
        if depth:
            if tok.token_type == TokenType.R_PAREN:
                depth -= 1
            continue
        if parts and gap:
            parts.append(" ")
        parts.append(text[tok.start : tok.end + 1].upper())
    return "".join(parts)


@functools.lru_cache(maxsize=4096)
def type_text_words(text: str, dialect: Union[Dialect, str]) -> FrozenSet[str]:
    """Upper-cased bare words anywhere in the text (``{"DOUBLE", "PRECISION"}``);
    quoted identifiers, literals and numbers are not words. Empty when the
    text does not tokenize."""
    toks = _type_tokens(text, dialect) or []
    pg = _sqlglot_dialect(dialect) == "postgres"
    return frozenset(w for w in (_type_word(toks, i, pg) for i in range(len(toks))) if w is not None)


def _type_word(toks: Sequence[Any], i: int, pg: bool) -> Optional[str]:
    """The upper-cased type word token `i` stands for, or None.

    A bare word is a word. On PostgreSQL a quoted all-lowercase identifier is
    the same name as the bare word (``"int4"`` is ``int4``), and a name
    qualified by a schema other than ``pg_catalog`` is a user type, not a
    built-in one (``public."int4"``, ``public.int4``)."""
    tok = toks[i]
    if pg and tok.token_type == TokenType.IDENTIFIER:
        if tok.text != tok.text.lower() or not tok.text:
            return None
    elif not _is_bare_word(tok):
        return None
    if pg and i >= 2 and toks[i - 1].token_type == TokenType.DOT:
        schema = toks[i - 2]
        if schema.token_type == TokenType.IDENTIFIER:
            if schema.text != "pg_catalog":
                return None
        elif not (_is_bare_word(schema) and schema.text.upper() == "PG_CATALOG"):
            return None
    return tok.text.upper()


@functools.lru_cache(maxsize=4096)
def find_type_word(
    text: str, dialect: Union[Dialect, str], names: FrozenSet[str]
) -> Optional[Tuple[str, Optional[Tuple[int, ...]]]]:
    """The first bare word of the text in `names` (upper-cased), with the
    unsigned integer arguments of a ``( n [, n ...] )`` group directly after
    it (None when no such group follows), or None when no word matches."""
    toks = _type_tokens(text, dialect) or []
    pg = _sqlglot_dialect(dialect) == "postgres"
    for i, tok in enumerate(toks):
        word = _type_word(toks, i, pg)
        if word is None or word not in names:
            continue
        ints: List[int] = []
        j = i + 1
        if j < len(toks) and toks[j].token_type == TokenType.L_PAREN:
            j += 1
            closed = False
            while j < len(toks):
                value = _int_literal(toks[j : j + 1])
                if value is None:
                    break
                ints.append(value)
                j += 1
                if j < len(toks) and toks[j].token_type == TokenType.COMMA:
                    j += 1
                    continue
                closed = j < len(toks) and toks[j].token_type == TokenType.R_PAREN
                break
            if not closed:
                ints = []
        return word, (tuple(ints) if ints else None)
    return None


@functools.lru_cache(maxsize=4096)
def unwrap_generic_array_type(text: str, dialect: Union[Dialect, str]) -> Optional[str]:
    """The stripped element text of a generic ``ARRAY<elem>`` type text, or None."""
    stripped = text.strip()
    toks = _type_tokens(stripped, dialect)
    if not toks or len(toks) < 4:
        return None
    if not (
        _is_bare_word(toks[0])
        and toks[0].text.upper() == "ARRAY"
        and toks[1].token_type == TokenType.LT
        and toks[-1].token_type == TokenType.GT
    ):
        return None
    return stripped[toks[1].end + 1 : toks[-1].start].strip() or None


@functools.lru_cache(maxsize=4096)
def has_quoted_identifier(text: str, dialect: Union[Dialect, str]) -> bool:
    """True when the text contains a quoted identifier (or does not tokenize,
    which an unterminated quote causes)."""
    toks = _type_tokens(text, dialect)
    return toks is None or any(t.token_type == TokenType.IDENTIFIER for t in toks)


@functools.lru_cache(maxsize=4096)
def collation_clause_name(text: str, dialect: Union[Dialect, str]) -> Optional[Tuple[Tuple[str, str, bool], ...]]:
    """The name parts of a standalone ``COLLATE [<schema>.]<name>`` clause, in
    the form `trailing_collation_name` returns, or None for any other text."""
    stripped = text.strip()
    toks = _type_tokens(stripped, dialect)
    if not toks or not _is_collate_word(toks[0]) or not _is_collation_name(toks[1:]):
        return None
    tail = toks[1:]
    return tuple(
        (stripped[t.start : t.end + 1], t.text, t.token_type == TokenType.IDENTIFIER)
        for t in tail
        if t.token_type != TokenType.DOT
    )


@functools.lru_cache(maxsize=4096)
def drop_charset_clauses(text: str, dialect: Union[Dialect, str]) -> str:
    """The type text without its ``COLLATE <name>``, ``CHARACTER SET <name>`` and
    ``CHARSET <name>`` clauses and ``ZEROFILL`` words (each preceded by
    whitespace), spacing collapsed: ``CHAR(5)`` for
    ``CHAR(5) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin``. A clause's name runs
    to the next whitespace (``pg_catalog."C"``). Text that does not tokenize is
    only stripped."""
    toks = _type_tokens(text, dialect)
    if toks is None:
        return text.strip()
    n = len(toks)
    kept: List[Any] = []
    i = 0
    while i < n:
        tok = toks[i]
        if i > 0 and _is_bare_word(tok) and tok.start > toks[i - 1].end + 1:
            word = tok.text.upper()
            if word == "ZEROFILL":
                i += 1
                continue
            value = None
            if word in ("COLLATE", "CHARSET"):
                value = i + 1
            elif word == "CHARACTER" and i + 1 < n and _is_bare_word(toks[i + 1]) and toks[i + 1].text.upper() == "SET":
                value = i + 2
            if value is not None and value < n and toks[value].start > toks[value - 1].end + 1:
                j = value + 1
                while j < n and toks[j].start == toks[j - 1].end + 1:
                    j += 1
                i = j
                continue
        kept.append(tok)
        i += 1
    return _collapsed(text, kept)
