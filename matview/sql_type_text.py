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
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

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
    )


def strip_type_collation(type_text: str, dialect: Union[Dialect, str]) -> str:
    """`type_text` without its trailing ``COLLATE <name>`` clause (unchanged when it has none)."""
    tt = parse_type_text(type_text, dialect)
    if tt is None or tt.collation is None:
        return type_text
    return tt.without_collation
