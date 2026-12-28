"""SQLGlot-based SQL tokenization, parsing, normalization, AST validation, and builders."""

from __future__ import annotations

import string
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

import sqlglot
import sqlglot.errors
from sqlglot import exp as sqlglot_exp
from sqlglot import TokenType as SQLGlotTokenType
from sqlglot.tokenizer_core import TokenizerCore

from .engines import (
    AggFunc,
    ascii_fold,
    DEFAULT_OBJECT_PREFIX,
    Dialect,
    EngineSubdialect,
    EngineVersion,
    UnsupportedMaterializedViewError,
    _SQL_RESERVED_KEYWORDS,
    _sqlglot_dialect,
)
from .aggregate_semantics import is_sqlite_scalar_minmax_node, known_aggregate_names
from .reserved_words import BARE_UNSAFE_NAMES
from .logical_ir import (
    ColumnDef,
    JoinSpec,
    SelectItem,
    TableIndexDef,
    TableSchema,
    ViewIndexSpec,
    ViewSpec,
)

_ASCII_IDENT_START = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_ASCII_IDENT_CHARS = _ASCII_IDENT_START | frozenset("0123456789")
_ASCII_IDENT_CHARS_DOLLAR = _ASCII_IDENT_CHARS | frozenset("$")


def _is_plain_ascii_identifier(name: str, *, allow_dollar: bool = False) -> bool:
    """True when `name` is a bare ASCII identifier lexeme that never needs quoting.

    The lexeme class is an ASCII letter or `_`, then ASCII letters, digits and
    `_` (and `$` when `allow_dollar`). Keyword checks are the caller's concern.
    """
    if not name or name[0] not in _ASCII_IDENT_START:
        return False
    allowed = _ASCII_IDENT_CHARS_DOLLAR if allow_dollar else _ASCII_IDENT_CHARS
    return all(ch in allowed for ch in name)


def _is_word_or_ident_token(tk: Any) -> bool:
    if tk.token_type == SQLGlotTokenType.IDENTIFIER:
        return True
    if tk.token_type in (
        SQLGlotTokenType.STRING,
        SQLGlotTokenType.NUMBER,
        SQLGlotTokenType.RAW_STRING,
        SQLGlotTokenType.HEX_STRING,
        SQLGlotTokenType.BYTE_STRING,
        SQLGlotTokenType.BIT_STRING,
        SQLGlotTokenType.NATIONAL_STRING,
        SQLGlotTokenType.NATIONAL_RAW_STRING,
        SQLGlotTokenType.UNICODE_STRING,
        SQLGlotTokenType.HEREDOC_STRING,
    ):
        return False
    return bool(tk.text and (tk.text[0].isalpha() or tk.text[0] == "_"))


try:
    from sqlglot.dialects.mysql import MySQL as _SQLGlotMySQL
    from sqlglot.dialects.dialect import Dialect as _SQLGlotDialectBase

    class _MySQLDialect(_SQLGlotMySQL):
        class Tokenizer(_SQLGlotMySQL.Tokenizer):
            IDENTIFIERS = ["`", '"']
            QUOTES = ["'"]

        class Parser(_SQLGlotMySQL.Parser):
            FUNCTION_PARSERS = {
                **_SQLGlotMySQL.Parser.FUNCTION_PARSERS,
                # ``VALUES(col)`` reads one column, qualified or not (sqlglot's reads one bare identifier).
                "VALUES": lambda self: self.expression(
                    sqlglot_exp.Anonymous(this="VALUES", expressions=[self._parse_column()])
                ),
            }

    _SQLGlotDialectBase.classes["mysql"] = _MySQLDialect
    _SQLGlotDialectBase.classes["mariadb"] = _MySQLDialect
except Exception:
    pass


class _TokenSpan:
    """A token re-based onto source offsets (``end`` inclusive, like sqlglot tokens)."""

    __slots__ = ("token_type", "text", "start", "end")

    def __init__(self, token_type: Any, text: str, start: int, end: int) -> None:
        self.token_type = token_type
        self.text = text
        self.start = start
        self.end = end


_HEREDOC_TOKENIZER_CLASSES: Dict[str, Any] = {}


class _DollarTagCore(TokenizerCore):
    """sqlglot tokenizer core accepting only PostgreSQL dollar-quote tags.

    A tag is empty or an identifier (`[A-Za-z_][A-Za-z0-9_]*`). sqlglot reads any
    text up to the next `$` as a tag, so `$1,$q$x$q$` would start a literal at
    `$1,$` and fail unterminated; here such a `$` is a plain token instead.
    """

    __slots__ = ()

    def _scan_string(self, start: str) -> bool:
        if start == "$":
            text = self.sql
            pos = self._current  # first character after `$`
            end = pos
            while end < len(text) and text[end] in _ASCII_IDENT_CHARS:
                end += 1
            is_tag = end < len(text) and text[end] == "$" and (end == pos or text[pos] in _ASCII_IDENT_START)
            if not is_tag:
                self._add(self.heredoc_string_alternative)
                return True
        return super()._scan_string(start)


def _heredoc_tokenizer(sg_read: str) -> Any:
    """A new instance of the dialect's sqlglot tokenizer extended with PostgreSQL
    ``$tag$`` heredoc strings.

    Only the class is cached: a sqlglot tokenizer keeps its scan state on the
    instance, so a shared instance is not thread-safe.
    """
    tokenizer_cls = _HEREDOC_TOKENIZER_CLASSES.get(sg_read)
    if tokenizer_cls is None:
        base = sqlglot.Dialect.get_or_raise(sg_read).tokenizer_class

        class _HeredocTokenizer(base):
            SINGLE_TOKENS = {**base.SINGLE_TOKENS, "$": SQLGlotTokenType.HEREDOC_STRING}
            VAR_SINGLE_TOKENS = {*base.VAR_SINGLE_TOKENS, "$"}
            HEREDOC_STRINGS = ["$"]
            HEREDOC_TAG_IS_IDENTIFIER = True
            HEREDOC_STRING_ALTERNATIVE = SQLGlotTokenType.VAR
            # Command keywords (`DO`, ...) would swallow the rest of the text as one string.
            COMMANDS: Set[Any] = set()

            def _init_core(self) -> Any:
                core = super()._init_core()
                core.__class__ = _DollarTagCore
                return core

        tokenizer_cls = _HeredocTokenizer
        _HEREDOC_TOKENIZER_CLASSES[sg_read] = tokenizer_cls
    return tokenizer_cls(dialect=sg_read)


def _tokenize_column_def(sql: str, read: Union[str, Dialect, EngineSubdialect, EngineVersion, None] = "sqlite") -> List[Any]:
    """Tokens of one column definition (``name type constraint...``) or table constraint line.

    A column definition is a fragment, never a statement, so the dialect's command keywords do not apply: a
    column named ``execute``, ``prepare``, ``call`` or ``optimize`` is a name, and its type and constraints are
    still tokens (read as a statement, sqlglot turns the rest of the line into one string).
    """
    return _tokenize_sql(sql, read=read, commands=False)


def _dollar_quote_spans(sql: str, sg_read: str) -> List[Tuple[int, int]]:
    """Half-open source spans of the ``$tag$...$tag$`` literals in `sql`, located by sqlglot."""
    try:
        tokens = _heredoc_tokenizer(sg_read).tokenize(sql)
    except sqlglot.errors.TokenError:
        # An unterminated dollar quote: there is no complete literal to protect.
        return []
    return [
        (token.start, token.end + 1)
        for token in tokens
        if token.token_type == SQLGlotTokenType.HEREDOC_STRING
    ]


_COMMAND_FREE_TOKENIZER_CLASSES: Dict[str, Any] = {}


def _command_free_tokenize(sql: str, sg_read: str) -> List[Any]:
    """`sqlglot.tokenize` with the dialect's tokenizer minus its command keywords,
    which otherwise turn the rest of a fragment that starts with one (``REPLACE(``,
    ``SET``, ``EXECUTE``) into a single string token.

    Only the class is cached: a sqlglot tokenizer keeps its scan state on the
    instance, so a shared instance is not thread-safe.
    """
    tokenizer_cls = _COMMAND_FREE_TOKENIZER_CLASSES.get(sg_read)
    if tokenizer_cls is None:
        base = sqlglot.Dialect.get_or_raise(sg_read).tokenizer_class

        class _CommandFreeTokenizer(base):
            COMMANDS: Set[Any] = set()

        tokenizer_cls = _CommandFreeTokenizer
        _COMMAND_FREE_TOKENIZER_CLASSES[sg_read] = tokenizer_cls
    return tokenizer_cls(dialect=sg_read).tokenize(sql)


def _tokenize_sql(
    sql: str,
    read: Union[str, Dialect, EngineSubdialect, EngineVersion, None] = "sqlite",
    *,
    commands: bool = True,
    allow_dollar_quotes: bool = True,
) -> List[Any]:
    """Tokenize SQL while preserving dollar-quoted strings and dialect quoting rules.

    With ``commands=False`` a leading command keyword (``REPLACE``, ``SET``, ...)
    is an ordinary token: use it for expression fragments.

    Dollar-quoted literals (``$tag$...$tag$``, PostgreSQL function bodies and DO
    blocks) can reach any dialect's tokenizer, so they are located with a
    heredoc-enabled, command-free subclass of the dialect's own sqlglot
    tokenizer (`_dollar_quote_spans`); the SQL between them is tokenized by the
    dialect's tokenizer, and each literal becomes one HEREDOC_STRING token whose
    text is its full source slice (delimiters included), with source offsets.
    """
    sg_read = _sqlglot_dialect(read)

    def _tokenize(text: str) -> List[Any]:
        if not commands:
            return _command_free_tokenize(text, sg_read)
        toks = sqlglot.tokenize(text, read=sg_read)
        # sqlglot's tokenizers treat a leading command word (`REPLACE`, `EXECUTE`, `PREPARE`, ...) as a whole
        # statement and swallow the rest into one fake STRING token. `replace(s, 'a', 'z')` and `execute.k + 1`
        # (a table alias named like a command) are expressions: tokenize them without commands.
        if (
            len(toks) == 2
            and toks[0].token_type in sqlglot.Dialect.get_or_raise(sg_read).tokenizer_class.COMMANDS
            and toks[1].token_type == SQLGlotTokenType.STRING
            and toks[1].text.lstrip()[:1] in ("(", ".")
        ):
            return _command_free_tokenize(text, sg_read)
        return toks

    try:
        tokens: Optional[List[Any]] = _tokenize(sql)
    except sqlglot.errors.TokenError:
        tokens = None
    if not allow_dollar_quotes:
        return tokens if tokens is not None else _tokenize(sql)
    if tokens is not None and not any(
        token.token_type == SQLGlotTokenType.HEREDOC_STRING or token.text[:1] == "$" for token in tokens
    ):
        # No token is or starts with a dollar quote, so the SQL has no dollar-quoted literal.
        return tokens
    spans = _dollar_quote_spans(sql, sg_read)
    if not spans:
        return tokens if tokens is not None else _tokenize(sql)

    out: List[Any] = []

    def _append_segment(start: int, end: int) -> None:
        if start >= end:
            return
        for token in _tokenize(sql[start:end]):
            out.append(
                _TokenSpan(
                    token.token_type,
                    token.text,
                    token.start + start,
                    token.end + start,
                )
            )

    cursor = 0
    for start, end in spans:
        _append_segment(cursor, start)
        out.append(_TokenSpan(SQLGlotTokenType.HEREDOC_STRING, sql[start:end], start, end - 1))
        cursor = end
    _append_segment(cursor, len(sql))
    return out


def _refuse_unreadable_unicode_identifiers(sql: str, dialect: Dialect) -> None:
    """Refuse a PostgreSQL ``U&"..."`` identifier that the installed sqlglot
    cannot read: before 30.34 its tokens are ``U``, ``&`` and a quoted name,
    which parse as a bitwise AND, so another query would be maintained."""
    if dialect != Dialect.POSTGRES:
        return
    try:
        tokens = _tokenize_sql(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return  # The parser reports text that cannot be tokenized.
    for u, amp, name in zip(tokens, tokens[1:], tokens[2:]):
        if (
            u.token_type == SQLGlotTokenType.VAR
            and u.text in ("u", "U")
            and amp.token_type == SQLGlotTokenType.AMP
            and name.token_type == SQLGlotTokenType.IDENTIFIER
            and (amp.start, name.start) == (u.end + 1, amp.end + 1)  # Spaced, PostgreSQL reads the AND too.
        ):
            raise UnsupportedMaterializedViewError(
                f"The installed sqlglot cannot read the Unicode-escaped identifier "
                f"U&{sql[name.start : name.end + 1]}: it parses a bitwise AND. Write it as an ordinary quoted "
                f"identifier (the characters themselves in double quotes), or install sqlglot 30.34 or newer."
            )


def _refuse_pg_numeric_underscores(sql: str, dialect: Dialect) -> None:
    """Refuse PostgreSQL 16+ decimal/exponent/octal numeric literals with
    underscore separators (e.g. ``1_000``, ``1_000.2_5``, ``1e1_0``, ``0o7_7``)
    that sqlglot cannot parse (or silently misparses as ``1 AS _000``)."""
    if dialect != Dialect.POSTGRES:
        return
    try:
        tokens = _tokenize_sql(sql, read=dialect, commands=False)
    except sqlglot.errors.SqlglotError:
        return
    n = len(tokens)

    def _full_numeric_span_end(start_idx: int) -> int:
        end_pos = tokens[start_idx].end
        j = start_idx + 1
        while j < n and tokens[j].start == end_pos + 1:
            tt = tokens[j].token_type
            if tt in (SQLGlotTokenType.DOT, SQLGlotTokenType.NUMBER):
                end_pos = tokens[j].end
                j += 1
            elif tt == SQLGlotTokenType.VAR and tokens[j].text.startswith("_"):
                end_pos = tokens[j].end
                j += 1
            elif (
                tt in (SQLGlotTokenType.PLUS, SQLGlotTokenType.DASH)
                and j > start_idx
                and sql[end_pos : end_pos + 1] in ("e", "E")
            ):
                end_pos = tokens[j].end
                j += 1
            else:
                break
        return end_pos

    for i, tok in enumerate(tokens):
        # ``.1_0``: the leading dot is a token of its own, but part of the literal.
        lit_start = tok.start
        if i and tokens[i - 1].token_type == SQLGlotTokenType.DOT and tokens[i - 1].end + 1 == tok.start:
            lit_start = tokens[i - 1].start
        if tok.token_type == SQLGlotTokenType.NUMBER:
            lit = sql[tok.start : tok.end + 1]
            # sqlglot 30.39+ lexes ``1_000`` as one NUMBER; older releases split it
            # into NUMBER and VAR (below).
            if "_" in lit:
                full_lit = sql[lit_start : _full_numeric_span_end(i) + 1]
                suggested = full_lit.replace("_", "")
                raise UnsupportedMaterializedViewError(
                    f"PostgreSQL numeric literal {full_lit!r} uses underscore digit separators, "
                    f"which the SQL parser cannot parse safely across versions. Write the numeric literal "
                    f"without underscores instead (for example, {suggested})."
                )
        if (
            tok.token_type == SQLGlotTokenType.NUMBER
            and i + 1 < n
            and tokens[i + 1].token_type == SQLGlotTokenType.VAR
            and tokens[i + 1].start == tok.end + 1
        ):
            nxt = tokens[i + 1]
            if nxt.text.startswith("_"):
                full_lit = sql[lit_start : _full_numeric_span_end(i + 1) + 1]
                suggested = full_lit.replace("_", "")
                raise UnsupportedMaterializedViewError(
                    f"PostgreSQL numeric literal {full_lit!r} uses underscore digit separators, "
                    f"which the SQL parser cannot parse safely. Write the numeric literal "
                    f"without underscores instead (for example, {suggested})."
                )
            if (
                tok.text == "0"
                and len(nxt.text) > 1
                and nxt.text[0] in ("o", "O")
                and all(ch in "01234567_" for ch in nxt.text[1:])
            ):
                lit = sql[tok.start : nxt.end + 1]
                raise UnsupportedMaterializedViewError(
                    f"PostgreSQL octal numeric literal {lit!r} cannot be parsed safely by "
                    f"the SQL parser. Write the numeric literal in decimal form instead."
                )


def _refuse_pg_join_using_alias(sql: str, dialect: Dialect) -> None:
    """Refuse PostgreSQL 14+ ``JOIN ... USING (...) AS <alias>`` clauses that
    sqlglot cannot parse (raising raw ParseError / Command fallback), with an
    explicit UnsupportedMaterializedViewError and actionable rewrite remedy."""
    if dialect != Dialect.POSTGRES:
        return
    try:
        tokens = _tokenize_sql(sql, read=dialect, commands=False)
    except sqlglot.errors.SqlglotError:
        return
    n = len(tokens)
    i = 0
    while i < n:
        if (
            tokens[i].token_type == SQLGlotTokenType.USING
            and i + 1 < n
            and tokens[i + 1].token_type == SQLGlotTokenType.L_PAREN
        ):
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if tokens[j].token_type == SQLGlotTokenType.L_PAREN:
                    depth += 1
                elif tokens[j].token_type == SQLGlotTokenType.R_PAREN:
                    depth -= 1
                j += 1
            if (
                depth == 0
                and j + 1 < n
                and tokens[j].token_type == SQLGlotTokenType.ALIAS
                and _is_word_or_ident_token(tokens[j + 1])
            ):
                alias_tok = tokens[j + 1]
                raise UnsupportedMaterializedViewError(
                    f"PostgreSQL `JOIN ... USING (...) AS {alias_tok.text}` join-column aliases "
                    f"are not supported because the SQL parser cannot parse `USING (...) AS <alias>`. "
                    f"Remedy: rewrite the join with `ON` (e.g. `JOIN v ON u.g = v.g`, using "
                    f"`COALESCE(u.g, v.g)` for `RIGHT`/`FULL OUTER` joins)."
                )
        i += 1



def _fresh_internal_prefix(
    sql_texts: Sequence[str],
    names: Sequence[str] = (),
    read: Union[str, Dialect, EngineSubdialect, EngineVersion, None] = "sqlite",
) -> str:
    """``"__mv" + "x" * k + "_"`` for the smallest ``k`` such that no token of
    ``sql_texts`` (any kind, compared case-insensitively) and no name in
    ``names`` starts with it, so generated identifiers using the prefix can
    neither collide with nor be shadowed by a user identifier."""
    words = {n.lower() for n in names}
    for sql in sql_texts:
        words.update(tok.text.lower() for tok in _tokenize_sql(sql, read=read))
    tag = ""
    while any(w.startswith(f"__mv{tag}_") for w in words):
        tag += "x"
    return f"__mv{tag}_"


class SQLTokenType(str, Enum):
    WHITESPACE = "WHITESPACE"
    STRING = "STRING"
    DOLLAR_STRING = "DOLLAR_STRING"
    QUOTED_IDENT = "QUOTED_IDENT"
    NUMBER = "NUMBER"
    IDENT = "IDENT"
    OP = "OP"
    PUNCT = "PUNCT"


@dataclass(frozen=True)
class SQLToken:
    kind: SQLTokenType
    text: str
    start: int
    end: int

    @property
    def unquoted(self) -> str:
        if self.kind == SQLTokenType.QUOTED_IDENT:
            return _unquote_ident(self.text)
        return self.text


@dataclass(frozen=True)
class SQLSelectAST:
    raw_sql: str
    cte_names: Tuple[str, ...]
    has_cte: bool
    has_distinct: bool
    select_items: Tuple[SelectItem, ...]
    from_clause: Optional[str]
    joins: Tuple[JoinSpec, ...]
    where_clause: Optional[str]
    group_by_exprs: Tuple[str, ...]
    having_clause: Optional[str]
    has_window_func: bool
    has_compound_set_op: bool
    has_limit_or_order: bool
    has_subquery_in_from: bool
    sqlglot_ast: Optional[sqlglot_exp.Expr] = None


def _parse_bare_word(word: str, sg_dialect: str) -> sqlglot_exp.Expr:
    """A fragment that is one bare word, read in expression position and never as a statement.

    As a statement a keyword-like word is not what it means in an expression: ``start`` is ``START TRANSACTION``,
    ``cache`` is ``CACHE TABLE``, ``execute`` and ``fetch`` are commands. The keyword values and niladic functions
    the dialect defines (``NULL``, ``TRUE``, ``CURRENT_DATE``) parse as themselves; every other word is a column
    reference, including the words the dialect's parser refuses in expression position (``charset``, ``force``).
    """
    try:
        statements = sqlglot.parse(f"SELECT {word}", read=sg_dialect)
    except sqlglot.errors.SqlglotError:
        return sqlglot_exp.column(word)
    if len(statements) == 1 and isinstance(statements[0], sqlglot_exp.Select):
        projections = statements[0].expressions
        if len(projections) == 1 and isinstance(projections[0], (sqlglot_exp.Null, sqlglot_exp.Boolean, sqlglot_exp.Func)):
            return projections[0]
    return sqlglot_exp.column(word)


_STATEMENT_WORDS: Dict[str, FrozenSet[str]] = {}


def _statement_words(sg_dialect: str) -> FrozenSet[str]:
    """The words the dialect's parser reads as the start of a statement (``start``, ``cache``, ``merge``,
    ``truncate``, ``execute``, ...), taken from sqlglot's own parser and tokenizer tables."""
    words = _STATEMENT_WORDS.get(sg_dialect)
    if words is None:
        dialect = sqlglot.Dialect.get_or_raise(sg_dialect)
        parser_types = set(dialect.parser_class.STATEMENT_PARSERS)
        tokenizer = dialect.tokenizer_class
        words = frozenset(
            word.lower()
            for word, token_type in tokenizer.KEYWORDS.items()
            if word.isidentifier() and (token_type in parser_types or token_type in tokenizer.COMMANDS)
        )
        _STATEMENT_WORDS[sg_dialect] = words
    return words


def _is_bare_word(sql: str, token: Any) -> bool:
    """True for a token written as a plain word: not quoted, not a string or a number."""
    return token.text.isidentifier() and sql[token.start : token.end + 1] == token.text and token.token_type not in (
        SQLGlotTokenType.IDENTIFIER,
        SQLGlotTokenType.STRING,
        SQLGlotTokenType.NUMBER,
    )


def _quote_keywords_next_to_dots(sql: str, tokens: Sequence[Any], dialect: Dialect, *, every_word: bool = False) -> str:
    """`sql` with every keyword written next to a dot quoted (``charset.k`` -> ``"charset".k``; PostgreSQL folds
    the word first, as it folds an unquoted name). A word next to a dot is a qualifier or a column name in every
    dialect, whatever else it means, yet sqlglot's parsers refuse a keyword there; the quoted text names the same
    columns. `tokens` is the tokenization of `sql`; `sql` itself when no keyword is next to a dot.
    A word the tokenizer reads as a plain name can still be a keyword to the parser (``sql_no_cache``, a MySQL
    SELECT modifier): ``every_word`` quotes those too."""
    sg_dialect = _sqlglot_dialect(dialect)
    spans: List[Tuple[int, int, str]] = []
    for index, token in enumerate(tokens):
        if (token.token_type == SQLGlotTokenType.VAR and not every_word) or not _is_bare_word(sql, token):
            continue
        before = tokens[index - 1].token_type == SQLGlotTokenType.DOT if index else False
        # ``NOT .5``: a dot followed by a number is the start of a numeric literal (``.5``), not a qualifier dot.
        after = (
            index + 1 < len(tokens)
            and tokens[index + 1].token_type == SQLGlotTokenType.DOT
            and not (index + 2 < len(tokens) and tokens[index + 2].token_type == SQLGlotTokenType.NUMBER)
        )
        if before or after:
            name = ascii_fold(token.text) if dialect == Dialect.POSTGRES else token.text
            spans.append((token.start, token.end + 1, sqlglot_exp.to_identifier(name, quoted=True).sql(dialect=sg_dialect)))
    for start, end, quoted in reversed(spans):
        sql = sql[:start] + quoted + sql[end:]
    return sql


def parse_sql_expression_fragment(sql: str, dialect: Dialect, *, every_word: bool = False) -> Optional[sqlglot_exp.Expr]:
    """An expression fragment read in expression position, where statement-level parsing would misread it;
    None when the fragment needs no such reading (parse it as usual).

    Two things go wrong when a fragment cut out of a SELECT is parsed as if it were a statement. A word the
    parser reads as the start of a statement (``start``, ``cache``, ``merge``, ``truncate``, ``execute``:
    `_statement_words`) is a statement, not the column it names (``start.k``, ``start + 1``). And a word
    next to a dot is a qualifier or a column in every dialect, whatever else it means (``charset.k``,
    ``db.glob``), yet the parser refuses a keyword there. So a fragment that starts with a statement word, or has
    a keyword next to a dot, is parsed as the one projection of ``SELECT <fragment>``, the position it came
    from, with each keyword next to a dot quoted (in PostgreSQL after its own case folding): the AST names the
    same columns, with those identifiers marked as quoted.

    ``every_word`` quotes every word next to a dot, not only the ones the tokenizer marks as keywords: a word the
    tokenizer reads as a plain name can still be a keyword to the parser (``connect_by_root.k``: a prefix operator
    there), which `parse_sql_ast` finds out by the parser refusing the fragment.
    """
    sg_dialect = _sqlglot_dialect(dialect)
    try:
        tokens = _tokenize_column_def(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return None
    if not tokens:
        return None
    quoted_text = _quote_keywords_next_to_dots(sql, tokens, dialect, every_word=every_word)
    starts_statement = _is_bare_word(sql, tokens[0]) and tokens[0].text.lower() in _statement_words(sg_dialect)
    if quoted_text == sql and not starts_statement:
        return None
    projection = _read_as_projection(quoted_text, sg_dialect)
    if projection is None or (starts_statement and isinstance(projection, sqlglot_exp.Alias)):
        return None
    return projection


def _read_as_projection(text: str, sg_dialect: str) -> Optional[sqlglot_exp.Expr]:
    """`text` read as the one projection of ``SELECT <text>``, the position an expression fragment was cut out
    of; None when it is not exactly one expression there (several projections, a clause, an unparsed command)."""
    try:
        wrapped = sqlglot.parse(f"SELECT {text}", read=sg_dialect)
    except sqlglot.errors.SqlglotError:
        return None
    if len(wrapped) != 1 or not isinstance(wrapped[0], sqlglot_exp.Select):
        return None
    select = wrapped[0]
    projections = select.expressions
    if (
        {key for key, value in select.args.items() if value is not None} == {"expressions"}
        and len(projections) == 1
        and select.find(sqlglot_exp.Command) is None
    ):
        return projections[0]
    return None


def parseable_statement_text(sql: str, dialect: Dialect) -> str:
    """The text of a statement as the rest of the pipeline reads it: `sql` itself, unless sqlglot cannot read it
    only because a keyword is written next to a dot (``... FROM t AS glob GROUP BY glob.k``), in which case the
    same statement with those keywords quoted (`_quote_keywords_next_to_dots`). Every later parse of the text,
    wherever it happens, then reads what the server reads."""
    try:
        if sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect)).find(sqlglot_exp.Command) is None:
            return sql
    except sqlglot.errors.SqlglotError:
        pass
    try:
        tokens = _tokenize_column_def(sql, read=dialect)
        for every_word in (False, True):
            quoted = _quote_keywords_next_to_dots(sql, tokens, dialect, every_word=every_word)
            if quoted != sql and sqlglot.parse_one(quoted, read=_sqlglot_dialect(dialect)).find(sqlglot_exp.Command) is None:
                return quoted
    except sqlglot.errors.SqlglotError:
        pass
    return sql


def _read_with_the_first_word_quoted(sql: str, dialect: Dialect) -> Optional[sqlglot_exp.Expr]:
    """`sql` read as one projection with its first word quoted, for a fragment that begins with a word the parser
    cannot place (``if > 1``, ``if AND k``: ``IF`` is a function name to it, with no argument list here). The
    statement-level parse of such text is an unparsed Command, so the first word names a column, as it does
    anywhere in an expression. A result with an alias is no expression (``if foo``)."""
    try:
        tokens = _tokenize_column_def(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return None
    if not tokens or not _is_bare_word(sql, tokens[0]):
        return None
    first = tokens[0]
    quoted = sqlglot_exp.to_identifier(first.text, quoted=True).sql(dialect=_sqlglot_dialect(dialect))
    projection = _read_as_projection(sql[: first.start] + quoted + sql[first.end + 1 :], _sqlglot_dialect(dialect))
    return None if isinstance(projection, sqlglot_exp.Alias) else projection


def parse_sql_ast(
    sql: str,
    dialect: Dialect = Dialect.SQLITE,
    *,
    allow_command: bool = False,
) -> sqlglot_exp.Expr:
    """Parses a SQL expression or statement into a `sqlglot.exp.Expr` AST.

    A fragment that is one bare word is read in expression position (`_parse_bare_word`): ``start`` and
    ``cache`` name columns, they do not begin a statement.

    Expression fragments that begin with a statement keyword (for example
    ``replace(s, 'a', 'b')``, which sqlglot parses as a ``REPLACE INTO``
    ``Command`` at statement level) are read in expression position (`parse_sql_expression_fragment`),
    and so is any fragment that the statement-level parse turns into a ``Command`` (`_read_as_projection`),
    before the remaining ``Command`` nodes are refused.

    Unless ``allow_command=True`` (used only when scanning schema DDL for
    ``CREATE TABLE`` / ``CREATE INDEX`` statements while skipping unrelated DDL
    such as ``CREATE COLLATION``), refuses any remaining unparsed
    ``sqlglot.exp.Command`` fallback with ``UnsupportedMaterializedViewError``.
    """
    sg_d = _sqlglot_dialect(dialect)
    if not allow_command:
        fragment = parse_sql_expression_fragment(sql, dialect)
        if fragment is not None:
            return fragment
        if sql.strip().isidentifier():
            return _parse_bare_word(sql.strip(), sg_d)
    try:
        ast = sqlglot.parse_one(sql, read=sg_d)
    except sqlglot.errors.ParseError:
        # The parser refuses a fragment that has a word it takes for a keyword written next to a dot, though the
        # tokenizer reads it as a name (`parse_sql_expression_fragment`, ``every_word``).
        fragment = None if allow_command else parse_sql_expression_fragment(sql, dialect, every_word=True)
        if fragment is None:
            raise
        return fragment
    if not allow_command:
        if isinstance(ast, sqlglot_exp.Command):
            # Read as a statement, a fragment can begin an unparsed command (``if.k``, ``if + 1``: ``IF`` is
            # a function name to the parser); as the projection it was cut out of, it is an expression.
            projection = _read_as_projection(sql, sg_d)
            if projection is None:
                projection = _read_with_the_first_word_quoted(sql, dialect)
            if projection is not None:
                return projection
        cmd = ast if isinstance(ast, sqlglot_exp.Command) else ast.find(sqlglot_exp.Command)
        if cmd is not None:
            raise UnsupportedMaterializedViewError(
                f"The SQL parser could not parse {sql!r} as {dialect.value} SQL "
                f"(it fell back to an unparsed {cmd.this or 'Command'!r} node). "
                f"Rewrite the statement or expression into standard SQL syntax."
            )
    return ast


def _has_ascii_upper(name: str) -> bool:
    return ascii_fold(name) != name


def fold_postgres_unquoted_identifiers(sql: str) -> str:
    """Returns PostgreSQL `sql` with every unquoted identifier folded to lower case.

    PostgreSQL folds unquoted identifiers to lower case and keeps quoted ones
    exactly, so after this fold an identifier spelled with an upper-case letter
    is always a quoted one, and every name matview derives from the text is the
    catalog spelling. That makes the one emission rule sound: a PostgreSQL name
    that is not already lower case is quoted (``quote_sql_identifier``), never
    folded. Only identifier spans are rewritten (keywords, function names,
    literals and comments are untouched); text that does not parse is returned
    unchanged (its error is reported where the statement is compiled).
    """
    try:
        tree = sqlglot.parse_one(sql, read=_sqlglot_dialect(Dialect.POSTGRES))
    except sqlglot.errors.SqlglotError:
        return sql
    spans = []
    for ident in tree.find_all(sqlglot_exp.Identifier):
        start, end = ident.meta.get("start"), ident.meta.get("end")
        name = ident.name
        if ident.args.get("quoted") or start is None or end is None or not _has_ascii_upper(name):
            continue
        if sql[start : end + 1] == name:
            spans.append((start, end + 1))
    for start, end in sorted(set(spans), reverse=True):
        sql = sql[:start] + ascii_fold(sql[start:end]) + sql[end:]
    return sql


def tokenize_sql(
    sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> List[SQLToken]:
    """
    Tokenizes a SQL fragment into lossless typed `SQLToken` nodes backed by `sqlglot.tokenize`.
    """
    if not sql:
        return []
    sg_tokens = _tokenize_sql(sql, read=_sqlglot_dialect(dialect))
    tokens: List[SQLToken] = []
    cursor = 0
    n = len(sql)

    for sg_tok in sg_tokens:
        t_start = sg_tok.start
        t_end = sg_tok.end + 1
        if t_start > cursor:
            tokens.append(SQLToken(SQLTokenType.WHITESPACE, sql[cursor:t_start], cursor, t_start))
        raw_slice = sql[t_start:t_end]
        tt = sg_tok.token_type
        if tt in (
            SQLGlotTokenType.STRING,
            SQLGlotTokenType.RAW_STRING,
            SQLGlotTokenType.NATIONAL_STRING,
            SQLGlotTokenType.NATIONAL_RAW_STRING,
            SQLGlotTokenType.BYTE_STRING,
            SQLGlotTokenType.UNICODE_STRING,
        ):
            tokens.append(SQLToken(SQLTokenType.STRING, raw_slice, t_start, t_end))
        elif tt == SQLGlotTokenType.HEREDOC_STRING or raw_slice[:1] == "$":
            tokens.append(SQLToken(SQLTokenType.DOLLAR_STRING, raw_slice, t_start, t_end))
        elif tt == SQLGlotTokenType.IDENTIFIER or raw_slice[:1] in ('"', "`", "["):
            tokens.append(SQLToken(SQLTokenType.QUOTED_IDENT, raw_slice, t_start, t_end))
        elif tt in (SQLGlotTokenType.NUMBER, SQLGlotTokenType.BIT_STRING, SQLGlotTokenType.HEX_STRING):
            tokens.append(SQLToken(SQLTokenType.NUMBER, raw_slice, t_start, t_end))
        elif raw_slice in ("(", ")", ",", ".", ";"):
            tokens.append(SQLToken(SQLTokenType.PUNCT, raw_slice, t_start, t_end))
        elif raw_slice[:1].isalpha() or raw_slice[:1] == "_":
            # Split multi-word sqlglot keywords (e.g. "GROUP BY", "ORDER BY", "PRIMARY KEY")
            if any(ch.isspace() for ch in raw_slice):
                # sqlglot keeps the keyword's source slice; emit its words and the
                # whitespace runs between them at their source offsets.
                run_start = 0
                for pos in range(1, len(raw_slice) + 1):
                    if pos < len(raw_slice) and raw_slice[pos].isspace() == raw_slice[run_start].isspace():
                        continue
                    kind = (
                        SQLTokenType.WHITESPACE
                        if raw_slice[run_start].isspace()
                        else SQLTokenType.IDENT
                    )
                    tokens.append(
                        SQLToken(kind, raw_slice[run_start:pos], t_start + run_start, t_start + pos)
                    )
                    run_start = pos
            else:
                tokens.append(SQLToken(SQLTokenType.IDENT, raw_slice, t_start, t_end))
        else:
            tokens.append(SQLToken(SQLTokenType.OP, raw_slice, t_start, t_end))
        cursor = t_end

    if cursor < n:
        tokens.append(SQLToken(SQLTokenType.WHITESPACE, sql[cursor:n], cursor, n))
    return tokens


def _strip_outer_ident_quotes(s: str) -> str:
    """Strips a single pair of outer SQL identifier quotes without splitting on dots."""
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        return s[1:-1].replace('""', '"')
    if s.startswith("`") and s.endswith("`") and len(s) >= 2:
        return s[1:-1].replace("``", "`")
    if s.startswith("[") and s.endswith("]") and len(s) >= 2:
        return s[1:-1]
    return s


def quote_sql_identifier(
    ident: str,
    dialect: Dialect = Dialect.SQLITE,
    force: bool = False,
    allow_qualified: bool = True,
) -> str:
    """
    Quotes a SQL identifier via `sqlglot.exp.to_identifier` using dialect-appropriate
    delimiters (`"ident"` on SQLite/PostgreSQL, `` `ident` `` on MySQL/MariaDB) when
    `force=True`, when the identifier is a SQL reserved keyword, or when it contains
    spaces or special characters.
    """
    s = ident.strip()
    if not s:
        return s
    raw = _unquote_ident(s, dialect=dialect) if allow_qualified else _strip_outer_ident_quotes(s)
    if not (force or _identifier_needs_quotes(raw, dialect)):
        return raw
    sg_id = sqlglot_exp.to_identifier(raw, quoted=True)
    return sg_id.sql(dialect=_sqlglot_dialect(dialect))


def format_sql(
    sql: str,
    dialect: Dialect = Dialect.SQLITE,
    pretty: bool = False,
) -> str:
    """
    Formats and normalizes a SQL statement or script using `sqlglot.transpile`.
    """
    sg_dialect = _sqlglot_dialect(dialect)
    try:
        transpiled = sqlglot.transpile(sql, read=sg_dialect, write=sg_dialect, pretty=pretty)
        if transpiled:
            sep = ";\n" if pretty else "; "
            toks = _tokenize_sql(sql, read=sg_dialect)
            ends_with_semicolon = bool(
                toks
                and toks[-1].token_type == SQLGlotTokenType.SEMICOLON
                and not sql[toks[-1].end + 1 :].strip()
            )
            return sep.join(t.rstrip(";") for t in transpiled) + (";" if ends_with_semicolon else "")
    except sqlglot.errors.SqlglotError:
        pass
    # Unformattable input is returned as written (only outer whitespace
    # trimmed): rewriting its whitespace could alter string literals.
    return sql.strip()


def _identifier_needs_quotes(raw: str, dialect: Dialect) -> bool:
    """True when the identifier `raw` (its exact catalog spelling) must be quoted.

    A reserved word or a name outside the plain ASCII lexeme class always is.
    PostgreSQL also folds an unquoted name to lower case, so a name with an
    upper-case letter is only itself when quoted (see
    `fold_postgres_unquoted_identifiers`).
    """
    return (
        raw.upper() in _SQL_RESERVED_KEYWORDS
        or raw.lower() in BARE_UNSAFE_NAMES.get(dialect.value, ())
        or not _is_plain_ascii_identifier(raw)
        or (dialect == Dialect.POSTGRES and _has_ascii_upper(raw))
    )


def _ast_needs_quotes(raw_ident: str, original_ident: str, dialect: Dialect = Dialect.SQLITE) -> bool:
    """Returns True if an identifier was already quoted or requires dialect quoting."""
    orig = original_ident.strip()
    if (orig.startswith('"') and orig.endswith('"')) or (orig.startswith("`") and orig.endswith("`")):
        return True
    return _identifier_needs_quotes(raw_ident, dialect)


def _ast_ident_expr(
    ident: str,
    dialect: Dialect = Dialect.SQLITE,
    *,
    allow_qualified: bool = True,
) -> sqlglot_exp.Identifier:
    """Builds a `sqlglot.exp.Identifier` preserving dialect quoting requirements."""
    s = ident.strip()
    raw = _unquote_ident(s, dialect=dialect) if allow_qualified else _strip_outer_ident_quotes(s)
    return sqlglot_exp.to_identifier(raw, quoted=_ast_needs_quotes(raw, s, dialect))


def _ast_table_expr(
    name: str,
    dialect: Dialect = Dialect.SQLITE,
    *,
    allow_qualified: bool = True,
) -> sqlglot_exp.Table:
    """Builds a `sqlglot.exp.Table`, handling optional `schema.table` qualification."""
    s = name.strip()
    if allow_qualified and "." in s:
        try:
            parts = _split_top_level(s, ".", dialect=dialect)
        except sqlglot.errors.SqlglotError:
            parts = [s]
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            db_ident = _ast_ident_expr(parts[0], dialect)
            tbl_ident = _ast_ident_expr(parts[1], dialect)
            return sqlglot_exp.Table(this=tbl_ident, db=db_ident)
    return sqlglot_exp.Table(this=_ast_ident_expr(s, dialect, allow_qualified=allow_qualified))


def build_drop_sql(
    kind: str,
    names: Union[str, Sequence[str]],
    dialect: Dialect = Dialect.SQLITE,
    if_exists: bool = True,
    cascade: bool = False,
    on_table: Optional[str] = None,
    allow_qualified: bool = True,
) -> str:
    """Constructs a dialect-appropriate DROP statement via `sqlglot.exp.Drop`."""
    name_seq = [names] if isinstance(names, str) else list(names)
    tables = [_ast_table_expr(n, dialect, allow_qualified=allow_qualified) for n in name_seq]
    cluster = (
        sqlglot_exp.OnProperty(this=_ast_table_expr(on_table, dialect, allow_qualified=allow_qualified))
        if on_table
        else None
    )
    node = sqlglot_exp.Drop(
        tables=tables,
        kind=kind.strip().upper(),
        exists=if_exists,
        cascade=cascade,
        cluster=cluster,
    )
    return node.sql(dialect=_sqlglot_dialect(dialect)) + ";"


def build_alter_rename_table_sql(
    old_table: str,
    new_table: str,
    dialect: Dialect = Dialect.SQLITE,
) -> str:
    """Constructs an `ALTER TABLE ... RENAME ...` statement via `sqlglot.exp.Alter`."""
    node = sqlglot_exp.Alter(
        this=_ast_table_expr(old_table, dialect),
        kind="TABLE",
        actions=[sqlglot_exp.AlterRename(this=_ast_table_expr(new_table, dialect))],
    )
    return node.sql(dialect=_sqlglot_dialect(dialect)) + ";"


def build_select_sql(
    select_exprs: Sequence[str],
    from_table: str,
    where_sql: Optional[str] = None,
    group_by_exprs: Sequence[str] = (),
    having_sql: Optional[str] = None,
    order_by_exprs: Sequence[str] = (),
    limit: Optional[int] = None,
    dialect: Dialect = Dialect.SQLITE,
) -> str:
    """Builds a SELECT statement via `sqlglot.exp.Select` and serializes for `dialect`."""
    sg_dialect = _sqlglot_dialect(dialect)
    proj_nodes = [parse_sql_ast(expr, dialect=dialect) for expr in select_exprs]
    query = sqlglot_exp.select(*proj_nodes).from_(_ast_table_expr(from_table, dialect))
    if where_sql:
        query = query.where(parse_sql_ast(where_sql, dialect=dialect))
    if group_by_exprs:
        query = query.group_by(*(parse_sql_ast(g, dialect=dialect) for g in group_by_exprs))
    if having_sql:
        query = query.having(parse_sql_ast(having_sql, dialect=dialect))
    if order_by_exprs:
        order_nodes = [
            sqlglot.parse_one(f"SELECT 1 ORDER BY {o}", read=sg_dialect).args["order"].expressions[0]
            for o in order_by_exprs
        ]
        query = query.order_by(*order_nodes)
    if limit is not None:
        query = query.limit(int(limit))
    return query.sql(dialect=sg_dialect) + ";"


def build_insert_select_sql(
    target_table: str,
    columns: Sequence[str],
    select_sql_or_ast: Union[str, sqlglot_exp.Query],
    dialect: Dialect = Dialect.SQLITE,
) -> str:
    """Builds an `INSERT INTO tbl (cols) SELECT ...` statement via `sqlglot.exp.Insert`."""
    select_ast = (
        parse_sql_ast(select_sql_or_ast, dialect=dialect)
        if isinstance(select_sql_or_ast, str)
        else select_sql_or_ast
    )
    target = (
        sqlglot_exp.Schema(
            this=_ast_table_expr(target_table, dialect),
            expressions=[_ast_ident_expr(c, dialect, allow_qualified=False) for c in columns],
        )
        if columns
        else _ast_table_expr(target_table, dialect)
    )
    node = sqlglot_exp.Insert(this=target, expression=select_ast)
    return node.sql(dialect=_sqlglot_dialect(dialect)) + ";"


_MATVIEW_GENERATORS: Dict[str, Any] = {}


def _matview_generator_class(sg_dialect: str) -> Any:
    """The dialect's sqlglot generator with matview's DDL spelling conventions.

    `CREATE ALGORITHM = X VIEW` (sqlglot spells `ALGORITHM=X`) and
    `CREATE INDEX i ON t (cols)` (sqlglot spells `ON t(cols)`).
    """
    gen_cls = _MATVIEW_GENERATORS.get(sg_dialect)
    if gen_cls is None:
        base = sqlglot.Dialect.get_or_raise(sg_dialect).generator_class

        class _MatviewGenerator(base):
            def algorithmproperty_sql(self, expression: sqlglot_exp.AlgorithmProperty) -> str:
                return f"ALGORITHM = {self.sql(expression, 'this')}"

            def indexparameters_sql(self, expression: sqlglot_exp.IndexParameters) -> str:
                params_sql = super().indexparameters_sql(expression)
                parent = expression.parent
                if (
                    isinstance(parent, sqlglot_exp.Index)
                    and parent.args.get("table") is not None
                    and expression.args.get("columns")
                    and not self.sql(expression, "using")
                ):
                    return f" {params_sql}"
                return params_sql

        gen_cls = _MatviewGenerator
        _MATVIEW_GENERATORS[sg_dialect] = gen_cls
    return gen_cls


def _matview_generate(node: sqlglot_exp.Expr, sg_dialect: str) -> str:
    """`node.sql(sg_dialect)` with `_matview_generator_class` spelling conventions."""
    dialect_obj = sqlglot.Dialect.get_or_raise(sg_dialect)
    return _matview_generator_class(sg_dialect)(dialect=dialect_obj).generate(node, copy=True)


def build_create_view_sql(
    view_name: str,
    from_table: str,
    select_exprs: Sequence[str],
    where_sql: Optional[str] = None,
    dialect: Dialect = Dialect.SQLITE,
    replace: bool = False,
    algorithm: Optional[str] = None,
    allow_qualified_view: bool = True,
    derived_source: bool = False,
) -> str:
    """Builds a `CREATE [OR REPLACE] [ALGORITHM=...] VIEW` statement via `sqlglot.exp.Create`.

    `derived_source` reads `(SELECT * FROM from_table) AS from_table` instead of
    the table: the select list and `where_sql` still name the table's columns,
    and the optimizer merges the derived table away, but a MySQL view over a
    derived table is not updatable or insertable.
    """
    sg_dialect = _sqlglot_dialect(dialect)
    proj_nodes = [parse_sql_ast(expr, dialect=dialect) for expr in select_exprs]
    source: sqlglot_exp.Expr = _ast_table_expr(from_table, dialect)
    if derived_source:
        source = sqlglot_exp.select(sqlglot_exp.Star()).from_(source).subquery(alias=source.this.copy())
    query = sqlglot_exp.select(*proj_nodes).from_(source)
    if where_sql:
        query = query.where(parse_sql_ast(where_sql, dialect=dialect))
    props = None
    if algorithm:
        props = sqlglot_exp.Properties(
            expressions=[sqlglot_exp.AlgorithmProperty(this=sqlglot_exp.Var(this=algorithm.strip().upper()))]
        )
    node = sqlglot_exp.Create(
        this=_ast_table_expr(view_name, dialect, allow_qualified=allow_qualified_view),
        kind="VIEW",
        replace=replace,
        expression=query,
        properties=props,
    )
    return _matview_generate(node, sg_dialect) + ";"


def _is_single_identifier_lexeme(text: str) -> bool:
    """True when `text` is exactly one identifier: a non-empty `"..."`, `` `...` ``
    or `[...]` quoted identifier, or a bare ASCII identifier.

    Every quoting style is recognised whatever the target dialect (SQLite's
    tokenizer accepts all three), matching the historic contract of the index
    key-spec helpers.
    """
    try:
        toks = _tokenize_sql(text, read="sqlite")
    except sqlglot.errors.SqlglotError:
        return False
    if len(toks) != 1 or toks[0].start != 0 or toks[0].end != len(text) - 1:
        return False
    tok = toks[0]
    if tok.token_type == SQLGlotTokenType.IDENTIFIER:
        return bool(tok.text)
    # A bare word: not a literal, and its text is the whole source lexeme.
    return _is_word_or_ident_token(tok) and len(tok.text) == len(text) and _is_plain_ascii_identifier(tok.text)


def rendered_call_head(node: sqlglot_exp.Expr, dialect: str) -> str:
    """Upper-cased source text before the first `(` token of `node` rendered in
    `dialect` (``RANDOM`` for ``exp.Rand`` on PostgreSQL), or the whole
    rendering when it has none. A `(` inside a string literal or quoted
    identifier is not a call parenthesis."""
    rendered = node.sql(dialect=dialect)
    try:
        toks = _tokenize_sql(rendered, read=dialect, commands=False)
    except sqlglot.errors.SqlglotError:
        toks = []
    for tok in toks:
        if tok.token_type == SQLGlotTokenType.L_PAREN:
            return rendered[: tok.start].strip().upper()
    return rendered.strip().upper()


def _strip_mysql_functional_key_parens(spec: str) -> str:
    """Drop the outer parentheses of a MySQL functional key part ``((expr)) [ASC|DESC]``.

    Returns `spec` unchanged unless it starts with two adjacent `(` and its last
    `)` is directly preceded by another `)` and followed only by an optional
    ASC/DESC keyword.
    """
    try:
        toks = _tokenize_sql(spec, read="mysql")
    except sqlglot.errors.SqlglotError:
        return spec
    if (
        len(toks) < 4
        or toks[0].start != 0
        or toks[0].token_type != SQLGlotTokenType.L_PAREN
        or toks[1].token_type != SQLGlotTokenType.L_PAREN
        or toks[1].start != toks[0].end + 1
    ):
        return spec
    last = len(toks) - 1
    if toks[last].token_type in (SQLGlotTokenType.ASC, SQLGlotTokenType.DESC):
        last -= 1
    close_tok = toks[last]
    if (
        close_tok.token_type != SQLGlotTokenType.R_PAREN
        or toks[last - 1].token_type != SQLGlotTokenType.R_PAREN
        or toks[last - 1].end + 1 != close_tok.start
    ):
        return spec
    return spec[1 : close_tok.start] + spec[close_tok.end + 1 :]


def _parse_index_col_ast(col_spec: str, dialect: Dialect) -> sqlglot_exp.Expr:
    """Parses an index key specification into a sqlglot AST expression."""
    cleaned = col_spec.strip()
    if _is_single_identifier_lexeme(cleaned):
        return sqlglot_exp.Column(this=_ast_ident_expr(cleaned, dialect, allow_qualified=False))
    # MySQL functional index keys wrap expressions in outer `((expr))`; strip one layer
    # before feeding sqlglot so serialization does not emit redundant triple parens.
    probe_spec = cleaned
    if dialect == Dialect.MYSQL:
        probe_spec = _strip_mysql_functional_key_parens(cleaned)
    sg_dialect = _sqlglot_dialect(dialect)
    probe_ast = sqlglot.parse_one(f"CREATE INDEX __mv_probe_idx ON __mv_probe_tbl ({probe_spec})", read=sg_dialect)
    if isinstance(probe_ast, sqlglot_exp.Create) and isinstance(probe_ast.this, sqlglot_exp.Index):
        params = probe_ast.this.args.get("params")
        if params and params.args.get("columns"):
            return params.args["columns"][0]
    return parse_sql_ast(cleaned, dialect=dialect)


def build_create_index_sql(
    index_name: str,
    table_name: str,
    col_specs: Sequence[str],
    dialect: Dialect = Dialect.SQLITE,
    unique: bool = False,
    using_method: Optional[str] = None,
    where_clause: Optional[str] = None,
    nulls_not_distinct: bool = False,
    allow_qualified: bool = True,
) -> str:
    """Builds a `CREATE [UNIQUE] INDEX` statement via `sqlglot.exp.Create` and `sqlglot.exp.Index`."""
    sg_dialect = _sqlglot_dialect(dialect)
    cols = [_parse_index_col_ast(c, dialect) for c in col_specs]
    where_node = None
    if where_clause:
        where_node = sqlglot_exp.Where(this=parse_sql_ast(where_clause, dialect=dialect))
    params = sqlglot_exp.IndexParameters(
        using=sqlglot_exp.Var(this=using_method.strip()) if using_method else None,
        columns=cols,
        where=where_node,
    )
    tbl_expr = _ast_table_expr(table_name, dialect, allow_qualified=allow_qualified)
    node = sqlglot_exp.Create(
        this=sqlglot_exp.Index(
            this=_ast_ident_expr(index_name, dialect, allow_qualified=False),
            table=tbl_expr,
            params=params,
        ),
        kind="INDEX",
        unique=unique,
    )
    sql = _matview_generate(node, sg_dialect)
    if nulls_not_distinct:
        sql = f"{sql} NULLS NOT DISTINCT"
    return sql + ";"


def _has_mysql_executable_comment(sql: str) -> bool:
    """True iff ``sql`` contains a MySQL/MariaDB executable block comment
    (``/*! ... */`` or ``/*M! ... */``) outside string literals, quoted
    identifiers, and line comments (``-- ...``, ``# ...``).

    Token spans come from ``sqlglot.tokenize(..., read="mysql")``, so only
    inter-token gaps (whitespace and comments) are inspected.
    """
    if not sql:
        return False
    try:
        toks = _tokenize_sql(sql, read="mysql", commands=False, allow_dollar_quotes=False)
    except sqlglot.errors.TokenError:
        return False
    spans: List[Tuple[int, int]] = []
    cursor = 0
    for tok in toks:
        if tok.start > cursor:
            spans.append((cursor, tok.start))
        # Multi-word merged keywords (e.g. `GROUP /*! ... */ BY`, `ORDER /*! ... */ BY`,
        # `PARTITION /*! ... */ BY`) embed comments inside a single token span.
        if (
            getattr(tok, "comments", None)
            and tok.token_type not in (SQLGlotTokenType.STRING, SQLGlotTokenType.IDENTIFIER)
            and tok.end >= tok.start
        ):
            spans.append((tok.start, tok.end + 1))
        cursor = tok.end + 1
    if cursor < len(sql):
        spans.append((cursor, len(sql)))

    for g_start, g_end in spans:
        i = g_start
        while i < g_end:
            ch = sql[i]
            if ch == "#" or (ch == "-" and i + 1 < g_end and sql[i + 1] == "-"):
                while i < g_end and sql[i] != "\n":
                    i += 1
                i += 1
                continue
            if ch == "/" and i + 1 < g_end and sql[i + 1] == "*":
                if i + 2 < g_end and (
                    sql[i + 2] == "!"
                    or (sql[i + 2] == "M" and i + 3 < g_end and sql[i + 3] == "!")
                ):
                    return True
                i += 2
                while i + 1 < g_end and not (sql[i] == "*" and sql[i + 1] == "/"):
                    i += 1
                i += 2
                continue
            i += 1
    return False


def _refuse_mysql_executable_comments(sql: str) -> None:
    if _has_mysql_executable_comment(sql):
        raise UnsupportedMaterializedViewError(
            "MySQL/MariaDB executable comments (/*! ... */ or /*M! ... */) are not supported "
            "in materialized view definitions because the server executes them conditionally by "
            "version while the parser strips comments. Remedy: if your server runs the comment, "
            "copy its text (without the markers and version number) into the query; otherwise "
            "delete the comment."
        )


# Keywords that name a trailing clause and that engines also accept as a column name (`SELECT offset FROM t`,
# `WHERE window > 1`): sqlglot reads them as clause keywords wherever they stand.
_CLAUSE_OR_NAME_KEYWORDS = frozenset({SQLGlotTokenType.WINDOW, SQLGlotTokenType.OFFSET, SQLGlotTokenType.FETCH})
# What can start the count of an OFFSET or FETCH clause: a literal, a parenthesised expression or a parameter.
_CLAUSE_COUNT_STARTS = frozenset({
    SQLGlotTokenType.NUMBER, SQLGlotTokenType.L_PAREN, SQLGlotTokenType.PARAMETER, SQLGlotTokenType.PLACEHOLDER,
})


def _starts_trailing_clause(tokens: Sequence[Any], index: int, open_limits: Sequence[bool]) -> bool:
    """Whether the WINDOW, OFFSET or FETCH token ``tokens[index]`` starts the clause it names, not a column name.

    The decision is made by what follows the keyword and, for OFFSET, by the LIMIT of its own SELECT, never by
    the token just before it (`g window` is an alias, and after `DIV`, `XOR`, `<=>` or `|` an operand follows as
    after any operator): a clause needs its own shape, a name is anything else.

    - `WINDOW name AS (`;
    - `OFFSET` after a LIMIT of the same SELECT (``open_limits[index]``, see `_open_limit_flags`; any count
      expression may follow: `OFFSET -1`, `OFFSET '1'`, `OFFSET abs(1)`), or, without a LIMIT, followed by a
      number, `(` or a parameter (`OFFSET 1 ROWS`);
    - `FETCH {FIRST | NEXT}` and a count, `ROW` or `ROWS`.
    """
    token_type = tokens[index].token_type
    after = [token.token_type for token in tokens[index + 1 : index + 4]]
    if token_type == SQLGlotTokenType.WINDOW:
        return len(after) == 3 and after[1] == SQLGlotTokenType.ALIAS and after[2] == SQLGlotTokenType.L_PAREN
    if not after:
        return False
    if token_type == SQLGlotTokenType.FETCH:
        return (
            after[0] in (SQLGlotTokenType.FIRST, SQLGlotTokenType.NEXT)
            and len(after) > 1
            and after[1] in (*_CLAUSE_COUNT_STARTS, SQLGlotTokenType.ROW, SQLGlotTokenType.ROWS)
        )
    if token_type != SQLGlotTokenType.OFFSET:
        return False
    return after[0] in _CLAUSE_COUNT_STARTS or open_limits[index]


def _open_limit_flags(tokens: Sequence[Any]) -> List[bool]:
    """For each token, whether a LIMIT clause is open before it: one at the same parenthesis depth, in the same
    statement (a LIMIT ends its SELECT, so nothing at that depth follows it but its own count and OFFSET).

    `LIMIT 1 OFFSET <count>` takes any expression as the count, so no token that follows decides; a column named
    `offset` cannot follow a LIMIT of its own SELECT. One forward pass keeps the state of each open parenthesis
    on a stack, so the whole text costs O(tokens) however many keywords it holds. A parenthesis that was
    closed hides the LIMITs inside it, and one that was never opened hides everything before it.
    """
    flags: List[bool] = []
    open_limit = False
    enclosing: List[bool] = []
    for at, token in enumerate(tokens):
        flags.append(open_limit)
        token_type = token.token_type
        if token_type == SQLGlotTokenType.L_PAREN:
            enclosing.append(open_limit)
            open_limit = False
        elif token_type == SQLGlotTokenType.R_PAREN:
            open_limit = enclosing.pop() if enclosing else False
        elif token_type == SQLGlotTokenType.SEMICOLON:
            open_limit = False
        elif token_type == SQLGlotTokenType.LIMIT and (at == 0 or tokens[at - 1].token_type != SQLGlotTokenType.DOT):
            open_limit = True
    return flags


def _keyword_is_a_name(tokens: Sequence[Any], index: int, dialect: Dialect, open_limits: Sequence[bool]) -> bool:
    """Whether the clause-or-name keyword token ``tokens[index]`` is a column name in ``dialect``.

    SQLite has no FETCH clause, so there `fetch` is always a name; elsewhere, as for `offset` and `window`
    everywhere, a keyword is a name unless it starts its clause (`LIMIT 1 OFFSET 2`, `WINDOW w AS (...)`).
    PostgreSQL reserves all three words as names, except as a column label after `AS` and after a dot
    (`SELECT g AS window`, `t.offset`): only there are they names.
    """
    if tokens[index].token_type not in _CLAUSE_OR_NAME_KEYWORDS:
        return False
    if dialect == Dialect.POSTGRES:
        return index > 0 and tokens[index - 1].token_type in (SQLGlotTokenType.ALIAS, SQLGlotTokenType.DOT)
    if tokens[index].token_type == SQLGlotTokenType.FETCH and dialect == Dialect.SQLITE:
        return True
    return not _starts_trailing_clause(tokens, index, open_limits)


# The quote that makes a keyword a plain name for sqlglot's parser, which would otherwise read `GROUP BY window`
# as a GROUP BY and a WINDOW clause. PostgreSQL folds an unquoted name to lower case, so it is quoted as such.
_KEYWORD_NAME_QUOTES = {Dialect.SQLITE: '"', Dialect.MYSQL: "`", Dialect.POSTGRES: '"'}


def _strip_sql_comments(
    sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> str:
    """Strips `-- ...` line comments and `/* ... */` block comments via `sqlglot.tokenize`.

    It also quotes the keywords that the engine reads as column names (`window`, `offset`, `fetch`: see
    `_keyword_is_a_name`) where they do not start their clause, which sqlglot's parser would take for clause
    keywords: the quoted name resolves to the same column.
    """
    if not sql:
        return ""
    toks = _tokenize_sql(sql, read=_sqlglot_dialect(dialect))
    if not toks:
        return ""
    out: List[str] = []
    cursor = 0
    quote = _KEYWORD_NAME_QUOTES.get(dialect)
    open_limits = _open_limit_flags(toks) if quote else []
    for index, tok in enumerate(toks):
        if tok.start > cursor:
            gap = sql[cursor:tok.start]
            if "--" in gap or "/*" in gap:
                out.append(" ")
            else:
                out.append(gap)
        text = sql[tok.start : tok.end + 1]
        if quote and _keyword_is_a_name(toks, index, dialect, open_limits):
            name = text.lower() if dialect == Dialect.POSTGRES else text
            out.append(f"{quote}{name}{quote}")
        else:
            out.append(text)
        cursor = tok.end + 1
    return "".join(out).strip()


def _unquote_ident(
    ident: str,
    dialect: Dialect = Dialect.SQLITE,
) -> str:
    """Unquotes a SQL identifier or extracts the last component of a qualified name via `sqlglot.tokenize`."""
    s = ident.strip()
    if not s:
        return s
    if "." in s:
        try:
            parts = _split_top_level(s, ".", dialect=dialect)
            if len(parts) > 1:
                s = parts[-1].strip()
        except sqlglot.errors.SqlglotError:
            pass
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        return s[1:-1].replace('""', '"')
    if s.startswith("`") and s.endswith("`") and len(s) >= 2:
        return s[1:-1].replace("``", "`")
    if s.startswith("[") and s.endswith("]") and len(s) >= 2:
        return s[1:-1]
    return s


PgQualifiedName = Tuple[Optional[str], str]

_PG_NON_NAME_TOKENS = frozenset({
    SQLGlotTokenType.L_PAREN, SQLGlotTokenType.R_PAREN, SQLGlotTokenType.L_BRACKET,
    SQLGlotTokenType.R_BRACKET, SQLGlotTokenType.COMMA, SQLGlotTokenType.SEMICOLON,
    SQLGlotTokenType.DOT, SQLGlotTokenType.EQ, SQLGlotTokenType.STRING,
    SQLGlotTokenType.NUMBER, SQLGlotTokenType.COLLATE,
})


def _pg_tokens(sql: str) -> List[Any]:
    try:
        return list(_tokenize_sql(sql, read="postgres"))
    except sqlglot.errors.SqlglotError:
        return []


def _pg_tok_is_name(tok: Any) -> bool:
    return tok.token_type not in _PG_NON_NAME_TOKENS


def _pg_tok_ident(tok: Any) -> str:
    """Case-folded PostgreSQL identifier text (quoted identifiers keep their case)."""
    return tok.text if tok.token_type == SQLGlotTokenType.IDENTIFIER else tok.text.lower()


def _pg_qualified_name_at(toks: Sequence[Any], i: int) -> Tuple[Optional[PgQualifiedName], int]:
    """``[schema.]name`` starting at token ``i``: ``((schema, name), next_i)``."""
    parts: List[str] = []
    while i < len(toks) and _pg_tok_is_name(toks[i]):
        parts.append(_pg_tok_ident(toks[i]))
        i += 1
        if i < len(toks) and toks[i].token_type == SQLGlotTokenType.DOT:
            i += 1
            continue
        break
    if not parts:
        return None, i
    return ((parts[-2] if len(parts) >= 2 else None), parts[-1]), i


def pg_collation_ref(raw_coll: str) -> Optional[PgQualifiedName]:
    """The collation named by ``raw_coll`` (``ci``, ``"s"."Ci"``, ``COLLATE ci``)."""
    toks = _pg_tokens(raw_coll or "")
    i = 1 if toks and toks[0].token_type == SQLGlotTokenType.COLLATE else 0
    name, j = _pg_qualified_name_at(toks, i)
    return name if name is not None and j == len(toks) else None


@dataclass(frozen=True)
class PgTypeRef:
    """A PostgreSQL column/cast type, read with the sqlglot tokenizer.

    ``words`` is the upper-cased base type without schema, type modifiers or
    array brackets (``TIMESTAMP WITH TIME ZONE``, ``NUMERIC``); ``name`` is
    the (schema, name) of a single-word, possibly qualified, type name;
    ``collation`` is the trailing ``COLLATE`` clause."""

    words: str
    name: Optional[PgQualifiedName]
    collation: Optional[PgQualifiedName]


def pg_type_ref(type_sql: str) -> Optional[PgTypeRef]:
    return _pg_type_ref_from_tokens(_pg_tokens(type_sql or ""))


def _pg_type_ref_from_tokens(toks: Sequence[Any]) -> Optional[PgTypeRef]:
    if not toks:
        return None
    depth = 0
    words: List[str] = []
    name: Optional[PgQualifiedName] = None
    collation: Optional[PgQualifiedName] = None
    i = 0
    while i < len(toks):
        tt = toks[i].token_type
        if tt in (SQLGlotTokenType.L_PAREN, SQLGlotTokenType.L_BRACKET):
            depth += 1
        elif tt in (SQLGlotTokenType.R_PAREN, SQLGlotTokenType.R_BRACKET):
            depth -= 1
        elif depth == 0 and tt == SQLGlotTokenType.COLLATE:
            collation, _ = _pg_qualified_name_at(toks, i + 1)
            break
        elif depth == 0 and _pg_tok_is_name(toks[i]):
            qn, j = _pg_qualified_name_at(toks, i)
            if qn is not None:
                if not words:
                    name = qn
                else:
                    name = None
                words.append(qn[1].upper() if qn[0] in (None, "pg_catalog") else f"{qn[0].upper()}.{qn[1].upper()}")
                i = j
                continue
        i += 1
    if not words:
        return None
    return PgTypeRef(words=" ".join(words), name=name, collation=collation)


def _pg_parse_bool(raw: str) -> Optional[bool]:
    """PostgreSQL ``parse_bool``: unique prefixes of true/false/yes/no, on/off, 1/0."""
    v = raw.strip().lower()
    if not v:
        return None
    if "true".startswith(v) or "yes".startswith(v) or v in ("on", "1"):
        return True
    if "false".startswith(v) or "no".startswith(v) or v in ("off", "of", "0"):
        return False
    return None


def _pg_statement_tokens(schema_sql: str, _depth: int = 0) -> List[List[Any]]:
    """Statements of PostgreSQL DDL as token lists. psql meta-command lines
    (``\\connect``, ``\\restrict key``: no terminating semicolon) are dropped,
    and the bodies of ``DO $$ ... $$`` blocks are read as statements too (the
    common ``CREATE DOMAIN`` / ``CREATE TYPE`` idempotence idiom); inside a
    block, a statement starts at its first ``CREATE``."""
    lines = (schema_sql or "").split("\n")
    cleaned = "\n".join("" if ln.lstrip().startswith("\\") else ln for ln in lines)
    stmts: List[List[Any]] = [[]]
    for tok in _pg_tokens(cleaned):
        if tok.token_type == SQLGlotTokenType.SEMICOLON:
            stmts.append([])
        else:
            stmts[-1].append(tok)
    out: List[List[Any]] = []
    for st in stmts:
        if not st:
            continue
        out.append(st)
        if _depth < 3 and st[0].text.upper() == "DO":
            for tok in st:
                if tok.token_type == SQLGlotTokenType.HEREDOC_STRING:
                    text = tok.text
                    tag_end = text.find("$", 1)
                    if text.startswith("$") and tag_end > 0:
                        tag = text[: tag_end + 1]
                        body = text[len(tag):-len(tag)] if text.endswith(tag) and len(text) >= 2 * len(tag) else ""
                        for inner in _pg_statement_tokens(body, _depth + 1):
                            starts = [i for i, t in enumerate(inner) if t.token_type == SQLGlotTokenType.CREATE]
                            if starts:
                                out.append(inner[starts[0]:])
    return out


def _pg_paren_items(toks: Sequence[Any], i: int) -> Tuple[List[List[Any]], int]:
    """Comma-separated items of the parenthesized list opening at token ``i``."""
    items: List[List[Any]] = [[]]
    depth = 0
    while i < len(toks):
        tt = toks[i].token_type
        if tt in (SQLGlotTokenType.L_PAREN, SQLGlotTokenType.L_BRACKET):
            depth += 1
            if depth == 1:
                i += 1
                continue
        elif tt in (SQLGlotTokenType.R_PAREN, SQLGlotTokenType.R_BRACKET):
            depth -= 1
            if depth == 0:
                return [it for it in items if it], i + 1
        elif tt == SQLGlotTokenType.COMMA and depth == 1:
            items.append([])
            i += 1
            continue
        if depth >= 1:
            items[-1].append(toks[i])
        i += 1
    return [it for it in items if it], i


def _pg_option_value(item: Sequence[Any]) -> Tuple[str, List[Any]]:
    """``key = value`` (or a bare ``key``) of a CREATE COLLATION / RANGE option."""
    key = item[0].text.lower() if item else ""
    rest = list(item[1:])
    if rest and rest[0].token_type == SQLGlotTokenType.EQ:
        rest = rest[1:]
    return key, rest


def pg_offline_nondet_collations(schema_sql: str) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    """Nondeterministic collations and the named types that carry one, from
    offline PostgreSQL DDL, read with the sqlglot tokenizer.

    Returns ``(collations, types)`` as ``schema.name`` plus the bare ``name``
    for unqualified or ``public`` objects. Handles ``CREATE COLLATION ...
    (deterministic = <bool>)`` and ``CREATE COLLATION ... FROM <collation>``,
    domains (with or without ``AS``; an explicit ``COLLATE`` overrides the base
    type's), composite types, and range types (``collation =``, or a subtype
    that carries one) with their explicit or default multirange name."""
    stmts = _pg_statement_tokens(schema_sql)
    colls: Set[str] = set()
    types: Set[str] = set()

    def _names(qn: PgQualifiedName) -> List[str]:
        ns, nm = qn
        if ns is None:
            # Created in the first search_path schema, normally public.
            return [nm, f"public.{nm}"]
        return [f"{ns}.{nm}", nm] if ns == "public" else [f"{ns}.{nm}"]

    def _in(qn: Optional[PgQualifiedName], known: Set[str]) -> bool:
        if qn is None:
            return False
        ns, nm = qn
        return (f"{ns}.{nm}" if ns is not None else nm) in known

    def _type_is_nondet(type_toks: Sequence[Any]) -> bool:
        ref = _pg_type_ref_from_tokens(type_toks)
        if ref is None:
            return False
        if ref.collation is not None:
            return _in(ref.collation, colls)
        return _in(ref.name, types)

    parsed: List[Tuple[str, PgQualifiedName, Any]] = []
    for st in stmts:
        if len(st) < 3 or st[0].token_type != SQLGlotTokenType.CREATE:
            continue
        kind = st[1].text.upper()
        i = 2
        if kind == "COLLATION":
            if [t.text.upper() for t in st[i:i + 3]] == ["IF", "NOT", "EXISTS"]:
                i += 3
            qn, i = _pg_qualified_name_at(st, i)
            if qn is None or i >= len(st):
                continue
            if st[i].token_type == SQLGlotTokenType.FROM:
                src, _ = _pg_qualified_name_at(st, i + 1)
                parsed.append(("collation_from", qn, src))
            elif st[i].token_type == SQLGlotTokenType.L_PAREN:
                items, _ = _pg_paren_items(st, i)
                det = True
                for item in items:
                    key, val = _pg_option_value(item)
                    if key == "deterministic":
                        b = _pg_parse_bool(val[0].text) if val else True
                        det = True if b is None else b
                if not det:
                    for n in _names(qn):
                        colls.add(n)
        elif kind == "DOMAIN":
            qn, i = _pg_qualified_name_at(st, i)
            if qn is None:
                continue
            if i < len(st) and st[i].text.upper() == "AS":
                i += 1
            end = i
            stop = {"DEFAULT", "CONSTRAINT", "NOT", "NULL", "CHECK"}
            while end < len(st) and st[end].text.upper() not in stop:
                end += 1
            parsed.append(("domain", qn, st[i:end]))
        elif kind == "TYPE":
            qn, i = _pg_qualified_name_at(st, i)
            if qn is None or i >= len(st) or st[i].text.upper() != "AS":
                continue
            i += 1
            if i < len(st) and st[i].text.upper() == "RANGE":
                items, _ = _pg_paren_items(st, i + 1)
                opts = {key: val for key, val in (_pg_option_value(it) for it in items)}
                parsed.append(("range", qn, opts))
            elif i < len(st) and st[i].token_type == SQLGlotTokenType.L_PAREN:
                items, _ = _pg_paren_items(st, i)
                parsed.append(("composite", qn, [it[1:] for it in items if len(it) >= 2]))

    # Fixed point: domains, composites and ranges may nest one another, and a
    # collation may be copied FROM another one.
    changed = True
    while changed:
        changed = False
        for kind, qn, payload in parsed:
            target = colls if kind == "collation_from" else types
            if _in(qn, target):
                continue
            if kind == "collation_from":
                nd = _in(payload, colls)
            elif kind == "domain":
                nd = _type_is_nondet(payload)
            elif kind == "composite":
                nd = any(_type_is_nondet(attr) for attr in payload)
            else:
                coll_v = payload.get("collation")
                if coll_v:
                    coll_qn, _ = _pg_qualified_name_at(coll_v, 0)
                    nd = _in(coll_qn, colls)
                else:
                    nd = _type_is_nondet(payload.get("subtype") or [])
            if not nd:
                continue
            for n in _names(qn):
                target.add(n)
            if kind == "range":
                mr_v = payload.get("multirange_type_name")
                mr_qn: Optional[PgQualifiedName] = None
                if mr_v:
                    mr_qn, _ = _pg_qualified_name_at(mr_v, 0)
                    if mr_qn is not None and mr_qn[0] is None:
                        mr_qn = (qn[0], mr_qn[1])
                else:
                    base = qn[1]
                    mr_qn = (qn[0], base.replace("range", "multirange", 1) if "range" in base else f"{base}_multirange")
                if mr_qn is not None:
                    for n in _names(mr_qn):
                        types.add(n)
            changed = True
    return frozenset(colls), frozenset(types)


def _sanitize_ident(raw: str) -> str:
    """A fragment of a GENERATED object or helper-column name (``__mv_cnt_<this>_1``).

    Generated names are created and referenced unquoted in most places and
    PostgreSQL folds those to lower case, while the emitters quote every name
    that contains an ASCII capital. A capital in a generated name would
    therefore be created as one column and referenced as another, so the
    fragment is lower-cased here and no generated name ever contains one."""
    cleaned = "".join(c if (c.isalnum() or c == "_") else "_" for c in raw.strip())
    return ascii_fold(cleaned.strip("_")) or "col"


def _split_top_level(
    text: str,
    sep: str = ",",
    dialect: Dialect = Dialect.SQLITE,
) -> List[str]:
    """Splits a SQL fragment at top-level separators outside parentheses and literals via `sqlglot.tokenize`.

    Only a script (``;``) holds statements, whose leading command keywords the tokenizer must see; a list of
    expressions or a dotted name is read without them, so that an item that starts with a word like ``call``
    or ``start`` is not taken for a command that swallows the rest of the list."""
    if not text:
        return []
    toks = _tokenize_sql(text, read=_sqlglot_dialect(dialect), commands=sep == ";")
    if not toks:
        return [text.strip()] if text.strip() else []
    parts: List[str] = []
    depth = 0
    bracket_depth = 0
    start = 0
    for tk in toks:
        if tk.token_type == SQLGlotTokenType.L_PAREN:
            depth += 1
        elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
            depth -= 1
        elif tk.token_type == SQLGlotTokenType.L_BRACKET:
            bracket_depth += 1
        elif tk.token_type == SQLGlotTokenType.R_BRACKET and bracket_depth > 0:
            bracket_depth -= 1
        elif depth == 0 and bracket_depth == 0:
            is_match = False
            if sep == "," and tk.token_type == SQLGlotTokenType.COMMA:
                is_match = True
            elif sep == ";" and tk.token_type == SQLGlotTokenType.SEMICOLON:
                is_match = True
            elif sep == "." and tk.token_type == SQLGlotTokenType.DOT:
                is_match = True
            elif tk.text == sep:
                is_match = True
            if is_match:
                part = text[start:tk.start].strip()
                if part or sep == ";":
                    parts.append(part)
                start = tk.end + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _find_top_level_token(
    sql: str,
    target_types: Sequence[SQLGlotTokenType],
    dialect: Dialect = Dialect.SQLITE,
) -> Optional[Any]:
    """Finds the first top-level (depth == 0) `sqlglot` token matching `target_types`.
    The ``FROM`` of ``IS [NOT] DISTINCT FROM`` opens no clause and never matches."""
    toks = _tokenize_sql(sql, read=_sqlglot_dialect(dialect))
    depth = 0
    bracket_depth = 0
    target_set = set(target_types)
    for i, tk in enumerate(toks):
        if tk.token_type == SQLGlotTokenType.FROM and i and toks[i - 1].token_type == SQLGlotTokenType.DISTINCT:
            continue
        if tk.token_type == SQLGlotTokenType.L_PAREN:
            depth += 1
        elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
            depth -= 1
        elif tk.token_type == SQLGlotTokenType.L_BRACKET:
            bracket_depth += 1
        elif tk.token_type == SQLGlotTokenType.R_BRACKET and bracket_depth > 0:
            bracket_depth -= 1
        elif depth == 0 and bracket_depth == 0 and tk.token_type in target_set:
            return tk
    return None


def _extract_set_op_branches_from_ast(
    query_ast: sqlglot_exp.Expr,
    raw_sql: Optional[str] = None,
    dialect: Dialect = Dialect.SQLITE,
) -> Tuple[List[str], List[str]]:
    """
    Traverses a `sqlglot.exp.SetOperation` AST (`Union`, `Intersect`, `Except`) in order,
    returning `(operators, branch_sqls)`. When `raw_sql` is provided, slices the verbatim
    branch substrings using `sqlglot.tokenize` so original function names and syntax are preserved.
    """
    sg_d = _sqlglot_dialect(dialect)
    if raw_sql:
        s = raw_sql.strip()
        toks = _tokenize_sql(s, read=sg_d)
        if toks:
            ops_t: List[str] = []
            branches_t: List[str] = []
            depth = 0
            last_start = 0
            i = 0
            n = len(toks)
            while i < n:
                tk = toks[i]
                if tk.token_type == SQLGlotTokenType.L_PAREN:
                    depth += 1
                elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                    depth -= 1
                elif depth == 0:
                    w = tk.text.upper()
                    if w in ("UNION", "INTERSECT", "EXCEPT"):
                        branches_t.append(s[last_start : tk.start].strip())
                        if w == "UNION" and i + 1 < n and toks[i + 1].token_type == SQLGlotTokenType.ALL:
                            ops_t.append("UNION ALL")
                            last_start = toks[i + 1].end + 1
                            i += 2
                            continue
                        ops_t.append(w)
                        last_start = tk.end + 1
                i += 1
            if ops_t:
                branches_t.append(s[last_start:].strip())
                return ops_t, branches_t

    ops: List[str] = []
    branches: List[str] = []

    def _walk(node: sqlglot_exp.Expr) -> None:
        if isinstance(node, sqlglot_exp.SetOperation):
            _walk(node.this)
            if isinstance(node, sqlglot_exp.Union):
                is_dist = node.args.get("distinct", True)
                ops.append("UNION" if is_dist else "UNION ALL")
            elif isinstance(node, sqlglot_exp.Intersect):
                ops.append("INTERSECT")
            elif isinstance(node, sqlglot_exp.Except):
                ops.append("EXCEPT")
            else:
                ops.append(node.key.upper())
            _walk(node.expression)
        else:
            branches.append(node.sql(sg_d))

    _walk(query_ast)
    return ops, branches


def _set_operation_arm_tree(query_ast: sqlglot_exp.Expr) -> Tuple[List[sqlglot_exp.Expr], Any]:
    """Return ``(leaves, tree)`` for a (possibly nested / parenthesised) set operation.

    ``leaves`` are the non-set-operation arms in source order (parentheses and
    subquery wrappers removed); ``tree`` mirrors the parse tree with leaf indices
    at the leaves and ``(left, right)`` tuples at set-operation nodes, i.e. exactly
    the pairwise structure PostgreSQL resolves column types over (``a UNION b UNION c``
    is ``((a, b), c)``, ``a UNION (b UNION c)`` is ``(a, (b, c))``, and
    ``a UNION b INTERSECT c`` is ``(a, (b, c))`` by operator precedence).
    """
    leaves: List[sqlglot_exp.Expr] = []

    def _walk(node: Any) -> Any:
        while isinstance(node, (sqlglot_exp.Paren, sqlglot_exp.Subquery)) and node.this is not None:
            node = node.this
        if isinstance(node, sqlglot_exp.SetOperation):
            left = _walk(node.this)
            right = _walk(node.expression)
            return (left, right)
        leaves.append(node)
        return len(leaves) - 1

    return leaves, _walk(query_ast)


def _has_subquery_ast(
    expr_or_sql: Optional[str | sqlglot_exp.Expr],
    dialect: Dialect = Dialect.SQLITE,
) -> bool:
    """Returns True if the SQL expression or AST contains a `SELECT` or `EXISTS` subquery."""
    if not expr_or_sql:
        return False
    node = parse_sql_ast(expr_or_sql, dialect=dialect) if isinstance(expr_or_sql, str) else expr_or_sql
    return bool(node.find(sqlglot_exp.Subquery, sqlglot_exp.Select, sqlglot_exp.Exists))


def _is_simple_column_expr(
    expr_sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> bool:
    """Returns True if `expr_sql` parses as a single `sqlglot.exp.Column` (`col` or `tbl.col`)."""
    s = expr_sql.strip()
    if not s:
        return False
    try:
        node = parse_sql_ast(s, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    return isinstance(node, sqlglot_exp.Column) and isinstance(node.this, sqlglot_exp.Identifier)


def _sqlite_type_affinity(declared_type: str) -> str:
    """SQLite column affinity of a declared type (datatype3.html section 3.1).

    The rules apply in order: "INT" -> INTEGER; "CHAR", "CLOB" or "TEXT" ->
    TEXT; "BLOB", "ANY" (STRICT table), or no type -> BLOB; "REAL", "FLOA" or
    "DOUB" -> REAL; otherwise NUMERIC. For example "POINT REAL" has INTEGER
    affinity ("INT" in "POINT"), and "FLOATING POINT" has INTEGER affinity too.
    """
    t = (declared_type or "").upper()
    if "INT" in t:
        return "INTEGER"
    if "CHAR" in t or "CLOB" in t or "TEXT" in t:
        return "TEXT"
    if "BLOB" in t or not t.strip() or t.strip() == "ANY":
        return "BLOB"
    if "REAL" in t or "FLOA" in t or "DOUB" in t:
        return "REAL"
    return "NUMERIC"


def _extract_declared_types_and_sanitized_ddl(
    stmt_sql: str,
    dialect: Dialect = Dialect.SQLITE,
    *,
    sanitize_all: bool = True,
) -> Tuple[Dict[str, str], str]:
    """Extract declared column types and optionally sanitize them for sqlglot.

    SQLite accepts arbitrary multi-word type names, while MySQL's grammar has
    type modifiers (notably FLOAT UNSIGNED) that sqlglot does not accept in
    every supported release. The returned mapping preserves each declaration;
    sanitize_all replaces type spans with BLOB for the SQLite fallback, while
    the MySQL fallback removes only FLOAT/REAL's unsupported UNSIGNED modifier.
    """
    read_dialect = _sqlglot_dialect(dialect)
    toks = _tokenize_sql(stmt_sql, read=read_dialect)
    depth = 0
    lp_idx: Optional[int] = None
    rp_idx: Optional[int] = None
    for idx, tk in enumerate(toks):
        if tk.token_type == SQLGlotTokenType.L_PAREN:
            if depth == 0:
                lp_idx = idx
            depth += 1
        elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
            depth -= 1
            if depth == 0:
                rp_idx = idx
                break
    if lp_idx is None or rp_idx is None or rp_idx <= lp_idx + 1:
        return {}, stmt_sql
    constraint_starts = {
        "PRIMARY", "NOT", "NULL", "UNIQUE", "CHECK", "DEFAULT",
        "COLLATE", "REFERENCES", "GENERATED", "AS", "CONSTRAINT",
    }
    table_constraint_starts = {"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN"}
    if dialect == Dialect.MYSQL:
        constraint_starts.update({
            "AUTO_INCREMENT", "COMMENT", "COLUMN_FORMAT", "STORAGE", "SRID",
            "VISIBLE", "INVISIBLE", "ENGINE_ATTRIBUTE", "SECONDARY_ENGINE_ATTRIBUTE",
            "ON", "CHARSET",
        })
        table_constraint_starts.update({"KEY", "INDEX", "FULLTEXT", "SPATIAL"})
    raw_types: Dict[str, str] = {}
    type_spans: List[Tuple[int, int, List[Any]]] = []
    items: List[List[Any]] = []
    cur: List[Any] = []
    inner_depth = 0
    for tk in toks[lp_idx + 1 : rp_idx]:
        if tk.token_type == SQLGlotTokenType.L_PAREN:
            inner_depth += 1
        elif tk.token_type == SQLGlotTokenType.R_PAREN and inner_depth > 0:
            inner_depth -= 1
        elif inner_depth == 0 and tk.token_type == SQLGlotTokenType.COMMA:
            if cur:
                items.append(cur)
                cur = []
            continue
        cur.append(tk)
    if cur:
        items.append(cur)
    for item_toks in items:
        if not item_toks:
            continue
        first_tok = item_toks[0]
        first_up = first_tok.text.upper()
        if first_tok.token_type != SQLGlotTokenType.IDENTIFIER and first_up in table_constraint_starts:
            continue
        col_low = _unquote_ident(first_tok.text).lower()
        t_toks: List[Any] = []
        idx_t = 1
        n_item = len(item_toks)
        while idx_t < n_item:
            tk = item_toks[idx_t]
            if tk.token_type == SQLGlotTokenType.L_PAREN:
                # Include the complete type parameter list, then any MySQL
                # numeric modifiers that legally follow it (for example FLOAT(24) UNSIGNED).
                if not t_toks:
                    break
                p_depth = 0
                while idx_t < n_item:
                    ptk = item_toks[idx_t]
                    t_toks.append(ptk)
                    if ptk.token_type == SQLGlotTokenType.L_PAREN:
                        p_depth += 1
                    elif ptk.token_type == SQLGlotTokenType.R_PAREN:
                        p_depth -= 1
                        if p_depth == 0:
                            idx_t += 1
                            break
                    idx_t += 1
                if dialect == Dialect.MYSQL:
                    while (
                        idx_t < n_item
                        and item_toks[idx_t].text.upper() in ("UNSIGNED", "SIGNED", "ZEROFILL")
                    ):
                        t_toks.append(item_toks[idx_t])
                        idx_t += 1
                break
            if (
                dialect == Dialect.MYSQL
                and tk.text.upper() == "CHARACTER"
                and idx_t + 1 < n_item
                and item_toks[idx_t + 1].text.upper() != "VARYING"
            ):
                break
            if (
                tk.token_type != SQLGlotTokenType.IDENTIFIER
                and tk.text.upper().split()[0] in constraint_starts
            ):
                break
            t_toks.append(tk)
            idx_t += 1
        if t_toks:
            span_start = t_toks[0].start
            span_end = t_toks[-1].end + 1
            raw_types[col_low] = _collapse_declared_type_whitespace(
                stmt_sql[span_start:span_end], dialect
            )
            type_spans.append((span_start, span_end, t_toks))
        else:
            raw_types[col_low] = ""

    if not type_spans:
        return raw_types, stmt_sql
    out_parts: List[str] = []
    cursor = 0
    for s_start, s_end, span_toks in sorted(type_spans, key=lambda span: (span[0], span[1])):
        if s_start >= cursor:
            out_parts.append(stmt_sql[cursor:s_start])
            unsigned_cut = (
                _float_unsigned_modifier_cut(span_toks, ("FLOAT", "REAL"))
                if dialect == Dialect.MYSQL
                else None
            )
            if sanitize_all:
                replacement = "BLOB"
            elif unsigned_cut is not None:
                replacement = stmt_sql[s_start : unsigned_cut[0]] + stmt_sql[unsigned_cut[1] : s_end]
            else:
                replacement = stmt_sql[s_start:s_end]
            out_parts.append(replacement)
            cursor = s_end
    out_parts.append(stmt_sql[cursor:])
    return raw_types, "".join(out_parts)


def _mysql_default_mode_declared_type(raw_decl: str) -> str:
    """Normalize MySQL REAL to its default DOUBLE alias.

    The static DDL parser has no session sql_mode input; REAL_AS_FLOAT is
    therefore outside this parser's model and callers using that non-default
    mode must declare FLOAT explicitly or use live schema introspection.
    """
    normalized = _collapse_declared_type_whitespace(raw_decl, Dialect.MYSQL)
    head = _declared_type_head_token(normalized, "REAL", Dialect.MYSQL)
    if head is None:
        return normalized
    return "DOUBLE" + normalized[head.end + 1 :]


def _collapse_declared_type_whitespace(type_text: str, dialect: Dialect) -> str:
    """Trim a declared type and collapse each whitespace run between its tokens to one space.

    String literals and quoted identifiers inside the type (`ENUM('a  b')`)
    keep their text; a comment between tokens counts as whitespace.
    """
    try:
        toks = tokenize_sql(type_text, dialect)
    except sqlglot.errors.SqlglotError:
        return type_text.strip()
    parts: List[str] = []
    for tok in toks:
        if tok.kind == SQLTokenType.WHITESPACE:
            if parts and parts[-1] != " ":
                parts.append(" ")
        else:
            parts.append(tok.text)
    if parts and parts[-1] == " ":
        parts.pop()
    return "".join(parts)


def _declared_type_head_token(type_text: str, keyword: str, dialect: Dialect) -> Optional[Any]:
    """The first token of `type_text` when it is the bare type keyword `keyword`
    followed by whitespace, `(` or nothing; None otherwise."""
    try:
        toks = _tokenize_sql(type_text, read=_sqlglot_dialect(dialect))
    except sqlglot.errors.SqlglotError:
        return None
    if (
        not toks
        or toks[0].start != 0
        or toks[0].token_type == SQLGlotTokenType.IDENTIFIER
        or toks[0].end != len(keyword) - 1
        or toks[0].text.upper() != keyword
    ):
        return None
    if (
        len(toks) > 1
        and toks[1].start == toks[0].end + 1
        and toks[1].token_type != SQLGlotTokenType.L_PAREN
    ):
        return None
    return toks[0]


def _float_unsigned_modifier_cut(toks: Sequence[Any], heads: Tuple[str, ...]) -> Optional[Tuple[int, int]]:
    """For MySQL type tokens `<head> [(...)] UNSIGNED ...` (head in `heads`), the
    half-open source range of the whitespace and `UNSIGNED` modifier; None otherwise."""
    if not toks or toks[0].token_type == SQLGlotTokenType.IDENTIFIER or toks[0].text.upper() not in heads:
        return None
    prev = toks[0]
    idx = 1
    if idx < len(toks) and toks[idx].token_type == SQLGlotTokenType.L_PAREN:
        while idx < len(toks) and toks[idx].token_type != SQLGlotTokenType.R_PAREN:
            idx += 1
        if idx >= len(toks):
            return None
        prev = toks[idx]
        idx += 1
    if idx >= len(toks):
        return None
    modifier = toks[idx]
    if (
        modifier.token_type == SQLGlotTokenType.IDENTIFIER
        or modifier.text.upper() != "UNSIGNED"
        or modifier.start <= prev.end + 1
    ):
        return None
    return prev.end + 1, modifier.end + 1


def parse_table_index_def(
    index_sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> Optional[TableIndexDef]:
    """Parse a single `CREATE [UNIQUE] INDEX` SQL statement into a `TableIndexDef`."""
    eff_dialect = dialect if dialect is not None else Dialect.SQLITE
    sg_d = _sqlglot_dialect(eff_dialect)
    try:
        stmt_ast = parse_sql_ast(index_sql, dialect=eff_dialect, allow_command=True)
    except sqlglot.errors.SqlglotError:
        return None
    if not isinstance(stmt_ast, sqlglot_exp.Create) or (stmt_ast.kind or "").upper() != "INDEX":
        return None
    idx_node = stmt_ast.this
    if not isinstance(idx_node, sqlglot_exp.Index):
        return None
    tbl_expr = idx_node.args.get("table")
    idx_tbl = tbl_expr.name if isinstance(tbl_expr, sqlglot_exp.Table) else ""
    idx_name = idx_node.name or ""
    params = idx_node.args.get("params")
    col_exprs = (
        list(params.args.get("columns") or params.expressions or ())
        if params is not None
        else list(idx_node.expressions or ())
    )
    cols_out: List[str] = []
    for c in col_exprs:
        inner = c.this if isinstance(c, sqlglot_exp.Ordered) else c
        if isinstance(inner, (sqlglot_exp.Identifier, sqlglot_exp.Column)) and inner.name:
            cols_out.append(inner.name)
        elif (
            eff_dialect == Dialect.MYSQL
            and isinstance(inner, sqlglot_exp.Anonymous)
            and len(inner.expressions) == 1
            and isinstance(inner.expressions[0], sqlglot_exp.Literal)
            and not inner.expressions[0].is_string
            and str(inner.expressions[0].this).isdigit()
            and inner.name
        ):
            # MySQL/MariaDB index prefix length syntax: `CREATE UNIQUE INDEX ... ON t (u(5))`
            cols_out.append(inner.name)
        elif inner is not None:
            cols_out.append(inner.sql(dialect=sg_d))
    where_n = params.args.get("where") if params is not None else None
    where_s = (
        where_n.this.sql(dialect=sg_d)
        if isinstance(where_n, sqlglot_exp.Where) and where_n.this is not None
        else None
    )
    if not idx_tbl or not cols_out:
        return None
    return TableIndexDef(
        name=idx_name or f"idx_{idx_tbl}_{'_'.join(cols_out)}",
        table_name=idx_tbl,
        columns=tuple(cols_out),
        unique=bool(stmt_ast.args.get("unique")),
        where_clause=where_s,
    )


def _is_keyword_token(tok: Any, word: str) -> bool:
    """True when `tok` is the bare (unquoted, non-literal) word `word`, case-insensitively."""
    return (
        tok.token_type != SQLGlotTokenType.IDENTIFIER
        and _is_word_or_ident_token(tok)
        and tok.text.upper() == word
    )


def _pg_bit_varying_as_varbit(stmt_sql: str) -> Optional[str]:
    """`stmt_sql` with each `BIT VARYING` type spelled `VARBIT` (which sqlglot
    parses), or None when it has no `BIT VARYING`."""
    try:
        toks = _tokenize_sql(stmt_sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return None
    out: List[str] = []
    cursor = 0
    for k in range(len(toks) - 1):
        if _is_keyword_token(toks[k], "BIT") and _is_keyword_token(toks[k + 1], "VARYING"):
            out.append(stmt_sql[cursor : toks[k].start])
            out.append("VARBIT")
            cursor = toks[k + 1].end + 1
    if not out:
        return None
    out.append(stmt_sql[cursor:])
    return "".join(out)


def _normalize_pg_virtual_generated_ddl(raw_stmt: str) -> Tuple[str, Set[str]]:
    """Rewrite PostgreSQL 18 ``GENERATED ALWAYS AS (<expr>) [VIRTUAL]`` column
    clauses to ``STORED`` for sqlglot parsing while returning the lowercased
    names of columns that are ``VIRTUAL`` (explicitly or by PG 18 default).

    Works on sqlglot PostgreSQL tokens of the statement's first top-level
    parenthesised list: each column definition is the tokens between top-level
    commas, and edits are spliced at token offsets (the rest of the statement is
    returned verbatim).
    """
    try:
        toks = _tokenize_sql(raw_stmt, read="postgres")
    except sqlglot.errors.SqlglotError:
        return raw_stmt, set()
    lp = next((i for i, tk in enumerate(toks) if tk.token_type == SQLGlotTokenType.L_PAREN), None)
    if lp is None:
        return raw_stmt, set()
    items: List[List[int]] = [[]]
    depth = 0
    rp: Optional[int] = None
    for i in range(lp + 1, len(toks)):
        tt = toks[i].token_type
        if tt in (SQLGlotTokenType.L_PAREN, SQLGlotTokenType.L_BRACKET):
            depth += 1
        elif tt in (SQLGlotTokenType.R_PAREN, SQLGlotTokenType.R_BRACKET):
            if depth == 0 and tt == SQLGlotTokenType.R_PAREN:
                rp = i
                break
            depth = max(depth - 1, 0)
        elif depth == 0 and tt == SQLGlotTokenType.COMMA:
            items.append([])
            continue
        items[-1].append(i)
    if rp is None:
        return raw_stmt, set()
    virtual_cols: Set[str] = set()
    # (start, end, replacement) half-open source edits, in source order.
    edits: List[Tuple[int, int, str]] = []
    for item in items:
        gen_at = next(
            (
                k
                for k in range(len(item) - 3)
                if _is_keyword_token(toks[item[k]], "GENERATED")
                and _is_keyword_token(toks[item[k + 1]], "ALWAYS")
                and _is_keyword_token(toks[item[k + 2]], "AS")
                and toks[item[k + 3]].token_type == SQLGlotTokenType.L_PAREN
            ),
            None,
        )
        if gen_at is None:
            continue
        close_at: Optional[int] = None
        expr_depth = 0
        for k in range(gen_at + 3, len(item)):
            tt = toks[item[k]].token_type
            if tt == SQLGlotTokenType.L_PAREN:
                expr_depth += 1
            elif tt == SQLGlotTokenType.R_PAREN:
                expr_depth -= 1
                if expr_depth == 0:
                    close_at = k
                    break
        if close_at is None:
            continue
        after = toks[item[close_at + 1]] if close_at + 1 < len(item) else None
        if after is not None and _is_keyword_token(after, "STORED"):
            continue
        name_tok = toks[item[0]]
        if _is_word_or_ident_token(name_tok):
            virtual_cols.add(name_tok.text.lower())
        if after is not None and _is_keyword_token(after, "VIRTUAL"):
            edits.append((after.start, after.end + 1, "STORED"))
        else:
            close_end = toks[item[close_at]].end + 1
            edits.append((close_end, close_end, " STORED"))
    if not edits:
        return raw_stmt, virtual_cols
    out: List[str] = []
    cursor = 0
    for e_start, e_end, text in edits:
        out.append(raw_stmt[cursor:e_start])
        out.append(text)
        cursor = e_end
    out.append(raw_stmt[cursor:])
    return "".join(out), virtual_cols


_SQLITE_CONFLICT_RESOLUTIONS = frozenset({"ROLLBACK", "ABORT", "FAIL", "IGNORE", "REPLACE"})


def _sqlite_bare_word(sql: str, tok: Any) -> str:
    """The upper-cased source text of ``tok`` when it is an unquoted word,
    else ``""`` (a quoted identifier or a string literal spans its quotes, so
    its source text differs from its token text)."""
    src = sql[tok.start : tok.end + 1]
    return src.upper() if src == tok.text and src.replace("_", "").isalnum() else ""


def _sqlite_constraint_clause_spans(sql: str) -> Tuple[List[Tuple[int, int]], bool]:
    """Source spans ``(start, end_exclusive)`` of the SQLite constraint
    clauses ``[NOT] DEFERRABLE [INITIALLY DEFERRED|IMMEDIATE]`` and ``ON
    CONFLICT <resolution>`` in ``sql``, and whether an ``ON CONFLICT REPLACE``
    clause is present. Found on the sqlglot token stream: quoted identifiers
    and string literals that spell the same words are never matched."""
    toks = _tokenize_sql(sql, read="sqlite")
    words = [_sqlite_bare_word(sql, t) for t in toks]
    spans: List[Tuple[int, int]] = []
    has_replace = False
    i = 0
    n = len(toks)
    while i < n:
        w = words[i]
        if w == "ON" and i + 2 < n and words[i + 1] == "CONFLICT" and words[i + 2] in _SQLITE_CONFLICT_RESOLUTIONS:
            has_replace = has_replace or words[i + 2] == "REPLACE"
            spans.append((toks[i].start, toks[i + 2].end + 1))
            i += 3
            continue
        if w == "DEFERRABLE" or (w == "NOT" and i + 1 < n and words[i + 1] == "DEFERRABLE"):
            j = i + 1 if w == "DEFERRABLE" else i + 2
            if j + 1 < n and words[j] == "INITIALLY" and words[j + 1] in ("DEFERRED", "IMMEDIATE"):
                j += 2
            spans.append((toks[i].start, toks[j - 1].end + 1))
            i = j
            continue
        i += 1
    return spans, has_replace


def _strip_sqlite_constraint_clauses(sql: str) -> str:
    """``sql`` without the SQLite constraint clauses that sqlglot's SQLite
    parser rejects (see ``_sqlite_constraint_clause_spans``); every other
    character, including quoted identifiers and literals, is kept verbatim."""
    spans, _ = _sqlite_constraint_clause_spans(sql)
    out: List[str] = []
    pos = 0
    for start, end in spans:
        out.append(sql[pos:start])
        out.append(" ")
        pos = end
    out.append(sql[pos:])
    return "".join(out)


def parse_table_schema(
    schema_sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> Dict[str, TableSchema]:
    """Parses CREATE TABLE and CREATE [UNIQUE] INDEX statements into TableSchema objects via `sqlglot.parse`."""
    eff_dialect = dialect if dialect is not None else Dialect.SQLITE
    clean = _strip_sql_comments(schema_sql, dialect=eff_dialect)
    sg_d = _sqlglot_dialect(eff_dialect)
    schemas: Dict[str, TableSchema] = {}
    pending_indexes: Dict[str, List[TableIndexDef]] = {}
    fk_tables: Set[str] = set()
    for raw_stmt in _split_top_level(clean, ";", dialect=eff_dialect):
        raw_stmt_s = raw_stmt.strip()
        if not raw_stmt_s:
            continue
        if eff_dialect == Dialect.POSTGRES:
            raw_stmt_s = fold_postgres_unquoted_identifiers(raw_stmt_s)
        _refuse_unreadable_unicode_identifiers(raw_stmt_s, eff_dialect)
        parsed_idx = parse_table_index_def(raw_stmt_s, dialect=eff_dialect)
        if parsed_idx is not None:
            if not parsed_idx.table_name.startswith(("__matview_", "__mv_")):
                pending_indexes.setdefault(parsed_idx.table_name.lower(), []).append(parsed_idx)
            continue
        raw_col_types: Dict[str, str] = {}
        used_sqlite_type_fallback = False
        virtual_cols_lower: Set[str] = set()
        parse_input_s = raw_stmt_s
        try:
            stmt_toks = _tokenize_sql(raw_stmt_s, read=sg_d)
        except sqlglot.errors.SqlglotError:
            continue
        if eff_dialect == Dialect.POSTGRES:
            parse_input_s, virtual_cols_lower = _normalize_pg_virtual_generated_ddl(raw_stmt_s)
        head_at = 2 if len(stmt_toks) > 1 and stmt_toks[1].token_type == SQLGlotTokenType.TEMPORARY else 1
        is_create_table = (
            len(stmt_toks) > head_at
            and _is_keyword_token(stmt_toks[0], "CREATE")
            and _is_keyword_token(stmt_toks[head_at], "TABLE")
        )
        mysql_compatible_sql: Optional[str] = None
        if (
            eff_dialect == Dialect.MYSQL
            and is_create_table
            and any(_is_keyword_token(tk, "REAL") or _is_keyword_token(tk, "FLOAT") for tk in stmt_toks)
        ):
            raw_col_types, mysql_compatible_sql = _extract_declared_types_and_sanitized_ddl(
                raw_stmt_s,
                dialect=eff_dialect,
                sanitize_all=False,
            )
        try:
            stmt_ast = parse_sql_ast(parse_input_s, dialect=eff_dialect, allow_command=True)
        except sqlglot.errors.SqlglotError:
            pg_norm_sql = (
                _pg_bit_varying_as_varbit(parse_input_s) if eff_dialect == Dialect.POSTGRES else None
            )
            if pg_norm_sql is not None:
                try:
                    stmt_ast = parse_sql_ast(pg_norm_sql, dialect=eff_dialect)
                except sqlglot.errors.SqlglotError:
                    continue
            elif eff_dialect == Dialect.SQLITE and is_create_table:
                raw_col_types, sanitized_sql = _extract_declared_types_and_sanitized_ddl(
                    raw_stmt_s,
                    dialect=eff_dialect,
                )
                try:
                    stmt_ast = parse_sql_ast(sanitized_sql, dialect=eff_dialect)
                    used_sqlite_type_fallback = True
                except sqlglot.errors.SqlglotError:
                    # SQLite accepts constraint clauses such as NOT DEFERRABLE
                    # [INITIALLY IMMEDIATE|DEFERRED] and inline ON CONFLICT
                    # clauses that sqlglot's SQLite parser rejects.
                    sq_relax_sql = _strip_sqlite_constraint_clauses(sanitized_sql)
                    try:
                        stmt_ast = parse_sql_ast(sq_relax_sql, dialect=eff_dialect)
                        used_sqlite_type_fallback = True
                    except sqlglot.errors.SqlglotError:
                        continue
            elif eff_dialect == Dialect.MYSQL and mysql_compatible_sql is not None:
                try:
                    stmt_ast = parse_sql_ast(mysql_compatible_sql, dialect=eff_dialect)
                except sqlglot.errors.SqlglotError:
                    continue
            else:
                continue
        if not isinstance(stmt_ast, sqlglot_exp.Create) or (stmt_ast.kind or "").upper() != "TABLE":
            continue
        if eff_dialect == Dialect.SQLITE and not raw_col_types:
            raw_col_types, _ = _extract_declared_types_and_sanitized_ddl(
                raw_stmt_s,
                dialect=eff_dialect,
            )
        schema_node = stmt_ast.this
        if not isinstance(schema_node, sqlglot_exp.Schema) or not isinstance(schema_node.this, sqlglot_exp.Table):
            continue
        table_name = schema_node.this.name
        if not table_name or table_name.startswith(("__matview_", "__mv_")):
            continue
        cols: Dict[str, ColumnDef] = {}
        table_pk_cols_order: List[str] = []
        table_pk_cols: Set[str] = set()
        inline_indexes: List[TableIndexDef] = []
        fk_cascades: List[str] = []
        fk_edges_map: Dict[str, Set[str]] = {}
        # Read from the original statement's tokens: the sqlglot fallback parse
        # above may have dropped the ON CONFLICT clauses.
        has_on_conflict_replace = (
            eff_dialect == Dialect.SQLITE and _sqlite_constraint_clause_spans(raw_stmt_s)[1]
        )

        st_sql = stmt_ast.sql(sg_d)
        st_toks = _tokenize_sql(st_sql, read=sg_d)
        for k_i in range(len(st_toks)):
            if (
                k_i + 2 < len(st_toks)
                and st_toks[k_i].token_type == SQLGlotTokenType.ON
                and st_toks[k_i + 1].text.upper() == "CONFLICT"
                and st_toks[k_i + 2].token_type == SQLGlotTokenType.REPLACE
            ):
                has_on_conflict_replace = True
            if (
                k_i + 2 < len(st_toks)
                and st_toks[k_i].token_type == SQLGlotTokenType.ON
                and st_toks[k_i + 1].token_type in (SQLGlotTokenType.DELETE, SQLGlotTokenType.UPDATE)
            ):
                ev_type = st_toks[k_i + 1].text.upper()
                act_w1 = st_toks[k_i + 2].text.upper()
                act_str = act_w1
                if act_w1 == "SET" and k_i + 3 < len(st_toks):
                    act_str = f"SET {st_toks[k_i + 3].text.upper()}"
                if act_str in ("CASCADE", "SET NULL", "SET DEFAULT"):
                    act_full = f"ON {ev_type} {act_str}"
                    if act_full not in fk_cascades:
                        fk_cascades.append(act_full)

        has_fk = False
        for _fk_node in stmt_ast.find_all(sqlglot_exp.ForeignKey):
            has_fk = True
            fk_tables.add(table_name.lower())
        for ref_node in stmt_ast.find_all(sqlglot_exp.Reference):
            has_fk = True
            fk_tables.add(table_name.lower())
            ref_target = ref_node.this
            if isinstance(ref_target, sqlglot_exp.Schema):
                ref_target = ref_target.this
            ref_target_low = ""
            if isinstance(ref_target, sqlglot_exp.Table) and ref_target.name:
                ref_target_low = ref_target.name.lower()
                fk_tables.add(ref_target_low)
            elif isinstance(ref_target, sqlglot_exp.Identifier) and ref_target.name:
                ref_target_low = ref_target.name.lower()
                fk_tables.add(ref_target_low)
            for opt in (ref_node.args.get("options") or []):
                opt_s = " ".join(str(opt).strip().upper().split())
                if opt_s in (
                    "ON DELETE CASCADE", "ON DELETE SET NULL", "ON DELETE SET DEFAULT",
                    "ON UPDATE CASCADE", "ON UPDATE SET NULL", "ON UPDATE SET DEFAULT",
                ):
                    if opt_s not in fk_cascades:
                        fk_cascades.append(opt_s)
                    if ref_target_low:
                        fk_edges_map.setdefault(ref_target_low, set()).add(opt_s)
        attributed_fk_actions = {act for acts in fk_edges_map.values() for act in acts}
        unattributed_fk_actions = set(fk_cascades) - attributed_fk_actions
        if unattributed_fk_actions:
            fk_edges_map.setdefault("", set()).update(unattributed_fk_actions)
        fk_cascade_edges = tuple(
            sorted((t, tuple(sorted(acts))) for t, acts in fk_edges_map.items())
        )

        for pk_node in schema_node.find_all(sqlglot_exp.PrimaryKey):
            for pk_id in pk_node.expressions:
                pk_name = pk_id.name or (pk_id.this.name if isinstance(pk_id.this, sqlglot_exp.Expr) else "")
                if pk_name and pk_name.lower() not in table_pk_cols:
                    table_pk_cols.add(pk_name.lower())
                    table_pk_cols_order.append(pk_name)

        for uq_node in schema_node.find_all(sqlglot_exp.UniqueColumnConstraint):
            # Table-level UNIQUE(col1, col2, ...) inside Schema.expressions or Constraint.expressions
            uq_parent = uq_node.parent
            if isinstance(uq_parent, sqlglot_exp.ColumnConstraint):
                continue
            uq_schema = getattr(uq_node, "this", None)
            uq_exprs = (
                list(uq_schema.expressions)
                if isinstance(uq_schema, sqlglot_exp.Schema)
                else list(uq_node.expressions or ())
            )
            uq_cols = tuple(
                c.name or (c.this.name if isinstance(c.this, sqlglot_exp.Expr) else "")
                for c in uq_exprs
            )
            uq_cols = tuple(c for c in uq_cols if c)
            if uq_cols:
                inline_indexes.append(
                    TableIndexDef(
                        name=f"uq_{table_name}_{'_'.join(uq_cols)}",
                        table_name=table_name,
                        columns=uq_cols,
                        unique=True,
                    )
                )

        for ix_node in schema_node.find_all(sqlglot_exp.IndexColumnConstraint):
            ix_kind = str(ix_node.args.get("kind") or "").strip().upper()
            if ix_kind in ("FULLTEXT", "SPATIAL"):
                continue
            if any(
                isinstance(opt, sqlglot_exp.IndexConstraintOption) and opt.args.get("visible") is False
                for opt in (ix_node.args.get("options") or ())
            ):
                continue
            ix_exprs = list(ix_node.expressions or ())
            ix_cols_list: List[str] = []
            valid_btree = True
            for c in ix_exprs:
                inner_c = c.this if isinstance(c, sqlglot_exp.Ordered) else c
                if isinstance(inner_c, sqlglot_exp.ColumnPrefix):
                    valid_btree = False
                    break
                if isinstance(inner_c, (sqlglot_exp.Column, sqlglot_exp.Identifier)) and inner_c.name:
                    ix_cols_list.append(inner_c.name)
                else:
                    valid_btree = False
                    break
            if valid_btree and ix_cols_list:
                ix_name = ix_node.name or f"idx_{table_name}_{'_'.join(ix_cols_list)}"
                inline_indexes.append(
                    TableIndexDef(
                        name=ix_name,
                        table_name=table_name,
                        columns=tuple(ix_cols_list),
                        unique=False,
                    )
                )

        without_rowid = False
        strict = False
        is_partitioned = any(
            tk.token_type == SQLGlotTokenType.PARTITION_BY
            or (
                _is_keyword_token(tk, "PARTITION")
                and k + 1 < len(stmt_toks)
                and _is_keyword_token(stmt_toks[k + 1], "BY")
            )
            for k, tk in enumerate(stmt_toks)
        )
        if eff_dialect == Dialect.SQLITE:
            # Table options follow the column list's closing parenthesis.
            last_rparen = max(
                (k for k, tk in enumerate(stmt_toks) if tk.token_type == SQLGlotTokenType.R_PAREN),
                default=len(stmt_toks),
            )
            tail_toks = stmt_toks[last_rparen + 1 :]
            without_rowid = any(
                _is_keyword_token(tk, "WITHOUT")
                and k + 1 < len(tail_toks)
                and _is_keyword_token(tail_toks[k + 1], "ROWID")
                for k, tk in enumerate(tail_toks)
            )
            strict = any(_is_keyword_token(tk, "STRICT") for tk in tail_toks)
        col_items: List[Tuple[str, str, bool, bool, bool]] = []
        generated_cols_lower: Set[str] = set()
        generation_exprs_lower: Dict[str, str] = {}
        declared_collations_lower: Dict[str, str] = {}
        all_pk_cols_lower: Set[str] = set(table_pk_cols)
        ordered_pk_cols: List[str] = list(table_pk_cols_order)
        for expr_item in schema_node.expressions:
            if eff_dialect == Dialect.SQLITE and isinstance(expr_item, sqlglot_exp.Identifier) and expr_item.name:
                # SQLite column without a declared type or constraints
                # ("CREATE TABLE t (id INTEGER PRIMARY KEY, x)"): sqlglot yields
                # a bare identifier. It is a real column with BLOB affinity
                # (values keep their storage class).
                col_items.append((expr_item.name, "BLOB", False, False, False))
                continue
            if isinstance(expr_item, sqlglot_exp.ColumnDef):
                col_name = expr_item.name
                if not col_name:
                    continue
                if eff_dialect == Dialect.SQLITE:
                    raw_decl = raw_col_types.get(col_name.lower(), "").strip()
                    parsed_dt = expr_item.kind.sql() if expr_item.kind is not None else ""
                    if used_sqlite_type_fallback:
                        data_type = raw_decl if raw_decl else "BLOB"
                    elif raw_decl and (
                        not parsed_dt
                        or _sqlite_type_affinity(raw_decl) != _sqlite_type_affinity(parsed_dt)
                    ):
                        # Preserve the raw SQLite declared type whenever sqlglot's
                        # canonicalization changes SQLite column affinity (e.g.
                        # BLOB -> VARBINARY (NUMERIC) or STRING -> TEXT (TEXT)).
                        data_type = raw_decl
                    elif parsed_dt:
                        data_type = parsed_dt
                    else:
                        # No declared type: BLOB affinity in SQLite. Declaring the
                        # derived backing columns TEXT would convert numbers to text.
                        data_type = "BLOB"
                elif eff_dialect == Dialect.MYSQL and raw_col_types.get(col_name.lower(), "").strip():
                    raw_decl = raw_col_types[col_name.lower()].strip()
                    if _declared_type_head_token(raw_decl, "REAL", eff_dialect) is not None:
                        data_type = _mysql_default_mode_declared_type(raw_decl)
                    elif _float_unsigned_modifier_cut(
                        _tokenize_sql(raw_decl, read=sg_d), ("FLOAT",)
                    ) is not None:
                        data_type = raw_decl
                    elif expr_item.kind is not None:
                        data_type = expr_item.kind.sql(sg_d)
                    else:
                        data_type = "TEXT"
                elif expr_item.kind is not None:
                    data_type = expr_item.kind.sql(sg_d)
                    if (
                        eff_dialect == Dialect.MYSQL
                        and not any(
                            _is_keyword_token(tk, "UNSIGNED") for tk in _tokenize_sql(data_type, read=sg_d)
                        )
                        and any(
                            isinstance(c.kind, sqlglot_exp.ZeroFillColumnConstraint)
                            for c in expr_item.constraints
                        )
                    ):
                        data_type = f"{data_type} UNSIGNED"
                    elif eff_dialect == Dialect.POSTGRES and not any(
                        tk.token_type == SQLGlotTokenType.COLLATE for tk in _tokenize_sql(data_type, read=sg_d)
                    ):
                        for c in expr_item.constraints:
                            if isinstance(c.kind, sqlglot_exp.CollateColumnConstraint):
                                coll_sql = c.kind.sql(sg_d).strip()
                                if coll_sql:
                                    data_type = f"{data_type} {coll_sql}"
                                break
                else:
                    data_type = "TEXT"
                is_pk = any(
                    isinstance(c.kind, sqlglot_exp.PrimaryKeyColumnConstraint)
                    for c in expr_item.constraints
                )
                pk_desc = any(
                    isinstance(c.kind, sqlglot_exp.PrimaryKeyColumnConstraint)
                    and bool(c.kind.args.get("desc"))
                    for c in expr_item.constraints
                )
                if any(
                    isinstance(c.kind, sqlglot_exp.UniqueColumnConstraint)
                    for c in expr_item.constraints
                ):
                    inline_indexes.append(
                        TableIndexDef(
                            name=f"uq_{table_name}_{col_name}",
                            table_name=table_name,
                            columns=(col_name,),
                            unique=True,
                        )
                    )
                explicit_not_null = any(
                    isinstance(c.kind, sqlglot_exp.NotNullColumnConstraint)
                    and not c.kind.args.get("allow_null")
                    for c in expr_item.constraints
                )
                for c in expr_item.constraints:
                    if isinstance(c.kind, sqlglot_exp.CollateColumnConstraint) and c.kind.this is not None:
                        declared_collations_lower[col_name.lower()] = (
                            c.kind.this.name if hasattr(c.kind.this, "name") and c.kind.this.name else c.kind.this.sql()
                        ).strip('"`\'').upper()
                    if isinstance(c.kind, sqlglot_exp.ComputedColumnConstraint):
                        generated_cols_lower.add(col_name.lower())
                        # MySQL/MariaDB: a generated column is VIRTUAL unless declared STORED/PERSISTENT.
                        if eff_dialect == Dialect.MYSQL and not c.kind.args.get("persisted"):
                            virtual_cols_lower.add(col_name.lower())
                        if c.kind.this is not None:
                            generation_exprs_lower[col_name.lower()] = c.kind.this.sql(dialect=sg_d)
                if is_pk and col_name.lower() not in all_pk_cols_lower:
                    all_pk_cols_lower.add(col_name.lower())
                    ordered_pk_cols.append(col_name)
                col_items.append((col_name, data_type, is_pk, explicit_not_null, pk_desc))

        single_pk = len(all_pk_cols_lower) == 1
        for col_name, data_type, is_pk, explicit_not_null, pk_desc in col_items:
            eff_pk = is_pk or (col_name.lower() in all_pk_cols_lower)
            is_rowid_alias = False
            if eff_dialect == Dialect.SQLITE:
                # On SQLite, only explicit NOT NULL, WITHOUT ROWID PKs, or a
                # single-column INTEGER PRIMARY KEY (not DESC, not WITHOUT ROWID)
                # disallow NULL and enforce 64-bit signed integer storage.
                raw_declared = _collapse_declared_type_whitespace(
                    raw_col_types.get(col_name.lower(), data_type), eff_dialect
                ).upper()
                is_rowid_alias = (
                    eff_pk
                    and single_pk
                    and not without_rowid
                    and not pk_desc
                    and raw_declared == "INTEGER"
                )
                not_null = explicit_not_null or (eff_pk and (without_rowid or is_rowid_alias))
            else:
                not_null = explicit_not_null or eff_pk
            cols[col_name] = ColumnDef(
                name=col_name,
                data_type=data_type,
                not_null=not_null,
                primary_key=eff_pk,
                generated=col_name.lower() in generated_cols_lower,
                generated_virtual=col_name.lower() in virtual_cols_lower,
                generation_expr=generation_exprs_lower.get(col_name.lower()),
                is_rowid_alias=is_rowid_alias,
                collation=declared_collations_lower.get(col_name.lower()),
            )

        schemas[table_name] = TableSchema(
            name=table_name,
            columns=cols,
            fk_cascade_actions=tuple(sorted(fk_cascades)),
            fk_cascade_edges=fk_cascade_edges,
            has_foreign_keys=has_fk or bool(fk_cascades),
            is_partitioned=is_partitioned,
            has_on_conflict_replace=has_on_conflict_replace,
            indexes=tuple(inline_indexes),
            pk_columns=tuple(ordered_pk_cols),
            without_rowid=without_rowid,
            strict=strict,
        )

    if pending_indexes:
        low_to_key = {k.lower(): k for k in schemas}
        for tbl_low, idx_list in pending_indexes.items():
            tbl_key = low_to_key.get(tbl_low)
            if tbl_key is None:
                continue
            existing = schemas[tbl_key]
            existing_names = {i.name.lower() for i in existing.indexes}
            merged = list(existing.indexes) + [
                idx for idx in idx_list if idx.name.lower() not in existing_names
            ]
            schemas[tbl_key] = TableSchema(
                name=existing.name,
                columns=existing.columns,
                fk_cascade_actions=existing.fk_cascade_actions,
                fk_cascade_edges=existing.fk_cascade_edges,
                has_foreign_keys=existing.has_foreign_keys,
                is_partitioned=existing.is_partitioned,
                has_on_conflict_replace=existing.has_on_conflict_replace,
                indexes=tuple(merged),
                pk_columns=existing.pk_columns,
                without_rowid=existing.without_rowid,
                strict=existing.strict,
            )
    if fk_tables:
        for tbl_key, existing in list(schemas.items()):
            if tbl_key.lower() in fk_tables and not existing.has_foreign_keys:
                schemas[tbl_key] = TableSchema(
                    name=existing.name,
                    columns=existing.columns,
                    fk_cascade_actions=existing.fk_cascade_actions,
                    fk_cascade_edges=existing.fk_cascade_edges,
                    has_foreign_keys=True,
                    is_partitioned=existing.is_partitioned,
                    has_on_conflict_replace=existing.has_on_conflict_replace,
                    indexes=existing.indexes,
                    pk_columns=existing.pk_columns,
                    without_rowid=existing.without_rowid,
                    strict=existing.strict,
                )
    return schemas



_FN_TO_AGG_ENUM: Dict[str, AggFunc] = {
    "SUM": AggFunc.SUM,
    "TOTAL": AggFunc.TOTAL,
    "AVG": AggFunc.AVG,
    "MIN": AggFunc.MIN,
    "MAX": AggFunc.MAX,
    "GROUP_CONCAT": AggFunc.GROUP_CONCAT,
    "STRING_AGG": AggFunc.STRING_AGG,
    "JSON_GROUP_ARRAY": AggFunc.JSON_GROUP_ARRAY,
    "JSON_GROUP_OBJECT": AggFunc.JSON_GROUP_OBJECT,
    "ARRAY_AGG": AggFunc.ARRAY_AGG,
    "VAR_POP": AggFunc.VAR_POP,
    "VAR_SAMP": AggFunc.VAR_SAMP,
    "STDDEV_POP": AggFunc.STDDEV_POP,
    "STDDEV_SAMP": AggFunc.STDDEV_SAMP,
    "BIT_AND": AggFunc.BIT_AND,
    "BIT_OR": AggFunc.BIT_OR,
    "BIT_XOR": AggFunc.BIT_XOR,
    "BOOL_AND": AggFunc.BOOL_AND,
    "EVERY": AggFunc.BOOL_AND,
    "BOOL_OR": AggFunc.BOOL_OR,
}


# Non-standard statistical aggregate spellings whose meaning is defined by
# each engine, not by SQL: PostgreSQL's VARIANCE/STDDEV are the *sample*
# statistics, MySQL's and MariaDB's VARIANCE/STDDEV/STD the *population*
# ones. PostgreSQL has no STD() aggregate and SQLite has none of them (any
# function with such a name is an application-defined UDF of unknown
# semantics). A spelling missing from a dialect's map is rejected.
STATISTICAL_AGGREGATE_ALIASES: Dict[Dialect, Dict[str, AggFunc]] = {
    Dialect.POSTGRES: {
        "VARIANCE": AggFunc.VAR_SAMP,
        "STDDEV": AggFunc.STDDEV_SAMP,
    },
    Dialect.MYSQL: {
        "VARIANCE": AggFunc.VAR_POP,
        "STDDEV": AggFunc.STDDEV_POP,
        "STD": AggFunc.STDDEV_POP,
    },
    Dialect.SQLITE: {},
}
_STATISTICAL_ALIAS_NAMES = frozenset({"VARIANCE", "STDDEV", "STD"})


def _aggregate_function_for_dialect(fn_name: str, dialect: Dialect) -> Optional[AggFunc]:
    """Resolve an aggregate function name against the target dialect.

    Returns None for names that are not maintained aggregates, including a
    statistical alias the dialect does not define (callers reject those via
    `undefined_statistical_aggregate_aliases`).
    """
    fn_up = fn_name.upper()
    if fn_up in _STATISTICAL_ALIAS_NAMES:
        return STATISTICAL_AGGREGATE_ALIASES.get(Dialect(dialect), {}).get(fn_up)
    return _FN_TO_AGG_ENUM.get(fn_up)


def _is_pg_catalog_ident_token(tok: Any) -> bool:
    """True when sqlglot token `tok` names PostgreSQL's built-in `pg_catalog` schema.

    Unquoted identifiers fold to lowercase (`PG_CATALOG`, `pg_catalog`);
    double-quoted identifiers must already be lowercase (`"pg_catalog"`).
    """
    if tok.token_type == SQLGlotTokenType.IDENTIFIER:
        return tok.text == "pg_catalog"
    return tok.text.lower() == "pg_catalog"


def _is_pg_builtin_fn_token(tok: Any) -> bool:
    """True when sqlglot token `tok` can match a lowercase PostgreSQL `pg_catalog` function name."""
    if tok.token_type == SQLGlotTokenType.IDENTIFIER:
        return bool(tok.text) and tok.text == tok.text.lower()
    return True


def _is_pg_catalog_qualified(toks: Sequence[Any], fn_idx: int, dialect: Dialect) -> bool:
    """True when `toks[fn_idx]` is immediately preceded by `pg_catalog.` on PostgreSQL."""
    return (
        Dialect(dialect) == Dialect.POSTGRES
        and fn_idx >= 2
        and toks[fn_idx - 1].token_type == SQLGlotTokenType.DOT
        and _is_pg_catalog_ident_token(toks[fn_idx - 2])
        and _is_pg_builtin_fn_token(toks[fn_idx])
        and (fn_idx < 3 or toks[fn_idx - 3].token_type != SQLGlotTokenType.DOT)
    )


def _is_pg_catalog_ast_ident(ident: Any) -> bool:
    if not isinstance(ident, sqlglot_exp.Identifier):
        return False
    name = ident.name or ""
    if ident.quoted:
        return name == "pg_catalog"
    return name.lower() == "pg_catalog"


def _is_quoted_non_lowercase_call(fn: sqlglot_exp.Expr) -> bool:
    """True for an anonymous call whose name is a double-quoted identifier that is
    not all lowercase (`"MyAgg"(x)`), which no `pg_catalog` builtin can match."""
    if not isinstance(fn, sqlglot_exp.Anonymous):
        return False
    name_node = fn.this
    return (
        isinstance(name_node, sqlglot_exp.Identifier)
        and bool(name_node.quoted)
        and fn.name != fn.name.lower()
    )


def _unwrap_pg_catalog_agg_node(
    node: sqlglot_exp.Expr,
    dialect: Dialect,
) -> Optional[sqlglot_exp.Func]:
    """Unwrap a PostgreSQL `pg_catalog.<fn>(...)` (with optional `FILTER` /
    `IGNORE NULLS` / `RESPECT NULLS`) AST node.

    Handles both `Dot(this=Identifier('pg_catalog'), expression=fn)` and the
    `Column(this=Filter(this=fn, ...), table=Identifier('pg_catalog'))` shape
    that sqlglot emits for `pg_catalog.sum(x) FILTER (WHERE ...)`.
    Returns the inner `Func`/`AggFunc`/`Anonymous` node, or None if `node` is
    not a `pg_catalog`-qualified call.
    """
    if Dialect(dialect) != Dialect.POSTGRES:
        return None
    _wrappers = (sqlglot_exp.Filter, sqlglot_exp.IgnoreNulls, sqlglot_exp.RespectNulls)
    cur: sqlglot_exp.Expr = node
    while isinstance(cur, _wrappers) and isinstance(cur.this, sqlglot_exp.Expr):
        cur = cur.this
    if isinstance(cur, sqlglot_exp.Dot) and _is_pg_catalog_ast_ident(cur.this):
        fn = cur.expression
        while isinstance(fn, _wrappers) and isinstance(fn.this, sqlglot_exp.Expr):
            fn = fn.this
        if isinstance(fn, (sqlglot_exp.AggFunc, sqlglot_exp.Func)):
            return fn
        return None
    if (
        isinstance(cur, sqlglot_exp.Column)
        and _is_pg_catalog_ast_ident(cur.args.get("table"))
        and not cur.args.get("db")
        and not cur.args.get("catalog")
        and isinstance(cur.this, _wrappers)
    ):
        fn = cur.this
        while isinstance(fn, _wrappers) and isinstance(fn.this, sqlglot_exp.Expr):
            fn = fn.this
        if isinstance(fn, (sqlglot_exp.AggFunc, sqlglot_exp.Func)):
            if _is_quoted_non_lowercase_call(fn):
                return None
            return fn
    return None


def _is_untyped_null_expr(expr: str, dialect: Dialect = Dialect.SQLITE) -> bool:
    """True when `expr` is a bare or parenthesized untyped `NULL` literal."""
    return _unwrap_outer_parens(expr or "", dialect=dialect).strip().upper() == "NULL"


def undefined_statistical_aggregate_aliases(sql: str, dialect: Dialect) -> List[str]:
    """Return the statistical alias calls in `sql` that `dialect` does not define."""
    defined = STATISTICAL_AGGREGATE_ALIASES.get(Dialect(dialect), {})
    try:
        toks = _tokenize_sql(sql, read=_sqlglot_dialect(dialect))
    except sqlglot.errors.SqlglotError:
        return []
    found: List[str] = []
    for idx in range(len(toks) - 1):
        name = _unquote_ident(toks[idx].text, dialect=dialect).upper() if _is_pg_catalog_qualified(toks, idx, dialect) else toks[idx].text.upper()
        if (
            name in _STATISTICAL_ALIAS_NAMES
            and name not in defined
            and toks[idx + 1].token_type == SQLGlotTokenType.L_PAREN
            and toks[idx].token_type != SQLGlotTokenType.STRING
            and (
                idx == 0
                or toks[idx - 1].token_type != SQLGlotTokenType.DOT
                or _is_pg_catalog_qualified(toks, idx, dialect)
            )
            and name not in found
        ):
            found.append(name)
    return found


def _leading_function_name(expr: str, dialect: Dialect) -> Optional[str]:
    s = _unwrap_outer_parens(expr, dialect=dialect)
    try:
        toks = _tokenize_sql(s, read=_sqlglot_dialect(dialect))
    except sqlglot.errors.SqlglotError:
        return None
    if len(toks) >= 2 and toks[1].token_type == SQLGlotTokenType.L_PAREN:
        return toks[0].text.upper()
    if len(toks) >= 4 and _is_pg_catalog_qualified(toks, 2, dialect) and toks[3].token_type == SQLGlotTokenType.L_PAREN:
        return _unquote_ident(toks[2].text, dialect=dialect).upper()
    return None


def _mentions_pg_catalog(expr_sql: str) -> bool:
    """True when a PostgreSQL expression has a `pg_catalog` identifier token (any quoting or case)."""
    try:
        toks = _tokenize_sql(expr_sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return False
    return any(_is_word_or_ident_token(tk) and tk.text.lower() == "pg_catalog" for tk in toks)


def resolve_statistical_aggregate_aliases(view_spec: ViewSpec, dialect: Dialect) -> ViewSpec:
    """Bind statistical alias spellings to the target engine's semantics.

    A `ViewSpec` may have been parsed for a different dialect than the one it
    is compiled for (the parser defaults to SQLite), so every top-level
    aggregate spelled as an alias (or PostgreSQL `pg_catalog.<agg>`) is
    re-parsed for `dialect`. Spellings the engine does not define are rejected
    rather than guessed.
    """
    dialect = Dialect(dialect)
    undefined = undefined_statistical_aggregate_aliases(view_spec.raw_select_sql, dialect)
    if undefined:
        native = ", ".join(f"{name}()" for name in undefined)
        raise UnsupportedMaterializedViewError(
            f"View '{view_spec.view_name}' uses {native}, which is not a native {dialect.value} "
            "aggregate; statistical alias semantics (sample vs population) are engine-specific, "
            "so it is not materialized. Use VAR_POP/VAR_SAMP/STDDEV_POP/STDDEV_SAMP explicitly."
        )
    changed = False
    items: List[SelectItem] = []
    for it in view_spec.select_items:
        fn = _leading_function_name(it.raw_expr, dialect) if it.is_aggregate else None
        is_pg_cat_call = (
            dialect == Dialect.POSTGRES
            and it.agg_func is None
            and _mentions_pg_catalog(it.raw_expr)
        )
        if fn in _STATISTICAL_ALIAS_NAMES or is_pg_cat_call:
            reparsed = _parse_single_agg_expr(it.raw_expr, it.alias, dialect=dialect)
            if reparsed is not None and reparsed != it:
                items.append(reparsed)
                changed = True
                continue
            if is_pg_cat_call and not it.is_aggregate and _contains_aggregate_call(it.raw_expr, dialect=dialect):
                items.append(
                    SelectItem(
                        raw_expr=it.raw_expr,
                        alias=it.alias,
                        is_aggregate=True,
                        agg_func=None,
                        arg_expr=it.raw_expr,
                    )
                )
                changed = True
                continue
        items.append(it)
    additional = tuple(
        resolve_statistical_aggregate_aliases(extra, dialect) for extra in view_spec.additional_views
    )
    if additional != view_spec.additional_views:
        changed = True
    if not changed:
        return view_spec
    return replace(view_spec, select_items=tuple(items), additional_views=additional)


def _unwrap_outer_parens(
    sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> str:
    s = sql.strip()
    sg_d = _sqlglot_dialect(dialect)
    while s.startswith("(") and s.endswith(")"):
        toks = _tokenize_sql(s, read=sg_d)
        if not toks or toks[0].token_type != SQLGlotTokenType.L_PAREN:
            break
        depth = 0
        closes_at_end = False
        has_top_level_comma = False
        for idx, tk in enumerate(toks):
            if tk.token_type == SQLGlotTokenType.L_PAREN:
                depth += 1
            elif tk.token_type == SQLGlotTokenType.R_PAREN:
                depth -= 1
                if depth == 0:
                    closes_at_end = (idx == len(toks) - 1)
                    break
            elif tk.token_type == SQLGlotTokenType.COMMA and depth == 1:
                has_top_level_comma = True
        if closes_at_end and not has_top_level_comma:
            s = s[1:-1].strip()
        else:
            break
    return s


def _parse_single_agg_expr(
    expr: str,
    alias: str,
    dialect: Dialect = Dialect.SQLITE,
) -> Optional[SelectItem]:
    """Parses a single top-level aggregate function call using `sqlglot.parse_one` and `sqlglot.tokenize`."""
    s = _unwrap_outer_parens(expr, dialect=dialect)
    if not s:
        return None
    try:
        ast_node = parse_sql_ast(s, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return None

    if isinstance(ast_node, sqlglot_exp.Window) or ast_node.find(sqlglot_exp.Window):
        return None

    pg_cat_unwrapped = _unwrap_pg_catalog_agg_node(ast_node, dialect)
    agg_node: sqlglot_exp.Expr = (
        pg_cat_unwrapped
        if pg_cat_unwrapped is not None
        else (ast_node.this if isinstance(ast_node, sqlglot_exp.Filter) else ast_node)
    )
    if not isinstance(agg_node, (sqlglot_exp.AggFunc, sqlglot_exp.Func)):
        return None

    sg_d = _sqlglot_dialect(dialect)
    toks = _tokenize_sql(s, read=sg_d)
    fn_tok_idx = 0
    lp_idx = 1
    if len(toks) >= 5 and _is_pg_catalog_qualified(toks, 2, dialect) and toks[3].token_type == SQLGlotTokenType.L_PAREN:
        fn_tok_idx = 2
        lp_idx = 3
    if len(toks) < lp_idx + 2 or not toks[fn_tok_idx].text or toks[lp_idx].token_type != SQLGlotTokenType.L_PAREN:
        return None
    fn_ident = _unquote_ident(toks[fn_tok_idx].text, dialect=dialect) if fn_tok_idx == 2 else toks[fn_tok_idx].text
    if not fn_ident or not (fn_ident[0].isalpha() or fn_ident[0] == "_"):
        return None

    depth = 0
    close_idx = -1
    for idx in range(lp_idx, len(toks)):
        if toks[idx].token_type == SQLGlotTokenType.L_PAREN:
            depth += 1
        elif toks[idx].token_type == SQLGlotTokenType.R_PAREN:
            depth -= 1
            if depth == 0:
                close_idx = idx
                break
    if close_idx == -1:
        return None

    filter_where: Optional[str] = None
    if close_idx < len(toks) - 1:
        # Must be `FILTER ( WHERE <filter_where> )` spanning to the end of `s`
        if (
            close_idx + 4 >= len(toks)
            or toks[close_idx + 1].token_type != SQLGlotTokenType.FILTER
            or toks[close_idx + 2].token_type != SQLGlotTokenType.L_PAREN
            or toks[close_idx + 3].token_type != SQLGlotTokenType.WHERE
            or toks[-1].token_type != SQLGlotTokenType.R_PAREN
        ):
            return None
        f_depth = 0
        f_close = -1
        for idx in range(close_idx + 2, len(toks)):
            if toks[idx].token_type == SQLGlotTokenType.L_PAREN:
                f_depth += 1
            elif toks[idx].token_type == SQLGlotTokenType.R_PAREN:
                f_depth -= 1
                if f_depth == 0:
                    f_close = idx
                    break
        if f_close != len(toks) - 1:
            return None
        filter_where = s[toks[close_idx + 3].end + 1 : toks[-1].start].strip()
        if not filter_where:
            return None
        fw_toks = _tokenize_sql(filter_where, read=sg_d)
        fw_d = 0
        for ftk in fw_toks:
            if ftk.token_type == SQLGlotTokenType.L_PAREN:
                fw_d += 1
            elif ftk.token_type == SQLGlotTokenType.R_PAREN:
                fw_d -= 1
                if fw_d < 0:
                    return None
        if fw_d != 0:
            return None

    fn_raw = fn_ident.upper()
    inner_args_sql = s[toks[lp_idx].end + 1 : toks[close_idx].start].strip()
    in_toks = _tokenize_sql(inner_args_sql, read=sg_d)
    is_dist = bool(agg_node.args.get("distinct")) or isinstance(agg_node.this, sqlglot_exp.Distinct)
    if in_toks and in_toks[0].token_type == SQLGlotTokenType.DISTINCT:
        is_dist = True
        inner_args_sql = inner_args_sql[in_toks[0].end + 1 :].strip()
    elif in_toks and in_toks[0].token_type == SQLGlotTokenType.ALL:
        is_dist = False
        inner_args_sql = inner_args_sql[in_toks[0].end + 1 :].strip()

    if fn_raw == "COUNT" or (
        fn_raw in _FN_TO_AGG_ENUM
        and _FN_TO_AGG_ENUM[fn_raw] not in (
            AggFunc.GROUP_CONCAT, AggFunc.STRING_AGG, AggFunc.JSON_GROUP_ARRAY,
            AggFunc.JSON_GROUP_OBJECT, AggFunc.ARRAY_AGG,
        )
    ):
        depth = 0
        for itk in _tokenize_sql(inner_args_sql, read=sg_d):
            if itk.token_type == SQLGlotTokenType.L_PAREN:
                depth += 1
            elif itk.token_type == SQLGlotTokenType.R_PAREN:
                depth -= 1
            elif depth == 0 and itk.token_type == SQLGlotTokenType.ORDER_BY:
                # PostgreSQL accepts SUM(x ORDER BY y); the maintenance SQL
                # would carry the clause into positions where it is a syntax
                # error (native: "syntax error at or near ORDER").
                raise UnsupportedMaterializedViewError(
                    f"ORDER BY inside {fn_raw}(...) is not supported in materialized views: {expr.strip()!r}"
                )
    arg_parts = [p.strip() for p in _split_top_level(inner_args_sql, ",", dialect=dialect) if p.strip()] if inner_args_sql else []
    if dialect == Dialect.SQLITE and fn_raw in ("MIN", "MAX") and len(arg_parts) >= 2:
        return None
    first_arg = arg_parts[0] if arg_parts else ""
    extra_args = ", ".join(arg_parts[1:]) if len(arg_parts) > 1 else None
    src_col: Optional[str] = None
    if first_arg and first_arg != "*":
        try:
            first_node = parse_sql_ast(first_arg, dialect=dialect)
            if isinstance(first_node, sqlglot_exp.Column) and not isinstance(first_node.this, sqlglot_exp.Star):
                src_col = first_node.name
        except sqlglot.errors.SqlglotError:
            pass

    if fn_raw == "COUNT":
        if first_arg in ("*", ""):
            return SelectItem(
                raw_expr=expr.strip(),
                alias=alias,
                is_aggregate=True,
                agg_func=AggFunc.COUNT_STAR,
                arg_expr="*",
                is_distinct=False,
                filter_where=filter_where,
            )
        return SelectItem(
            raw_expr=expr.strip(),
            alias=alias,
            is_aggregate=True,
            agg_func=AggFunc.COUNT_COL,
            arg_expr=first_arg,
            is_distinct=is_dist,
            filter_where=filter_where,
            source_col=src_col,
        )

    agg_func = _aggregate_function_for_dialect(fn_raw, dialect)
    if agg_func is None:
        return None

    return SelectItem(
        raw_expr=expr.strip(),
        alias=alias,
        is_aggregate=True,
        agg_func=agg_func,
        arg_expr=first_arg,
        extra_args=extra_args,
        is_distinct=is_dist,
        filter_where=filter_where,
        source_col=src_col,
    )


def _is_non_pg_catalog_qualified_fn(node: sqlglot_exp.Expr, dialect: Dialect) -> bool:
    """Whether ``node`` is a call qualified with a schema other than pg_catalog
    (a user function that merely shares a built-in's name)."""
    parent = node.parent
    if isinstance(parent, sqlglot_exp.Filter) and parent.this is node:
        gp = parent.parent
        if isinstance(gp, sqlglot_exp.Column) and gp.this is parent and gp.args.get("table") is not None:
            if Dialect(dialect) != Dialect.POSTGRES or not _is_pg_catalog_ast_ident(gp.args.get("table")):
                return True
            return _is_quoted_non_lowercase_call(node)
        parent = gp
    if isinstance(parent, sqlglot_exp.Dot) and parent.expression is node:
        if Dialect(dialect) != Dialect.POSTGRES or not _is_pg_catalog_ast_ident(parent.this):
            return True
        return _is_quoted_non_lowercase_call(node)
    return False


def _is_aggregate_call_node(
    node: sqlglot_exp.Expr,
    dialect: Dialect = Dialect.SQLITE,
    extra_names: frozenset[str] = frozenset(),
) -> bool:
    """Whether ``node`` itself is a call of a built-in (or catalog-classified)
    aggregate. Window and subquery context is the caller's concern."""
    if isinstance(node, sqlglot_exp.AggFunc):
        return not is_sqlite_scalar_minmax_node(node, _sqlglot_dialect(dialect)) and not _is_non_pg_catalog_qualified_fn(
            node, dialect
        )
    if not isinstance(node, sqlglot_exp.Anonymous):
        return False
    name_up = node.name.upper()
    if name_up in extra_names:
        return True  # catalog-classified aggregate, qualified or not
    if _is_non_pg_catalog_qualified_fn(node, dialect):
        return False
    if dialect == Dialect.SQLITE and name_up in ("MIN", "MAX") and len(node.expressions) >= 2:
        return False
    return (
        name_up in _FN_TO_AGG_ENUM
        or name_up in _STATISTICAL_ALIAS_NAMES
        or name_up == "COUNT"
        or name_up in known_aggregate_names(_sqlglot_dialect(dialect))
    )


def _contains_aggregate_call(
    expr: str,
    dialect: Dialect = Dialect.SQLITE,
    extra_names: frozenset[str] = frozenset(),
) -> bool:
    """Checks via `sqlglot.parse_one` whether `expr` contains an aggregate function call (excluding window functions and subqueries)."""
    try:
        ast_node = parse_sql_ast(expr, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    if ast_node.find(sqlglot_exp.Window) or ast_node.find(sqlglot_exp.Subquery, sqlglot_exp.Select):
        return False
    return any(
        _is_aggregate_call_node(n, dialect, extra_names)
        for n in ast_node.find_all(sqlglot_exp.AggFunc, sqlglot_exp.Anonymous)
    )


_PG_NON_FN_HEADS = frozenset({
    "cast",
    "case",
    "exists",
    "trim",
    "position",
    "overlay",
    "substring",
    "row",
    "array",
})


def _pg_default_function_col_name(node: sqlglot_exp.Expr, raw_expr: str) -> Optional[str]:
    """Return PostgreSQL's default output column name (FigureColname) for an
    unaliased function call such as ``json_agg(x)`` or ``array_agg(x ORDER BY id)``."""
    cur: Any = node
    while True:
        if isinstance(
            cur,
            (
                sqlglot_exp.Paren,
                sqlglot_exp.Filter,
                sqlglot_exp.WithinGroup,
                sqlglot_exp.Window,
                sqlglot_exp.Collate,
                sqlglot_exp.Bracket,
            ),
        ):
            cur = cur.this
            continue
        if isinstance(cur, sqlglot_exp.Cast):
            cur = cur.this
            continue
        # Schema-qualified calls with FILTER / WITHIN GROUP (e.g.
        # `pg_catalog.json_agg(x) FILTER (WHERE ...)`) parse as
        # Column(this=Filter(...), table=Identifier('pg_catalog')).
        if (
            isinstance(cur, sqlglot_exp.Column)
            and not isinstance(cur.this, sqlglot_exp.Identifier)
            and isinstance(cur.this, sqlglot_exp.Expr)
        ):
            cur = cur.this
            continue
        if isinstance(cur, sqlglot_exp.Dot) and isinstance(cur.expression, sqlglot_exp.Expr):
            cur = cur.expression
            continue
        break
    if isinstance(cur, sqlglot_exp.Column) and isinstance(cur.this, sqlglot_exp.Identifier) and cur.name:
        return cur.name
    if not isinstance(cur, sqlglot_exp.Func):
        return None
    # Reject binary/predicate/operator nodes that inherit from sqlglot_exp.Func
    # (e.g. JSONExtract `->`, RegexpLike `~`, ArrayOverlaps `&&`, ArrayContainsAll `@>`).
    if isinstance(
        cur,
        (
            sqlglot_exp.Binary,
            sqlglot_exp.Predicate,
            sqlglot_exp.Cast,
            sqlglot_exp.TryCast,
            sqlglot_exp.Case,
            sqlglot_exp.Exists,
            sqlglot_exp.Array,
        ),
    ):
        return None
    unwrapped_raw = _unwrap_outer_parens(raw_expr, dialect=Dialect.POSTGRES)
    try:
        toks = _tokenize_sql(unwrapped_raw, read="postgres")
    except sqlglot.errors.SqlglotError:
        toks = []
    if isinstance(cur, sqlglot_exp.Extract):
        if toks and toks[0].text.lower() == "date_part":
            return "date_part"
        return None
    # Scan past any leading `schema.` qualifier to the function identifier token
    # immediately preceding `(`. Using sqlglot's tokenizer skips leading comments
    # and preserves case for quoted identifiers like `"MyAgg"(x)`.
    fn_tok = None
    i = 0
    while i < len(toks) and toks[i].token_type == SQLGlotTokenType.L_PAREN:
        i += 1
    if i + 2 < len(toks) and toks[i + 1].token_type == SQLGlotTokenType.DOT and toks[i + 2].text != "(":
        if i + 3 < len(toks) and toks[i + 3].token_type == SQLGlotTokenType.L_PAREN:
            fn_tok = toks[i + 2]
    elif i + 1 < len(toks) and toks[i + 1].token_type == SQLGlotTokenType.L_PAREN:
        fn_tok = toks[i]
    if fn_tok is not None:
        if fn_tok.token_type == SQLGlotTokenType.IDENTIFIER:
            # Quoted names keep their case (sqlglot unescapes `""` in the token text).
            return fn_tok.text or None
        fn_low = fn_tok.text.lower()
        if fn_low in _PG_NON_FN_HEADS:
            return None
        if _is_plain_ascii_identifier(fn_low, allow_dollar=True):
            return fn_low
    if isinstance(cur, sqlglot_exp.Anonymous) and cur.name:
        return cur.name.lower()
    return None


def _parse_select_item(
    raw_item: str,
    idx: int,
    dialect: Dialect = Dialect.SQLITE,
) -> SelectItem:
    """Parses a single `SELECT` projection item via `sqlglot.parse_one`."""
    s = raw_item.strip()
    sg_d = _sqlglot_dialect(dialect)
    try:
        sel_ast = sqlglot.parse_one(f"SELECT {s}", read=sg_d)
        proj_ast = sel_ast.expressions[0] if isinstance(sel_ast, sqlglot_exp.Select) and sel_ast.expressions else parse_sql_ast(s, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        proj_ast = sqlglot_exp.Expr()

    if isinstance(proj_ast, sqlglot_exp.Alias):
        alias = proj_ast.alias
        inner_node = proj_ast.this
        # An expression fragment: a leading command word (``execute AS x``) is the name it is, not a statement
        # that swallows the rest of the text (which cut the alias off the expression: ``execute AS``).
        toks = _tokenize_sql(s, read=sg_d, commands=False)
        if len(toks) >= 2 and toks[-2].token_type == SQLGlotTokenType.ALIAS:
            expr = s[: toks[-2].start].strip()
        elif len(toks) >= 2:
            expr = s[: toks[-1].start].strip()
        else:
            expr = inner_node.sql(sg_d).strip() if isinstance(inner_node, sqlglot_exp.Expr) else str(inner_node or "").strip()
    else:
        inner_node = proj_ast
        expr = s
        if isinstance(inner_node, sqlglot_exp.Column) and isinstance(inner_node.this, sqlglot_exp.Identifier) and inner_node.name:
            alias = inner_node.name
        else:
            pg_fn_alias = (
                _pg_default_function_col_name(inner_node, expr)
                if dialect == Dialect.POSTGRES and isinstance(inner_node, sqlglot_exp.Expr)
                else None
            )
            alias = pg_fn_alias if pg_fn_alias else f"col_{idx}"

    parsed_agg = _parse_single_agg_expr(expr, alias, dialect=dialect)
    if parsed_agg is not None:
        return parsed_agg

    if _contains_aggregate_call(expr, dialect=dialect):
        return SelectItem(
            raw_expr=expr,
            alias=alias,
            is_aggregate=True,
            agg_func=None,
            arg_expr=expr,
        )

    src_col = (
        inner_node.name
        if isinstance(inner_node, sqlglot_exp.Column) and isinstance(inner_node.this, sqlglot_exp.Identifier) and inner_node.name
        else None
    )
    return SelectItem(
        raw_expr=expr,
        alias=alias,
        is_aggregate=False,
        source_col=src_col,
    )


def _extract_verbatim_cte_or_subquery_sql(
    raw_select_sql: str,
    has_cte: bool,
    dialect: Dialect = Dialect.SQLITE,
) -> Optional[str]:
    """Slices the verbatim inner query of a single CTE (`WITH x AS (...)`) or `FROM (...)` subquery via `sqlglot.tokenize`."""
    s = raw_select_sql.strip()
    toks = _tokenize_sql(s, read=_sqlglot_dialect(dialect))
    if not toks:
        return None
    if has_cte:
        depth = 0
        for i, tk in enumerate(toks):
            if depth == 0 and tk.token_type == SQLGlotTokenType.L_PAREN and i > 0 and toks[i - 1].token_type == SQLGlotTokenType.ALIAS:
                start_char = tk.end + 1
                p_depth = 1
                for j in range(i + 1, len(toks)):
                    if toks[j].token_type == SQLGlotTokenType.L_PAREN:
                        p_depth += 1
                    elif toks[j].token_type == SQLGlotTokenType.R_PAREN:
                        p_depth -= 1
                        if p_depth == 0:
                            return s[start_char : toks[j].start].strip()
            elif tk.token_type == SQLGlotTokenType.L_PAREN:
                depth += 1
            elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                depth -= 1
    else:
        depth = 0
        seen_from = False
        for i, tk in enumerate(toks):
            if depth == 0 and tk.token_type == SQLGlotTokenType.FROM:
                seen_from = True
            elif seen_from and depth == 0 and tk.token_type == SQLGlotTokenType.L_PAREN:
                start_char = tk.end + 1
                p_depth = 1
                for j in range(i + 1, len(toks)):
                    if toks[j].token_type == SQLGlotTokenType.L_PAREN:
                        p_depth += 1
                    elif toks[j].token_type == SQLGlotTokenType.R_PAREN:
                        p_depth -= 1
                        if p_depth == 0:
                            return s[start_char : toks[j].start].strip()
            elif tk.token_type == SQLGlotTokenType.L_PAREN:
                depth += 1
            elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
                depth -= 1
    return None


def _extract_cte_names_and_strip_with(
    select_sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> Tuple[Set[str], str, bool]:
    """Extracts CTE names and the main SELECT body from a query using `sqlglot.parse_one` AST and `sqlglot.tokenize`."""
    s = select_sql.strip()
    sg_d = _sqlglot_dialect(dialect)
    try:
        q_ast = parse_sql_ast(s, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return set(), s, False
    with_node = q_ast.args.get("with_") or q_ast.args.get("with")
    if not isinstance(with_node, sqlglot_exp.With):
        return set(), s, False
    cte_names = {cte.alias for cte in with_node.expressions if isinstance(cte, sqlglot_exp.CTE) and cte.alias}
    toks = _tokenize_sql(s, read=sg_d)
    depth = 0
    for tk in toks:
        if tk.token_type == SQLGlotTokenType.L_PAREN:
            depth += 1
        elif tk.token_type == SQLGlotTokenType.R_PAREN and depth > 0:
            depth -= 1
        elif depth == 0 and tk.token_type == SQLGlotTokenType.SELECT:
            main_select = s[tk.start:].strip()
            return cte_names, (main_select if main_select else s), True
    no_with = q_ast.copy()
    no_with.set("with_", None)
    no_with.set("with", None)
    no_with.args.pop("_raw_sql", None)
    main_select = no_with.sql(sg_d).strip()
    return cte_names, (main_select if main_select else s), True


def _parse_from_and_joins(
    from_clause: str,
    cte_names: Set[str],
    dialect: Dialect = Dialect.SQLITE,
) -> Tuple[List[JoinSpec], bool]:
    """Parses a `FROM ... [JOIN ...]` clause into `JoinSpec` objects using `sqlglot.parse_one`."""
    s = from_clause.strip()
    if not s:
        return [], False
    sg_d = _sqlglot_dialect(dialect)
    toks = _tokenize_sql(s, read=sg_d)
    if not toks:
        return [], False
    if toks[0].token_type == SQLGlotTokenType.FROM:
        s_body = s[toks[0].end + 1 :].strip()
    else:
        s_body = s
    if not s_body:
        return [], False
    try:
        sel_ast = sqlglot.parse_one(f"SELECT * FROM {s_body}", read=sg_d)
    except sqlglot.errors.SqlglotError:
        return [], False
    if not isinstance(sel_ast, sqlglot_exp.Select):
        return [], False

    from_node = sel_ast.args.get("from_") or sel_ast.args.get("from")
    join_nodes = sel_ast.args.get("joins") or []
    if not isinstance(from_node, sqlglot_exp.From):
        return [], False

    # Also extract raw ON condition slices from `s_body` via `_tokenize_sql`
    body_toks = _tokenize_sql(s_body, read=sg_d)
    raw_on_slices: List[Optional[str]] = []
    b_depth = 0
    join_kw_words = {"INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "JOIN"}
    on_start_char: Optional[int] = None
    in_join = False
    b_idx = 0
    while b_idx < len(body_toks):
        btk = body_toks[b_idx]
        if btk.token_type == SQLGlotTokenType.L_PAREN:
            b_depth += 1
        elif btk.token_type == SQLGlotTokenType.R_PAREN and b_depth > 0:
            b_depth -= 1
        elif b_depth == 0:
            if btk.token_type == SQLGlotTokenType.COMMA or btk.text.upper() in join_kw_words:
                if in_join:
                    raw_on_slices.append(
                        s_body[on_start_char : btk.start].strip() if on_start_char is not None else None
                    )
                    on_start_char = None
                in_join = True
                if btk.token_type != SQLGlotTokenType.COMMA:
                    while b_idx + 1 < len(body_toks) and body_toks[b_idx + 1].text.upper() in (join_kw_words | {"OUTER"}):
                        b_idx += 1
            elif in_join and btk.token_type == SQLGlotTokenType.ON and on_start_char is None:
                on_start_char = btk.end + 1
        b_idx += 1
    if in_join:
        raw_on_slices.append(s_body[on_start_char:].strip() if on_start_char is not None else None)

    joins: List[JoinSpec] = []
    has_subquery = False

    first_target = from_node.this
    if isinstance(first_target, sqlglot_exp.Table):
        t_name = first_target.name or "t"
        al = first_target.alias or t_name
        joins.append(JoinSpec(join_type="FROM", table_name=t_name, alias=al))
    else:
        has_subquery = True
        al = (first_target.alias if isinstance(first_target, sqlglot_exp.Expr) else "") or "__mv_sub"
        joins.append(JoinSpec(join_type="FROM", table_name=al, alias=al))

    for idx, j_node in enumerate(join_nodes):
        side = j_node.side.upper()
        kind = j_node.kind.upper()
        method = j_node.method.upper()
        if method == "NATURAL":
            j_type = "NATURAL JOIN"
        elif side == "LEFT":
            j_type = "LEFT JOIN"
        elif side == "RIGHT":
            j_type = "RIGHT JOIN"
        elif side == "FULL":
            j_type = "FULL JOIN"
        elif kind == "CROSS" or (
            not side and not kind and not method and not j_node.args.get("on") and not j_node.args.get("using")
        ):
            j_type = "CROSS JOIN"
        else:
            j_type = "INNER JOIN"

        if j_node.args.get("using"):
            has_subquery = True

        j_target = j_node.this
        if isinstance(j_target, sqlglot_exp.Table):
            t_name = j_target.name or f"t_{idx}"
            al = j_target.alias or t_name
        else:
            has_subquery = True
            t_name = (j_target.alias if isinstance(j_target, sqlglot_exp.Expr) else "") or f"__mv_sub_{idx}"
            al = t_name

        on_expr = j_node.args.get("on")
        on_cond: Optional[str] = None
        if idx < len(raw_on_slices) and raw_on_slices[idx]:
            on_cond = raw_on_slices[idx]
        elif isinstance(on_expr, sqlglot_exp.Expr):
            on_cond = on_expr.sql(sg_d).strip()
        joins.append(
            JoinSpec(
                join_type=j_type,
                table_name=t_name,
                alias=al,
                on_condition=on_cond,
            )
        )

    return joins, has_subquery


def _extract_all_referenced_tables(
    select_sql: str,
    cte_names: Set[str],
    known_tables: Optional[Set[str]] = None,
    dialect: Dialect = Dialect.SQLITE,
) -> List[str]:
    """Extracts all referenced base tables across CTEs, FROM/JOIN clauses, set operations, and subqueries via `sqlglot` AST."""
    cte_lower = {c.lower() for c in cte_names}
    found: List[str] = []
    seen_lower: Set[str] = set()
    sql_reserved = {
        "select", "from", "where", "group", "by", "having", "order", "limit", "offset",
        "union", "all", "intersect", "except", "join", "inner", "left", "right", "full",
        "outer", "cross", "natural", "on", "using", "as", "distinct", "case", "when",
        "then", "else", "end", "and", "or", "not", "in", "exists", "is", "null", "true",
        "false", "dual", "lateral", "values",
    }

    def _add_candidate(cand: str, was_quoted: bool = False, scope_ctes: FrozenSet[str] = frozenset()) -> None:
        if not cand:
            return
        c_low = cand.lower()
        if c_low in scope_ctes or c_low.startswith(("__matview_", "__mv_")):
            return
        if not was_quoted and c_low in sql_reserved and (not known_tables or c_low not in known_tables):
            return
        if known_tables is not None and known_tables and c_low not in known_tables:
            return
        if c_low not in seen_lower:
            seen_lower.add(c_low)
            found.append(cand)

    sg_d = _sqlglot_dialect(dialect)
    ast_parsed = False
    try:
        q_ast = parse_sql_ast(select_sql, dialect=dialect)
        ast_parsed = True

        def _walk_tables(node: sqlglot_exp.Expr, scope_ctes: FrozenSet[str]) -> None:
            if isinstance(node, (sqlglot_exp.Select, sqlglot_exp.SetOperation)):
                with_node = node.args.get("with_") or node.args.get("with")
                if isinstance(with_node, sqlglot_exp.With):
                    is_rec = bool(with_node.args.get("recursive"))
                    inner_ctes: Set[str] = set(scope_ctes)
                    if is_rec:
                        for cte in with_node.expressions:
                            if isinstance(cte, sqlglot_exp.CTE) and cte.alias:
                                inner_ctes.add(cte.alias.lower())
                    for cte in with_node.expressions:
                        if isinstance(cte, sqlglot_exp.CTE):
                            if isinstance(cte.this, sqlglot_exp.Expr):
                                _walk_tables(cte.this, frozenset(inner_ctes))
                            if not is_rec and cte.alias:
                                inner_ctes.add(cte.alias.lower())
                    frozen_inner = frozenset(inner_ctes)
                    for key, val in node.args.items():
                        if key in ("with_", "with"):
                            continue
                        if isinstance(val, sqlglot_exp.Expr):
                            _walk_tables(val, frozen_inner)
                        elif isinstance(val, list):
                            for item in val:
                                if isinstance(item, sqlglot_exp.Expr):
                                    _walk_tables(item, frozen_inner)
                    return
            if isinstance(node, sqlglot_exp.Table):
                id_node = node.this
                was_q = isinstance(id_node, sqlglot_exp.Identifier) and id_node.quoted
                # A schema-qualified name is never a CTE reference: `main.u` is the table even inside `WITH U AS (...)`.
                _add_candidate(node.name, was_quoted=was_q, scope_ctes=frozenset() if node.args.get("db") else scope_ctes)
                return
            for val in node.args.values():
                if isinstance(val, sqlglot_exp.Expr):
                    _walk_tables(val, scope_ctes)
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, sqlglot_exp.Expr):
                            _walk_tables(item, scope_ctes)

        _walk_tables(q_ast, frozenset(cte_lower))
    except sqlglot.errors.SqlglotError:
        pass

    if not ast_parsed:
        # Fallback token scan only when AST parsing failed.
        toks = _tokenize_sql(select_sql, read=sg_d)
        for idx, tk in enumerate(toks):
            if tk.token_type in (SQLGlotTokenType.FROM, SQLGlotTokenType.JOIN) and idx + 1 < len(toks):
                nxt = toks[idx + 1]
                if _is_word_or_ident_token(nxt):
                    _add_candidate(
                        nxt.text,
                        was_quoted=(nxt.token_type == SQLGlotTokenType.IDENTIFIER),
                        scope_ctes=frozenset(cte_lower),
                    )

    return found


def _fold_postgres_fragment(fragment: str, dialect: Dialect, *, condition: bool = False) -> str:
    """`fold_postgres_unquoted_identifiers` for a select-list or WHERE fragment
    (a user index column, expression or predicate); other dialects unchanged."""
    if dialect != Dialect.POSTGRES or not fragment:
        return fragment
    head = "SELECT 1 WHERE " if condition else "SELECT "
    folded = fold_postgres_unquoted_identifiers(head + fragment)
    return folded[len(head) :] if folded.startswith(head) else fragment


def parse_view_index_spec(
    spec: ViewIndexSpec | str | Sequence[str] | Dict[str, Any],
    default_view_name: Optional[str] = None,
    dialect: Dialect = Dialect.SQLITE,
) -> ViewIndexSpec:
    """Parses a user-defined index specification (`CREATE [UNIQUE] INDEX ...`, tuple/list, dict, or ViewIndexSpec) via `sqlglot` AST."""
    if isinstance(spec, ViewIndexSpec):
        if spec.target_view is None and default_view_name:
            return ViewIndexSpec(
                columns=spec.columns,
                name=spec.name,
                unique=spec.unique,
                where_clause=spec.where_clause,
                using_method=spec.using_method,
                target_view=default_view_name,
            )
        return spec

    if isinstance(spec, dict):
        cols_raw = spec.get("columns") or spec.get("cols")
        if isinstance(cols_raw, str):
            cols = tuple(c.strip() for c in _split_top_level(cols_raw, ",", dialect=dialect) if c.strip())
        elif isinstance(cols_raw, Sequence):
            cols = tuple(str(c).strip() for c in cols_raw if str(c).strip())
        else:
            raise ValueError(f"Index dict specification requires 'columns': {spec!r}")
        cols = tuple(_fold_postgres_fragment(c, dialect) for c in cols)
        where_raw = spec.get("where") or spec.get("where_clause")
        if not cols:
            raise ValueError(f"Index specification must contain at least one column: {spec!r}")
        return ViewIndexSpec(
            columns=cols,
            name=spec.get("name"),
            unique=bool(spec.get("unique", False)),
            where_clause=_fold_postgres_fragment(where_raw, dialect, condition=True) if where_raw else where_raw,
            using_method=spec.get("using") or spec.get("using_method"),
            target_view=spec.get("target_view") or spec.get("view") or default_view_name,
        )

    if isinstance(spec, (tuple, list)):
        cols = tuple(_fold_postgres_fragment(str(c).strip(), dialect) for c in spec if str(c).strip())
        if not cols:
            raise ValueError(f"Index column list cannot be empty: {spec!r}")
        return ViewIndexSpec(columns=cols, target_view=default_view_name)

    if not isinstance(spec, str):
        raise ValueError(f"Unsupported index specification type: {type(spec).__name__}")

    if dialect == Dialect.MYSQL:
        _refuse_mysql_executable_comments(spec)
    s = _strip_sql_comments(spec, dialect=dialect).strip().rstrip(";").strip()
    if not s:
        raise ValueError(f"Empty index specification: {spec!r}")

    sg_d = _sqlglot_dialect(dialect)
    toks = _tokenize_sql(s, read=sg_d)
    if toks and toks[0].token_type == SQLGlotTokenType.CREATE:
        if dialect == Dialect.POSTGRES:
            s = fold_postgres_unquoted_identifiers(s)
        idx_create = parse_sql_ast(s, dialect=dialect)
        if isinstance(idx_create, sqlglot_exp.Create) and (idx_create.kind or "").upper() == "INDEX":
            idx_node = idx_create.this
            params_node = idx_node.args.get("params") if isinstance(idx_node, sqlglot_exp.Index) else None
            if isinstance(idx_node, sqlglot_exp.Index) and isinstance(params_node, sqlglot_exp.IndexParameters):
                cols = tuple(c.sql(sg_d).strip() for c in (params_node.args.get("columns") or []) if c.sql(sg_d).strip())
                if not cols:
                    raise ValueError(f"CREATE INDEX statement has no columns: {spec!r}")
                tbl_node = idx_node.args.get("table")
                target_v = tbl_node.name if isinstance(tbl_node, sqlglot_exp.Table) else default_view_name
                where_node = params_node.args.get("where")
                where_c: Optional[str] = None
                where_tok_ci = _find_top_level_token(s, (SQLGlotTokenType.WHERE,), dialect=dialect)
                if where_tok_ci is not None:
                    where_c = s[where_tok_ci.end + 1 :].strip()
                elif isinstance(where_node, sqlglot_exp.Where) and where_node.this is not None:
                    where_c = where_node.this.sql(sg_d).strip()
                using_node = params_node.args.get("using")
                using_m = (
                    (using_node.name or using_node.sql(sg_d).strip())
                    if isinstance(using_node, sqlglot_exp.Expr)
                    else (str(using_node) if using_node else None)
                )
                return ViewIndexSpec(
                    columns=cols,
                    name=idx_node.name or None,
                    unique=bool(idx_create.args.get("unique")),
                    where_clause=where_c,
                    using_method=using_m,
                    target_view=target_v,
                )

    # Shorthand string format: `[UNIQUE:]col1, col2 [WHERE ...]`
    is_unique_sh = False
    if len(toks) >= 2 and toks[0].token_type == SQLGlotTokenType.UNIQUE and toks[1].token_type == SQLGlotTokenType.COLON:
        is_unique_sh = True
        s = s[toks[1].end + 1 :].strip()

    where_sh: Optional[str] = None
    where_tok = _find_top_level_token(s, (SQLGlotTokenType.WHERE,), dialect=dialect)
    if where_tok is not None:
        where_sh = s[where_tok.end + 1 :].strip()
        s = s[: where_tok.start].strip()

    s = _unwrap_outer_parens(s)

    cols_sh = tuple(_fold_postgres_fragment(c.strip(), dialect) for c in _split_top_level(s, ",", dialect=dialect) if c.strip())
    if not cols_sh:
        raise ValueError(f"Invalid index specification: {spec!r}")
    return ViewIndexSpec(
        columns=cols_sh,
        unique=is_unique_sh,
        where_clause=_fold_postgres_fragment(where_sh, dialect, condition=True) if where_sh else where_sh,
        target_view=default_view_name,
    )


def parse_view_ast(
    view_or_select_sql: str,
    dialect: Dialect = Dialect.SQLITE,
    known_tables: Optional[Set[str]] = None,
) -> SQLSelectAST:
    """
    Parses a `CREATE VIEW ... AS SELECT ...` or standalone `SELECT ...` query into
    a `SQLSelectAST` backed by `sqlglot.parse_one`.
    """
    if dialect == Dialect.MYSQL:
        _refuse_mysql_executable_comments(view_or_select_sql)
    clean = _strip_sql_comments(view_or_select_sql, dialect=dialect).strip().rstrip(";").strip()
    _refuse_pg_join_using_alias(clean, dialect)
    _refuse_pg_numeric_underscores(clean, dialect)
    sg_ast = parse_sql_ast(clean, dialect=dialect)
    toks = _tokenize_sql(clean, read=_sqlglot_dialect(dialect))
    if toks and toks[0].token_type == SQLGlotTokenType.CREATE:
        vs = _parse_single_create_view_stmt(clean, known_tables=known_tables, dialect=dialect)
    else:
        vs = _parse_single_create_view_stmt(f"CREATE VIEW __mv_ast_tmp AS {clean}", known_tables=known_tables, dialect=dialect)
    cte_names, _, has_cte = _extract_cte_names_and_strip_with(vs.raw_select_sql, dialect=dialect)
    return SQLSelectAST(
        raw_sql=vs.raw_select_sql,
        cte_names=tuple(sorted(cte_names)),
        has_cte=has_cte,
        has_distinct=vs.has_top_level_distinct,
        select_items=vs.select_items,
        from_clause=vs.base_table,
        joins=vs.joins,
        where_clause=vs.where_clause,
        group_by_exprs=vs.group_by_cols,
        having_clause=vs.having_clause,
        has_window_func=vs.has_window_func,
        has_compound_set_op=vs.has_compound_set_op,
        has_limit_or_order=vs.has_limit_or_order,
        has_subquery_in_from=vs.has_subquery_in_from,
        sqlglot_ast=sg_ast,
    )


def _is_materialized_view_create(stmt_ast: sqlglot_exp.Create) -> bool:
    props = stmt_ast.args.get("properties")
    if isinstance(props, sqlglot_exp.Properties):
        return any(isinstance(p, sqlglot_exp.MaterializedProperty) for p in props.expressions)
    return False


def _spell_sqlite_in_relation(sql: str, dialect: Dialect) -> str:
    """SQLite reads ``x [NOT] IN name`` -- a table, view, CTE or table-valued
    function call -- as ``x [NOT] IN (SELECT * FROM name)``. Spell it that way,
    so that every reader of the view text (relation discovery, plain-view
    inlining, maintenance routing) sees the relation it reads."""
    if dialect != Dialect.SQLITE:
        return sql
    toks = _tokenize_sql(sql, read="sqlite")
    out: List[str] = []
    cursor = 0
    for i, tok in enumerate(toks[:-1]):
        if tok.token_type != SQLGlotTokenType.IN or tok.start < cursor or toks[i + 1].token_type == SQLGlotTokenType.L_PAREN:
            continue
        last = i + 1
        if last + 2 < len(toks) and toks[last + 1].token_type == SQLGlotTokenType.DOT:
            last += 2
        # A string literal names a relation here; FROM needs it as an identifier.
        name = ".".join(
            '"' + t.text.replace('"', '""') + '"' if t.token_type == SQLGlotTokenType.STRING else sql[t.start : t.end + 1]
            for t in toks[i + 1 : last + 1 : 2]
        )
        if last + 1 < len(toks) and toks[last + 1].token_type == SQLGlotTokenType.L_PAREN:
            end, depth = last + 1, 1
            while depth and end + 1 < len(toks):
                end += 1
                depth += {SQLGlotTokenType.L_PAREN: 1, SQLGlotTokenType.R_PAREN: -1}.get(toks[end].token_type, 0)
            name += _spell_sqlite_in_relation(sql[toks[last + 1].start : toks[end].end + 1], dialect)
            last = end
        out += [sql[cursor : toks[i + 1].start], f"(SELECT * FROM {name})"]
        cursor = toks[last].end + 1
    out.append(sql[cursor:])
    return "".join(out)


def parse_plain_views(
    schema_sql: str,
    dialect: Dialect = Dialect.SQLITE,
) -> Dict[str, str]:
    """Extract plain ``CREATE [OR REPLACE] VIEW ... AS ...`` definitions from a schema SQL script."""
    eff_dialect = dialect if dialect is not None else Dialect.SQLITE
    out: Dict[str, str] = {}
    for raw_part in _split_top_level(schema_sql, ";", dialect=eff_dialect):
        raw_s = raw_part.strip()
        if not raw_s:
            continue
        stmt_s = _strip_sql_comments(raw_s, dialect=eff_dialect).strip()
        if not stmt_s:
            continue
        _refuse_unreadable_unicode_identifiers(stmt_s, eff_dialect)
        v_name = ""
        try:
            stmt_ast = parse_sql_ast(stmt_s, dialect=eff_dialect, allow_command=True)
        except sqlglot.errors.SqlglotError:
            stmt_ast = None
        if (
            stmt_ast is not None
            and isinstance(stmt_ast, sqlglot_exp.Create)
            and (stmt_ast.kind or "").upper() == "VIEW"
            and not _is_materialized_view_create(stmt_ast)
        ):
            target = stmt_ast.this
            if isinstance(target, sqlglot_exp.Schema) and isinstance(target.this, sqlglot_exp.Table):
                v_name = target.this.name
            elif isinstance(target, sqlglot_exp.Table):
                v_name = target.name
        elif eff_dialect == Dialect.POSTGRES:
            # A valid PG plain view whose body sqlglot cannot parse (e.g.
            # `JOIN ... USING (...) AS t`) still needs to be recorded so that
            # referencing it via `inline_plain_views` refuses cleanly instead
            # of silently dropping the plain view from `schema_sql`.
            try:
                v_toks = _tokenize_sql(stmt_s, read=eff_dialect, commands=False)
            except sqlglot.errors.SqlglotError:
                v_toks = []
            idx = 0
            if idx < len(v_toks) and v_toks[idx].token_type == SQLGlotTokenType.CREATE:
                idx += 1
                if (
                    idx + 1 < len(v_toks)
                    and v_toks[idx].text.upper() == "OR"
                    and v_toks[idx + 1].text.upper() == "REPLACE"
                ):
                    idx += 2
                if idx < len(v_toks) and v_toks[idx].text.upper() in ("TEMP", "TEMPORARY"):
                    idx += 1
                if idx < len(v_toks) and v_toks[idx].text.upper() == "RECURSIVE":
                    idx += 1
                if idx < len(v_toks) and v_toks[idx].text.upper() == "VIEW":
                    idx += 1
                    if idx < len(v_toks) and _is_word_or_ident_token(v_toks[idx]):
                        name_tok = v_toks[idx]
                        if (
                            idx + 2 < len(v_toks)
                            and v_toks[idx + 1].token_type == SQLGlotTokenType.DOT
                            and _is_word_or_ident_token(v_toks[idx + 2])
                        ):
                            name_tok = v_toks[idx + 2]
                        v_name = name_tok.text
        if not v_name or v_name.startswith(("__matview_", "__mv_")):
            continue
        out[v_name] = raw_s if eff_dialect == Dialect.MYSQL else stmt_s
    return out


_MAX_PLAIN_VIEW_DEPTH = 16
_MAX_PLAIN_VIEW_EXPANSIONS = 64


def inline_plain_views(
    select_sql: str,
    plain_views: Mapping[str, str],
    *,
    dialect: Dialect = Dialect.SQLITE,
    known_tables: Optional[Set[str]] = None,
    current_schema: Optional[str] = None,
    schemas: Optional[Mapping[str, TableSchema]] = None,
) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
    """Recursively inline referenced plain SQL views into ``select_sql`` as derived subqueries.

    Returns ``(inlined_select_sql, referenced_plain_views)``. When ``select_sql``
    references no plain views, returns ``(select_sql, ())`` verbatim.
    Raises ``ValueError`` on cyclic plain-view references, foreign-schema/database
    references inside a plain view, or excessive nesting.
    """
    if not plain_views:
        return select_sql, ()

    known_low = {t.lower() for t in (known_tables or ())}
    if schemas:
        known_low.update(k.lower() for k in schemas)
    schemas_low: Dict[str, TableSchema] = {k.lower(): v for k, v in (schemas or {}).items()}

    pv_map: Dict[str, Tuple[str, str]] = {}
    for pv_name, pv_sql in plain_views.items():
        low = pv_name.lower()
        # Allow explicit schema-qualified keys (`main.<v>`, `temp.<v>`) as well as unqualified names.
        base_low = low.split(".", 1)[1] if "." in low else low
        if "." not in low and base_low in known_low:
            continue
        if not pv_sql or not pv_sql.strip():
            continue
        pv_map[low] = (pv_name, pv_sql.strip())
    if not pv_map:
        return select_sql, ()

    sg_d = _sqlglot_dialect(dialect)
    try:
        root_ast = parse_sql_ast(select_sql, dialect=dialect).copy()
    except sqlglot.errors.SqlglotError:
        return select_sql, ()

    cur_schema_low = current_schema.lower() if current_schema else None

    pg_source_schemas: Dict[str, str] = {}
    if dialect == Dialect.POSTGRES:
        from .name_binding import _refuse_shadowed_qualified_columns

        if cur_schema_low:
            for t_key in known_low:
                pg_source_schemas[t_key] = cur_schema_low
            for pv_key in pv_map:
                if "." in pv_key:
                    pv_sc, pv_nm = pv_key.split(".", 1)
                    pg_source_schemas.setdefault(pv_nm, pv_sc)
                else:
                    pg_source_schemas.setdefault(pv_key, cur_schema_low)
        _refuse_shadowed_qualified_columns(root_ast, select_sql, pg_source_schemas)

    def _needs_ident_quote(name: str) -> bool:
        # `name` is a raw (unquoted) identifier: anything but a bare ASCII word,
        # including dots and quote characters, is part of the name.
        return _identifier_needs_quotes(name, dialect)

    def _strip_current_schema_qualifiers(expr: sqlglot_exp.Expr) -> None:
        if not cur_schema_low:
            return
        for tbl in expr.find_all(sqlglot_exp.Table):
            if tbl.db and not tbl.catalog and tbl.db.lower() == cur_schema_low:
                tbl.set("db", None)
        for col in expr.find_all(sqlglot_exp.Column):
            if col.db and not col.catalog and col.db.lower() == cur_schema_low:
                col.set("db", None)

    def _is_star_projection(proj: sqlglot_exp.Expr) -> bool:
        return isinstance(proj, sqlglot_exp.Star) or (
            isinstance(proj, sqlglot_exp.Column) and isinstance(proj.this, sqlglot_exp.Star)
        )

    def _subquery_output_columns(sub_expr: sqlglot_exp.Expr) -> Optional[List[str]]:
        inner = sub_expr
        while isinstance(inner, (sqlglot_exp.SetOperation, sqlglot_exp.Subquery)):
            inner = inner.this
        if not isinstance(inner, sqlglot_exp.Select):
            return None
        cols: List[str] = []
        for p in inner.expressions:
            if _is_star_projection(p):
                return None
            nm = p.alias_or_name
            if not nm:
                return None
            cols.append(nm)
        return cols

    def _apply_explicit_view_columns(
        body: sqlglot_exp.Expr, view_name: str, view_cols: Sequence[str]
    ) -> sqlglot_exp.Expr:
        first_sel: sqlglot_exp.Expr = body
        while isinstance(first_sel, (sqlglot_exp.SetOperation, sqlglot_exp.Subquery)):
            first_sel = first_sel.this
        if not isinstance(first_sel, sqlglot_exp.Select):
            raise ValueError(
                f"Plain view {view_name!r} has an explicit column list that cannot be mapped onto its query."
            )
        projs = list(first_sel.expressions)
        if len(projs) == 1 and _is_star_projection(projs[0]):
            from_node = first_sel.args.get("from_") or first_sel.args.get("from")
            joins = first_sel.args.get("joins") or []
            src_cols: Optional[List[str]] = None
            if isinstance(from_node, sqlglot_exp.From) and not joins:
                if isinstance(from_node.this, sqlglot_exp.Table):
                    base_ts = schemas_low.get(from_node.this.name.lower())
                    if base_ts is not None:
                        src_cols = list(base_ts.columns.keys())
                elif isinstance(from_node.this, sqlglot_exp.Subquery):
                    src_cols = _subquery_output_columns(from_node.this)
            if src_cols is not None and len(src_cols) == len(view_cols):
                expanded_projs: List[sqlglot_exp.Expr] = []
                for col_name, alias_name in zip(src_cols, view_cols):
                    expanded_projs.append(
                        sqlglot_exp.alias_(
                            sqlglot_exp.column(col_name, quoted=_needs_ident_quote(col_name)),
                            alias_name,
                            quoted=_needs_ident_quote(alias_name),
                        )
                    )
                first_sel.set("expressions", expanded_projs)
                return body
            raise ValueError(
                f"Plain view {view_name!r} uses SELECT * with an explicit column list whose column count could not be resolved."
            )
        if len(projs) != len(view_cols) or any(_is_star_projection(p) for p in projs):
            raise ValueError(
                f"Plain view {view_name!r} column list length ({len(view_cols)}) does not match its SELECT projection list ({len(projs)})."
            )
        # If the inner SELECT has GROUP BY / HAVING / ORDER BY and any explicit alias
        # differs from its target column name, avoid clobbering aliases referenced by
        # those clauses: wrap in an outer projection over the inner query instead.
        dist_node = first_sel.args.get("distinct")
        has_alias_clauses = any(first_sel.args.get(k) for k in ("group", "having", "order")) or (
            isinstance(dist_node, sqlglot_exp.Distinct) and dist_node.args.get("on") is not None
        )
        alias_would_change = any(
            isinstance(p, sqlglot_exp.Alias) and p.alias and p.alias.lower() != vc.lower()
            for p, vc in zip(projs, view_cols)
        )
        if has_alias_clauses and alias_would_change and isinstance(body, sqlglot_exp.Select):
            inner_names = [p.alias_or_name for p in projs]
            if all(inner_names) and len({n.lower() for n in inner_names}) == len(inner_names):
                wrap_projs = [
                    sqlglot_exp.alias_(
                        sqlglot_exp.column(in_nm, table="__mv_vc", quoted=_needs_ident_quote(in_nm)),
                        vc,
                        quoted=_needs_ident_quote(vc),
                    )
                    for in_nm, vc in zip(inner_names, view_cols)
                ]
                return sqlglot_exp.Select(expressions=wrap_projs).from_(
                    sqlglot_exp.Subquery(
                        this=body,
                        alias=sqlglot_exp.TableAlias(this=sqlglot_exp.to_identifier("__mv_vc")),
                    )
                )
            raise ValueError(
                f"Plain view {view_name!r} renames aliases referenced by GROUP BY/HAVING/ORDER BY with ambiguous projection names."
            )
        renamed: List[sqlglot_exp.Expr] = []
        for proj, alias_name in zip(projs, view_cols):
            base_expr = proj.unalias() if isinstance(proj, sqlglot_exp.Alias) else proj
            renamed.append(
                sqlglot_exp.alias_(
                    base_expr,
                    alias_name,
                    quoted=_needs_ident_quote(alias_name),
                )
            )
        first_sel.set("expressions", renamed)
        return body

    def _parse_plain_view_body(view_name: str, def_sql: str) -> Tuple[sqlglot_exp.Expr, List[str]]:
        if dialect == Dialect.MYSQL:
            _refuse_mysql_executable_comments(def_sql)
        cleaned = _strip_sql_comments(def_sql, dialect=dialect).strip().rstrip(";").strip()
        _refuse_pg_join_using_alias(cleaned, dialect)
        _refuse_pg_numeric_underscores(cleaned, dialect)
        try:
            ast = parse_sql_ast(_spell_sqlite_in_relation(cleaned, dialect), dialect=dialect).copy()
        except sqlglot.errors.SqlglotError as exc:
            raise ValueError(f"Unable to parse plain SQL view {view_name!r}: {def_sql!r}") from exc
        view_cols: List[str] = []
        if isinstance(ast, sqlglot_exp.Create) and (ast.kind or "").upper() == "VIEW":
            if _is_materialized_view_create(ast):
                raise ValueError(f"Materialized view {view_name!r} cannot be inlined as a plain SQL view.")
            target = ast.this
            if isinstance(target, sqlglot_exp.Schema):
                view_cols = [c.name for c in target.expressions if c.name]
            body = ast.expression
        else:
            body = ast
        if not isinstance(body, (sqlglot_exp.Select, sqlglot_exp.SetOperation)):
            raise ValueError(f"Plain SQL view {view_name!r} does not have a SELECT body: {def_sql!r}")
        if dialect == Dialect.POSTGRES:
            from .name_binding import _refuse_shadowed_qualified_columns

            _refuse_shadowed_qualified_columns(body, cleaned, pg_source_schemas)
        _strip_current_schema_qualifiers(body)
        return body, view_cols

    def _is_table_source_position(node: sqlglot_exp.Table) -> bool:
        p = node.parent
        while isinstance(p, sqlglot_exp.Subquery) and not isinstance(
            p.this, (sqlglot_exp.Select, sqlglot_exp.SetOperation)
        ):
            p = p.parent
        return isinstance(p, (sqlglot_exp.From, sqlglot_exp.Join))

    def _strip_enclosing_view_col_db(
        node: sqlglot_exp.Expr, tbl_db_low: str, alias_low: str
    ) -> None:
        enc = node.parent
        while enc is not None and not isinstance(enc, sqlglot_exp.Select):
            enc = enc.parent
        if not isinstance(enc, sqlglot_exp.Select):
            return
        for col in enc.find_all(sqlglot_exp.Column):
            if (
                col.db
                and not col.catalog
                and col.db.lower() == tbl_db_low
                and col.table
                and col.table.lower() == alias_low
            ):
                col.set("db", None)

    def _reject_foreign_table_qualifiers(expr: sqlglot_exp.Expr, view_name: str) -> None:
        for tbl in expr.find_all(sqlglot_exp.Table):
            if tbl.db or tbl.catalog:
                raise ValueError(
                    f"Plain SQL view {view_name!r} references table {tbl.sql(sg_d)!r} outside the "
                    "current schema/database, which is not supported."
                )

    used_views: Dict[str, str] = {}
    expansions = [0]

    def _walk(node: sqlglot_exp.Expr, scope_ctes: FrozenSet[str], active_stack: Tuple[str, ...]) -> None:
        if isinstance(node, (sqlglot_exp.Select, sqlglot_exp.SetOperation)):
            with_node = node.args.get("with_") or node.args.get("with")
            if isinstance(with_node, sqlglot_exp.With):
                is_rec = bool(with_node.args.get("recursive"))
                inner_ctes: Set[str] = set(scope_ctes)
                if is_rec:
                    for cte in with_node.expressions:
                        if isinstance(cte, sqlglot_exp.CTE) and cte.alias:
                            inner_ctes.add(cte.alias.lower())
                for cte in with_node.expressions:
                    if isinstance(cte, sqlglot_exp.CTE):
                        if isinstance(cte.this, sqlglot_exp.Expr):
                            _walk(cte.this, frozenset(inner_ctes), active_stack)
                        if not is_rec and cte.alias:
                            inner_ctes.add(cte.alias.lower())
                frozen_inner = frozenset(inner_ctes)
                for key, val in list(node.args.items()):
                    if key in ("with_", "with"):
                        continue
                    if isinstance(val, sqlglot_exp.Expr):
                        _walk(val, frozen_inner, active_stack)
                    elif isinstance(val, list):
                        for item in list(val):
                            if isinstance(item, sqlglot_exp.Expr):
                                _walk(item, frozen_inner, active_stack)
                return

        if isinstance(node, sqlglot_exp.Table) and _is_table_source_position(node):
            tbl_db = (node.db or "").strip()
            tbl_cat = (node.catalog or "").strip()
            t_low = (node.name or "").lower()
            matched_entry: Optional[Tuple[str, str]] = None
            stack_key = t_low
            if not tbl_cat and t_low and (tbl_db or t_low not in scope_ctes):
                if tbl_db:
                    q_key = f"{tbl_db.lower()}.{t_low}"
                    if q_key in pv_map:
                        matched_entry = pv_map[q_key]
                        stack_key = q_key
                    elif cur_schema_low is not None and tbl_db.lower() == cur_schema_low and t_low in pv_map:
                        matched_entry = pv_map[t_low]
                        stack_key = t_low
                elif t_low in pv_map:
                    matched_entry = pv_map[t_low]
                    stack_key = t_low
            if matched_entry is not None:
                canon_name, raw_def = matched_entry
                unqual_canon = canon_name.split(".", 1)[1] if "." in canon_name else canon_name
                if stack_key in active_stack or (not tbl_db and t_low in active_stack):
                    chain = " -> ".join([*active_stack, canon_name])
                    raise ValueError(f"Cyclic plain SQL view reference detected: {chain}")
                if len(active_stack) >= _MAX_PLAIN_VIEW_DEPTH or expansions[0] >= _MAX_PLAIN_VIEW_EXPANSIONS:
                    raise ValueError(
                        f"Plain SQL view nesting/expansion limit exceeded while resolving {canon_name!r}."
                    )
                expansions[0] += 1
                body, view_cols = _parse_plain_view_body(canon_name, raw_def)
                _walk(body, frozenset(), active_stack + (stack_key,))
                _reject_foreign_table_qualifiers(body, canon_name)
                if view_cols:
                    body = _apply_explicit_view_columns(body, canon_name, view_cols)
                used_views[canon_name] = body.sql(dialect=sg_d).strip()
                existing_alias = node.args.get("alias")
                if isinstance(existing_alias, sqlglot_exp.TableAlias):
                    sub_alias = existing_alias.copy()
                    eff_alias_low = (existing_alias.name or unqual_canon).lower()
                else:
                    id_node = (
                        node.this.copy()
                        if isinstance(node.this, sqlglot_exp.Identifier)
                        else sqlglot_exp.to_identifier(
                            unqual_canon, quoted=_needs_ident_quote(unqual_canon)
                        )
                    )
                    sub_alias = sqlglot_exp.TableAlias(this=id_node)
                    eff_alias_low = unqual_canon.lower()
                if tbl_db:
                    _strip_enclosing_view_col_db(node, tbl_db.lower(), eff_alias_low)
                # Parenthesized joins (`FROM (pv1 a JOIN pv2 b ON ...)`) attach the
                # sibling JOIN list directly to the leading Table node in SQLGlot;
                # walk and preserve those joins so they are never dropped on replace.
                node_joins = node.args.get("joins")
                if isinstance(node_joins, list) and node_joins:
                    for j_item in list(node_joins):
                        if isinstance(j_item, sqlglot_exp.Expr):
                            _walk(j_item, scope_ctes, active_stack)
                subq = sqlglot_exp.Subquery(this=body, alias=sub_alias)
                if isinstance(node_joins, list) and node_joins:
                    subq.set("joins", node_joins)
                    node.replace(subq)
                    return
                # `JOIN (pv)`: the parentheses around a lone table name are redundant, and SQLite does not resolve
                # the alias of a derived table nested in them (`JOIN ((SELECT ..) AS pv) ON pv.id = ..`).
                wrapper = node.parent
                if isinstance(wrapper, sqlglot_exp.Subquery) and wrapper.this is node and not wrapper.args.get("alias"):
                    node = wrapper
                node.replace(subq)
                return

        for _, val in list(node.args.items()):
            if isinstance(val, sqlglot_exp.Expr):
                _walk(val, scope_ctes, active_stack)
            elif isinstance(val, list):
                for item in list(val):
                    if isinstance(item, sqlglot_exp.Expr):
                        _walk(item, scope_ctes, active_stack)

    _walk(root_ast, frozenset(), ())
    if not used_views:
        return select_sql, ()
    inlined_sql = root_ast.sql(dialect=sg_d).strip()
    return inlined_sql, tuple(sorted(used_views.items(), key=lambda kv: kv[0].lower()))


def _parse_single_create_view_stmt(
    stmt_sql: str,
    known_tables: Optional[Set[str]] = None,
    extra_indexes: Sequence[ViewIndexSpec] = (),
    dialect: Dialect = Dialect.SQLITE,
    plain_views: Optional[Mapping[str, str]] = None,
    current_schema: Optional[str] = None,
    schemas: Optional[Mapping[str, TableSchema]] = None,
) -> ViewSpec:
    """Parses a single `CREATE VIEW ... AS SELECT ...` statement into a `ViewSpec` using `sqlglot.parse_one`."""
    if dialect == Dialect.MYSQL:
        _refuse_mysql_executable_comments(stmt_sql)
    clean = _strip_sql_comments(stmt_sql, dialect=dialect).strip().rstrip(";").strip()
    if dialect == Dialect.POSTGRES:
        clean = fold_postgres_unquoted_identifiers(clean)
    clean = parseable_statement_text(clean, dialect)
    _refuse_pg_join_using_alias(clean, dialect)
    _refuse_pg_numeric_underscores(clean, dialect)
    try:
        create_ast = parse_sql_ast(clean, dialect=dialect, allow_command=True)
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(f"Invalid CREATE VIEW syntax: {stmt_sql!r}") from exc

    if not isinstance(create_ast, sqlglot_exp.Create) or (create_ast.kind or "").upper() != "VIEW":
        raise ValueError(f"Invalid CREATE VIEW syntax: {stmt_sql!r}")
    inner_cmd = create_ast.find(sqlglot_exp.Command)
    if inner_cmd is not None:
        raise UnsupportedMaterializedViewError(
            f"The SQL parser could not parse {stmt_sql!r} as {dialect.value} SQL "
            f"(it fell back to an unparsed {inner_cmd.this or 'Command'!r} node). "
            f"Rewrite the statement or expression into standard SQL syntax."
        )

    view_tbl = create_ast.this
    if (
        isinstance(view_tbl, sqlglot_exp.Schema)
        and isinstance(view_tbl.this, sqlglot_exp.Table)
        and view_tbl.this.name
    ):
        col_list = ", ".join(c.name for c in view_tbl.expressions if c.name)
        raise UnsupportedMaterializedViewError(
            f"CREATE VIEW column list on view {view_tbl.this.name!r} ({col_list}) is not supported. "
            "Remedy: alias each output column in the SELECT list (updating any ORDER BY/GROUP BY/HAVING "
            "references to renamed output aliases), or wrap the query as "
            f"CREATE VIEW {view_tbl.this.name} AS SELECT s.<col> AS <alias>, ... FROM (<query>) AS s."
        )
    view_name = view_tbl.name if isinstance(view_tbl, sqlglot_exp.Table) else ""
    if not view_name:
        raise ValueError(f"Invalid CREATE VIEW syntax (missing view name): {stmt_sql!r}")

    query_ast = create_ast.expression
    if not isinstance(query_ast, (sqlglot_exp.Select, sqlglot_exp.SetOperation)):
        raise ValueError(f"View body must start with SELECT or WITH: {stmt_sql!r}")

    sg_d = _sqlglot_dialect(dialect)
    as_tok = _find_top_level_token(clean, (SQLGlotTokenType.ALIAS,), dialect=dialect)
    user_select = clean[as_tok.end + 1 :].strip() if as_tok is not None else query_ast.sql(sg_d).strip()

    raw_select = _spell_sqlite_in_relation(user_select, dialect)
    ref_plain_views: Tuple[Tuple[str, str], ...] = ()
    if plain_views:
        inlined_select, ref_plain_views = inline_plain_views(
            raw_select,
            plain_views,
            dialect=dialect,
            known_tables=known_tables,
            current_schema=current_schema,
            schemas=schemas,
        )
        if ref_plain_views:
            raw_select = inlined_select
    original_select: Optional[str] = None
    if raw_select != user_select:
        original_select = user_select
        query_ast = parse_sql_ast(raw_select, dialect=dialect)

    cte_names, main_select_body, has_cte = _extract_cte_names_and_strip_with(raw_select, dialect=dialect)

    has_window = bool(query_ast.find(sqlglot_exp.Window))
    has_compound = isinstance(query_ast, sqlglot_exp.SetOperation)

    first_select: sqlglot_exp.Expr = query_ast
    while isinstance(first_select, sqlglot_exp.SetOperation):
        first_select = first_select.this
    if not isinstance(first_select, sqlglot_exp.Select):
        if isinstance(first_select, (sqlglot_exp.Paren, sqlglot_exp.Subquery)):
            raise UnsupportedMaterializedViewError(
                f"View {view_name!r}: a set operation whose first arm is parenthesised "
                f"(for example `(A UNION B) UNION C`) is not supported; remove the leading parentheses "
                f"or put the nested set operation on the right-hand side."
            )
        raise ValueError(f"Unable to parse SELECT clause in view {view_name!r}: {raw_select!r}")

    has_limit_or_order = bool(
        query_ast.find(sqlglot_exp.Order, sqlglot_exp.Limit, sqlglot_exp.Offset)
        if has_compound
        else (
            first_select.args.get("order")
            or first_select.args.get("limit")
            or first_select.args.get("offset")
        )
    )

    has_top_distinct = bool(first_select.args.get("distinct"))

    if has_compound:
        _, setop_branches = _extract_set_op_branches_from_ast(query_ast, main_select_body, dialect=dialect)
        first_branch_sql = setop_branches[0] if setop_branches else main_select_body
    else:
        first_branch_sql = _unwrap_outer_parens(main_select_body, dialect=dialect)

    fb_toks = _tokenize_sql(first_branch_sql, read=sg_d)
    fb_depth = 0
    sel_tok_i = -1
    from_tok_i = -1
    where_tok_i = -1
    group_tok_i = -1
    having_tok_i = -1
    trail_tok_i = -1
    for t_i, ftk in enumerate(fb_toks):
        if ftk.token_type == SQLGlotTokenType.L_PAREN:
            fb_depth += 1
        elif ftk.token_type == SQLGlotTokenType.R_PAREN and fb_depth > 0:
            fb_depth -= 1
        elif fb_depth == 0:
            tt = ftk.token_type
            if tt == SQLGlotTokenType.SELECT and sel_tok_i == -1:
                sel_tok_i = t_i
            elif sel_tok_i != -1:
                if tt == SQLGlotTokenType.FROM and from_tok_i == -1:
                    is_distinct_from = (
                        t_i >= 2
                        and fb_toks[t_i - 1].token_type == SQLGlotTokenType.DISTINCT
                        and (
                            fb_toks[t_i - 2].token_type == SQLGlotTokenType.IS
                            or (
                                t_i >= 3
                                and fb_toks[t_i - 2].token_type == SQLGlotTokenType.NOT
                                and fb_toks[t_i - 3].token_type == SQLGlotTokenType.IS
                            )
                        )
                    )
                    if not is_distinct_from:
                        from_tok_i = t_i
                elif tt == SQLGlotTokenType.WHERE and where_tok_i == -1:
                    where_tok_i = t_i
                elif tt == SQLGlotTokenType.GROUP_BY and group_tok_i == -1:
                    group_tok_i = t_i
                elif tt == SQLGlotTokenType.HAVING and having_tok_i == -1:
                    having_tok_i = t_i
                elif tt in (
                    SQLGlotTokenType.WINDOW,
                    SQLGlotTokenType.ORDER_BY,
                    SQLGlotTokenType.LIMIT,
                    SQLGlotTokenType.OFFSET,
                    SQLGlotTokenType.FETCH,
                ) and trail_tok_i == -1:
                    trail_tok_i = t_i

    clause_tok_positions = [
        p for p in (from_tok_i, where_tok_i, group_tok_i, having_tok_i, trail_tok_i) if p != -1
    ]

    def _slice_fb_clause(tok_idx: int) -> str:
        if tok_idx == -1:
            return ""
        c_start = fb_toks[tok_idx].end + 1
        later_pos = [p for p in clause_tok_positions if p > tok_idx]
        c_end = fb_toks[min(later_pos)].start if later_pos else len(first_branch_sql)
        return first_branch_sql[c_start:c_end].strip()

    if sel_tok_i != -1:
        p_start_i = sel_tok_i + 1
        if p_start_i < len(fb_toks) and fb_toks[p_start_i].token_type in (SQLGlotTokenType.DISTINCT, SQLGlotTokenType.ALL):
            is_dist_tok = fb_toks[p_start_i].token_type == SQLGlotTokenType.DISTINCT
            p_start_i += 1
            # PostgreSQL `SELECT DISTINCT ON (expr, ...) ...`: skip past the ON (...) clause.
            if (
                is_dist_tok
                and p_start_i + 1 < len(fb_toks)
                and fb_toks[p_start_i].token_type == SQLGlotTokenType.ON
                and fb_toks[p_start_i + 1].token_type == SQLGlotTokenType.L_PAREN
            ):
                on_depth = 0
                j = p_start_i + 1
                while j < len(fb_toks):
                    if fb_toks[j].token_type == SQLGlotTokenType.L_PAREN:
                        on_depth += 1
                    elif fb_toks[j].token_type == SQLGlotTokenType.R_PAREN:
                        on_depth -= 1
                        if on_depth == 0:
                            p_start_i = j + 1
                            break
                    j += 1
        p_start_char = fb_toks[p_start_i].start if p_start_i < len(fb_toks) else len(first_branch_sql)
        p_end_char = fb_toks[min(clause_tok_positions)].start if clause_tok_positions else len(first_branch_sql)
        proj_list_sql = first_branch_sql[p_start_char:p_end_char].strip()
        raw_proj_items = [p.strip() for p in _split_top_level(proj_list_sql, ",", dialect=dialect) if p.strip()]
    else:
        raw_proj_items = [proj.sql(sg_d) for proj in first_select.expressions]

    select_items = [
        _parse_select_item(raw_p, idx, dialect=dialect)
        for idx, raw_p in enumerate(raw_proj_items)
    ]
    if dialect == Dialect.POSTGRES and len(select_items) > 1:
        # Avoid colliding backing-table column names when an unaliased
        # PostgreSQL function call shares its default name with an explicit
        # alias, a base column, or another unaliased call in the SELECT list.
        is_unaliased_fn_flags = [
            (
                (it.is_aggregate or it.source_col is None)
                and raw_p.strip() == it.raw_expr.strip()
                and it.alias != f"col_{idx}"
            )
            for idx, (raw_p, it) in enumerate(zip(raw_proj_items, select_items))
        ]
        reserved: Set[str] = {
            it.alias.lower()
            for it, is_u in zip(select_items, is_unaliased_fn_flags)
            if not is_u
        }
        seen_aliases: Set[str] = set()
        deduped_items: List[SelectItem] = []
        for idx, (it, is_u) in enumerate(zip(select_items, is_unaliased_fn_flags)):
            al_low = it.alias.lower()
            if is_u and (al_low in seen_aliases or al_low in reserved):
                cand_k = idx
                while f"col_{cand_k}" in seen_aliases or f"col_{cand_k}" in reserved:
                    cand_k += 1
                it = replace(it, alias=f"col_{cand_k}")
                al_low = it.alias.lower()
            seen_aliases.add(al_low)
            deduped_items.append(it)
        select_items = deduped_items

    from_clause = _slice_fb_clause(from_tok_i)
    where_raw = _slice_fb_clause(where_tok_i)
    where_clause = where_raw if where_raw else None
    group_raw = _slice_fb_clause(group_tok_i)
    group_by_cols = [g.strip() for g in _split_top_level(group_raw, ",", dialect=dialect) if g.strip()] if group_raw else []
    having_raw = _slice_fb_clause(having_tok_i)
    having_clause = having_raw if having_raw else None

    joins, has_subquery_in_from = _parse_from_and_joins(from_clause, cte_names, dialect=dialect)
    ref_tables = _extract_all_referenced_tables(raw_select, cte_names, known_tables=known_tables, dialect=dialect)
    cte_lower = {c.lower() for c in cte_names}
    if (
        not has_subquery_in_from
        and joins
        and joins[0].table_name.lower() not in cte_lower
        and not joins[0].table_name.startswith("__mv_")
        and (not known_tables or joins[0].table_name.lower() in known_tables)
    ):
        primary_t = joins[0].table_name
        ref_tables = [primary_t] + [t for t in ref_tables if t.lower() != primary_t.lower()]
        base_table = primary_t
    else:
        base_table = ref_tables[0] if ref_tables else (joins[0].table_name if joins else "unknown_table")

    has_distinct_on = any(
        isinstance(d, sqlglot_exp.Distinct) and d.args.get("on") is not None
        for d in query_ast.find_all(sqlglot_exp.Distinct)
    )
    return ViewSpec(
        view_name=view_name,
        raw_select_sql=raw_select,
        base_table=base_table,
        joins=tuple(joins),
        referenced_tables=tuple(ref_tables),
        select_items=tuple(select_items),
        where_clause=where_clause,
        group_by_cols=tuple(group_by_cols),
        having_clause=having_clause,
        has_cte=has_cte,
        has_window_func=has_window,
        has_compound_set_op=has_compound,
        has_top_level_distinct=has_top_distinct,
        has_distinct_on=has_distinct_on,
        has_limit_or_order=has_limit_or_order,
        has_subquery_in_from=has_subquery_in_from,
        user_indexes=tuple(extra_indexes),
        original_select_sql=original_select,
        referenced_plain_views=ref_plain_views,
    )


def create_view_names(sql: str, dialect: Dialect) -> List[str]:
    """The name each ``CREATE VIEW`` statement of a script gives its view, in order, read the way
    `parse_view_definitions` reads it (comments stripped, PostgreSQL unquoted names folded, a schema
    qualifier dropped). Statements that are not a CREATE VIEW are skipped; they are refused later, by the
    parse of the whole script."""
    clean = _strip_sql_comments(sql, dialect=dialect).strip()
    names: List[str] = []
    for stmt in _split_top_level(clean, ";", dialect=dialect):
        stmt = stmt.strip()
        if not stmt:
            continue
        if dialect == Dialect.POSTGRES:
            stmt = fold_postgres_unquoted_identifiers(stmt)
        stmt = parseable_statement_text(stmt, dialect)
        try:
            ast = parse_sql_ast(stmt, dialect=dialect, allow_command=True)
        except sqlglot.errors.SqlglotError:
            continue
        if isinstance(ast, sqlglot_exp.Create) and (ast.kind or "").upper() == "VIEW":
            target = ast.this
            if isinstance(target, sqlglot_exp.Schema):
                target = target.this
            if isinstance(target, sqlglot_exp.Table) and target.name:
                names.append(target.name)
    return names


def parse_view_definitions(
    view_sql_or_list: Sequence[ViewSpec | str] | ViewSpec | str,
    known_tables: Optional[Set[str]] = None,
    indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
    dialect: Dialect = Dialect.SQLITE,
    plain_views: Optional[Mapping[str, str]] = None,
    current_schema: Optional[str] = None,
    schemas: Optional[Mapping[str, TableSchema]] = None,
) -> List[ViewSpec]:
    """
    Parses one or more CREATE VIEW statements (and optional inline `CREATE [UNIQUE] INDEX`
    statements or programmatic `indexes`) into a list of `ViewSpec` objects.

    Text the SQL tokenizer cannot read (an unterminated literal, or a construct
    it does not know such as a MySQL double-quoted string with a backslash
    escape) is refused with `UnsupportedMaterializedViewError`.
    """
    try:
        return _parse_view_definitions(
            view_sql_or_list, known_tables, indexes, dialect, plain_views, current_schema, schemas
        )
    except sqlglot.errors.TokenError as exc:
        raise UnsupportedMaterializedViewError(
            f"The view definition could not be read as {dialect.value} SQL ({exc}). If the engine accepts "
            f"it, rewrite the construct: for example a double-quoted string literal as a single-quoted one "
            f"('...', with '' for a quote)."
        ) from exc


def _parse_view_definitions(
    view_sql_or_list: Sequence[ViewSpec | str] | ViewSpec | str,
    known_tables: Optional[Set[str]],
    indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]],
    dialect: Dialect,
    plain_views: Optional[Mapping[str, str]],
    current_schema: Optional[str],
    schemas: Optional[Mapping[str, TableSchema]],
) -> List[ViewSpec]:
    raw_inputs: List[ViewSpec | str]
    if isinstance(view_sql_or_list, (str, ViewSpec)):
        raw_inputs = [view_sql_or_list]
    else:
        raw_inputs = list(view_sql_or_list)

    initial_specs: List[ViewSpec] = []
    pending_index_specs: List[ViewIndexSpec] = []

    def _maybe_inline_spec(vs: ViewSpec) -> ViewSpec:
        if not plain_views or vs.referenced_plain_views:
            return vs
        q_vn = quote_sql_identifier(vs.view_name, dialect, allow_qualified=False)
        re_parsed = _parse_single_create_view_stmt(
            f"CREATE VIEW {q_vn} AS {vs.raw_select_sql}",
            known_tables=known_tables,
            extra_indexes=vs.user_indexes,
            dialect=dialect,
            plain_views=plain_views,
            current_schema=current_schema,
            schemas=schemas,
        )
        return re_parsed if re_parsed.referenced_plain_views else vs

    for item in raw_inputs:
        if isinstance(item, ViewSpec):
            initial_specs.append(_maybe_inline_spec(item))
            for av in item.additional_views:
                initial_specs.append(_maybe_inline_spec(av))
            continue
        _refuse_unreadable_unicode_identifiers(item, dialect)
        _refuse_pg_join_using_alias(item, dialect)
        _refuse_pg_numeric_underscores(item, dialect)
        if dialect == Dialect.MYSQL:
            _refuse_mysql_executable_comments(item)
        clean = _strip_sql_comments(item, dialect=dialect).strip()
        stmts = [st.strip() for st in _split_top_level(clean, ";", dialect=dialect) if st.strip()]
        if not stmts:
            raise ValueError(f"Invalid CREATE VIEW syntax: {item!r}")
        for st in stmts:
            st_ast = parse_sql_ast(parseable_statement_text(st, dialect), dialect=dialect)
            if isinstance(st_ast, sqlglot_exp.Create) and (st_ast.kind or "").upper() == "VIEW":
                initial_specs.append(
                    _parse_single_create_view_stmt(
                        st,
                        known_tables=known_tables,
                        dialect=dialect,
                        plain_views=plain_views,
                        current_schema=current_schema,
                        schemas=schemas,
                    )
                )
            elif isinstance(st_ast, sqlglot_exp.Create) and (st_ast.kind or "").upper() == "INDEX":
                pending_index_specs.append(parse_view_index_spec(st, dialect=dialect))
            else:
                raise ValueError(f"Unsupported statement in view definition script: {st!r}")

    if not initial_specs:
        raise ValueError(f"No CREATE VIEW statement found in: {view_sql_or_list!r}")

    if indexes:
        default_v = initial_specs[0].view_name if len(initial_specs) == 1 else None
        for raw_idx in indexes:
            if isinstance(raw_idx, str):
                _refuse_unreadable_unicode_identifiers(raw_idx, dialect)
            pending_index_specs.append(parse_view_index_spec(raw_idx, default_view_name=default_v, dialect=dialect))

    if not pending_index_specs:
        return initial_specs

    by_view_idx: Dict[int, List[ViewIndexSpec]] = {i: list(vs.user_indexes) for i, vs in enumerate(initial_specs)}
    for idx_spec in pending_index_specs:
        if idx_spec.target_view is None and len(initial_specs) == 1:
            by_view_idx[0].append(idx_spec)
            continue
        matched = False
        if idx_spec.target_view is not None:
            t_low = idx_spec.target_view.lower()
            for i, vs in enumerate(initial_specs):
                v_low = vs.view_name.lower()
                v_unpref = v_low[len(DEFAULT_OBJECT_PREFIX) :] if v_low.startswith(DEFAULT_OBJECT_PREFIX) else v_low
                if t_low in {
                    v_low,
                    v_unpref,
                    f"{DEFAULT_OBJECT_PREFIX}{v_unpref}",
                    f"{DEFAULT_OBJECT_PREFIX}store_{v_unpref}",
                    f"__mv_store_{v_unpref}",
                }:
                    by_view_idx[i].append(idx_spec)
                    matched = True
                    break
            if not matched:
                by_view_idx[0].append(idx_spec)
        else:
            for i, vs in enumerate(initial_specs):
                exposed_low = {it.alias.lower() for it in vs.select_items}
                cols_low: Set[str] = set()
                for c in idx_spec.columns:
                    c_s = c.strip()
                    if c_s.lower() in exposed_low:
                        cols_low.add(c_s.lower())
                        continue
                    try:
                        c_ast = _parse_index_col_ast(c_s, dialect)
                        while isinstance(c_ast, (sqlglot_exp.Ordered, sqlglot_exp.Collate, sqlglot_exp.Paren)) and c_ast.this is not None:
                            c_ast = c_ast.this
                        if isinstance(c_ast, sqlglot_exp.Column) and c_ast.name:
                            cols_low.add(c_ast.name.lower())
                        else:
                            for col_n in c_ast.find_all(sqlglot_exp.Column):
                                if col_n.name:
                                    cols_low.add(col_n.name.lower())
                    except sqlglot.errors.SqlglotError:
                        cols_low.add(
                            _unquote_ident(_strip_key_ordering_keywords(c_s, dialect), dialect=dialect).lower()
                        )
                if cols_low and cols_low.issubset(exposed_low):
                    by_view_idx[i].append(idx_spec)
                    matched = True
            if not matched:
                by_view_idx[0].append(idx_spec)

    out_specs: List[ViewSpec] = []
    for i, vs in enumerate(initial_specs):
        out_specs.append(
            ViewSpec(
                view_name=vs.view_name,
                raw_select_sql=vs.raw_select_sql,
                base_table=vs.base_table,
                joins=vs.joins,
                referenced_tables=vs.referenced_tables,
                select_items=vs.select_items,
                where_clause=vs.where_clause,
                group_by_cols=vs.group_by_cols,
                having_clause=vs.having_clause,
                has_cte=vs.has_cte,
                has_window_func=vs.has_window_func,
                has_compound_set_op=vs.has_compound_set_op,
                has_top_level_distinct=vs.has_top_level_distinct,
                has_distinct_on=vs.has_distinct_on,
                has_limit_or_order=vs.has_limit_or_order,
                has_subquery_in_from=vs.has_subquery_in_from,
                user_indexes=tuple(by_view_idx[i]),
                original_select_sql=vs.original_select_sql,
                referenced_plain_views=vs.referenced_plain_views,
            )
        )
    return out_specs


def _strip_key_ordering_keywords(key_spec: str, dialect: Dialect) -> str:
    """`key_spec` without its ASC/DESC and NULLS FIRST/LAST keyword tokens
    (quoted identifiers and literals are kept), trimmed."""
    try:
        toks = _tokenize_sql(key_spec, read=_sqlglot_dialect(dialect))
    except sqlglot.errors.SqlglotError:
        return key_spec.strip()
    drop: Set[int] = set()
    for k, tk in enumerate(toks):
        if tk.token_type in (SQLGlotTokenType.ASC, SQLGlotTokenType.DESC):
            drop.add(k)
        elif (
            _is_keyword_token(tk, "NULLS")
            and k + 1 < len(toks)
            and (_is_keyword_token(toks[k + 1], "FIRST") or _is_keyword_token(toks[k + 1], "LAST"))
        ):
            drop.update((k, k + 1))
    out: List[str] = []
    cursor = 0
    for k in sorted(drop):
        out.append(key_spec[cursor : toks[k].start])
        cursor = toks[k].end + 1
    out.append(key_spec[cursor:])
    return "".join(out).strip()


def parse_view_definition(
    view_sql: str | ViewSpec,
    known_tables: Optional[Set[str]] = None,
    indexes: Optional[Sequence[ViewIndexSpec | str | Sequence[str] | Dict[str, Any]]] = None,
    dialect: Dialect = Dialect.SQLITE,
    plain_views: Optional[Mapping[str, str]] = None,
    current_schema: Optional[str] = None,
    schemas: Optional[Mapping[str, TableSchema]] = None,
) -> ViewSpec:
    """
    Parses a single-view or multi-view SQL script into a `ViewSpec`.
    If the script contains multiple `CREATE VIEW` statements, the first `ViewSpec`
    carries the remaining views in `additional_views` so both `parse_view_definition`
    and `generate_materialized_view` handle multi-view `.sql` files seamlessly.
    """
    specs = parse_view_definitions(
        view_sql,
        known_tables=known_tables,
        indexes=indexes,
        dialect=dialect,
        plain_views=plain_views,
        current_schema=current_schema,
        schemas=schemas,
    )
    if len(specs) == 1:
        return specs[0]
    first = specs[0]
    return ViewSpec(
        view_name=first.view_name,
        raw_select_sql=first.raw_select_sql,
        base_table=first.base_table,
        joins=first.joins,
        referenced_tables=first.referenced_tables,
        select_items=first.select_items,
        where_clause=first.where_clause,
        group_by_cols=first.group_by_cols,
        having_clause=first.having_clause,
        has_cte=first.has_cte,
        has_window_func=first.has_window_func,
        has_compound_set_op=first.has_compound_set_op,
        has_top_level_distinct=first.has_top_level_distinct,
        has_distinct_on=first.has_distinct_on,
        has_limit_or_order=first.has_limit_or_order,
        has_subquery_in_from=first.has_subquery_in_from,
        user_indexes=first.user_indexes,
        additional_views=tuple(specs[1:]),
        original_select_sql=first.original_select_sql,
        referenced_plain_views=first.referenced_plain_views,
    )


def _extract_created_object(stmt: str, dialect: Dialect = Dialect.SQLITE) -> Optional[Tuple[str, str]]:
    """Extracts object type ('trigger', 'view', 'table') and name created by a DDL statement.

    Recognises (on sqlglot tokens, comments ignored, any of `"..."`, `` `...` ``
    and `[...]` quoting) ``CREATE [OR REPLACE] [DEFINER = ...] TRIGGER``,
    ``CREATE [OR REPLACE] [ALGORITHM = ...] [DEFINER = ...] VIEW`` and
    ``CREATE [TEMPORARY] TABLE``, each with optional ``IF NOT EXISTS``; the name
    returned is the unqualified (last) part of the object name.
    """
    toks = _tokenize_sql(stmt, read=_sqlglot_dialect(dialect))
    n = len(toks)
    if not n or not _is_keyword_token(toks[0], "CREATE"):
        return None
    i = 1
    if i + 1 < n and _is_keyword_token(toks[i], "OR") and _is_keyword_token(toks[i + 1], "REPLACE"):
        i += 2
        or_replace = True
    else:
        or_replace = False

    def _skip_assignment(at: int, word: str) -> int:
        # `<word> = <value>`, the value being one run of adjacent tokens
        # (`` `root`@`localhost` ``, `CURRENT_USER`, `MERGE`).
        if not (
            at + 2 < n
            and _is_keyword_token(toks[at], word)
            and toks[at + 1].token_type == SQLGlotTokenType.EQ
        ):
            return at
        at += 2
        while at + 1 < n and toks[at + 1].start == toks[at].end + 1:
            at += 1
        return at + 1

    kind: Optional[str] = None
    if i < n and _is_keyword_token(toks[i], "TEMPORARY"):
        if not or_replace and i + 1 < n and _is_keyword_token(toks[i + 1], "TABLE"):
            kind, i = "table", i + 2
    elif i < n and _is_keyword_token(toks[i], "TABLE") and not or_replace:
        kind, i = "table", i + 1
    else:
        j = _skip_assignment(_skip_assignment(i, "ALGORITHM"), "DEFINER")
        if j < n and _is_keyword_token(toks[j], "VIEW"):
            kind, i = "view", j + 1
        else:
            j = _skip_assignment(i, "DEFINER")
            if j < n and _is_keyword_token(toks[j], "TRIGGER"):
                kind, i = "trigger", j + 1
    if kind is None:
        return None
    if (
        i + 2 < n
        and _is_keyword_token(toks[i], "IF")
        and _is_keyword_token(toks[i + 1], "NOT")
        and _is_keyword_token(toks[i + 2], "EXISTS")
    ):
        i += 3
    if i >= n or not _is_word_or_ident_token(toks[i]):
        return None
    name_tok = toks[i]
    while i + 2 < n and toks[i + 1].token_type == SQLGlotTokenType.DOT and _is_word_or_ident_token(toks[i + 2]):
        i += 2
        name_tok = toks[i]
    return (kind, name_tok.text)

