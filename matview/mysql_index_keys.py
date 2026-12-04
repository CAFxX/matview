"""MySQL/MariaDB index-key widths of the tables a plan creates.

Backing and auxiliary columns carry the exact type of the value they hold
(TEXT stays TEXT, VARCHAR keeps the length the server derives), so a key
over them may exceed what InnoDB can index: TEXT/BLOB/JSON columns cannot be
indexed without a prefix length, and a key's columns may total at most 3072
bytes. A non-unique index only speeds lookups up, so a prefix keeps it exact;
a PRIMARY KEY or UNIQUE key over a prefix would merge distinct values, so such
a plan is reported and the planner chooses another exact strategy instead.

Everything here reads the DDL through the sqlglot AST (no text matching).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import sqlglot
import sqlglot.errors
from sqlglot import expressions as sqlglot_exp

# InnoDB (DYNAMIC/COMPRESSED row formats, the default since MySQL 5.7 and
# MariaDB 10.2): the maximum total length of an index key.
INNODB_MAX_KEY_BYTES = 3072

# Maximum bytes per character of the character sets a collation name starts
# with (a collation is named <charset>_...); unknown sets count as 4 bytes.
_CHARSET_MAXLEN = {
    "binary": 1, "latin1": 1, "latin2": 1, "latin5": 1, "latin7": 1, "ascii": 1, "cp1250": 1,
    "cp1251": 1, "cp1256": 1, "cp1257": 1, "cp850": 1, "cp852": 1, "cp866": 1, "dec8": 1,
    "greek": 1, "hebrew": 1, "hp8": 1, "keybcs2": 1, "koi8r": 1, "koi8u": 1, "macce": 1,
    "macroman": 1, "swe7": 1, "tis620": 1, "armscii8": 1, "geostd8": 1,
    "big5": 2, "gbk": 2, "sjis": 2, "cp932": 2, "euckr": 2, "ucs2": 2, "gb2312": 2,
    "ujis": 3, "eucjpms": 3, "utf8": 3, "utf8mb3": 3,
    "utf8mb4": 4, "utf16": 4, "utf16le": 4, "utf32": 4, "gb18030": 4,
}

_UNINDEXABLE = frozenset(
    {
        sqlglot_exp.DataType.Type.TEXT, sqlglot_exp.DataType.Type.TINYTEXT,
        sqlglot_exp.DataType.Type.MEDIUMTEXT, sqlglot_exp.DataType.Type.LONGTEXT,
        sqlglot_exp.DataType.Type.BLOB, sqlglot_exp.DataType.Type.TINYBLOB,
        sqlglot_exp.DataType.Type.MEDIUMBLOB, sqlglot_exp.DataType.Type.LONGBLOB,
        sqlglot_exp.DataType.Type.JSON, sqlglot_exp.DataType.Type.GEOMETRY,
        sqlglot_exp.DataType.Type.POINT, sqlglot_exp.DataType.Type.LINESTRING,
        sqlglot_exp.DataType.Type.POLYGON,
        sqlglot_exp.DataType.Type.MULTILINESTRING, sqlglot_exp.DataType.Type.MULTIPOLYGON,
    }
)
_CHARACTER = frozenset(
    {
        sqlglot_exp.DataType.Type.VARCHAR, sqlglot_exp.DataType.Type.CHAR,
        sqlglot_exp.DataType.Type.NVARCHAR, sqlglot_exp.DataType.Type.NCHAR,
    }
)
_BINARY = frozenset({sqlglot_exp.DataType.Type.VARBINARY, sqlglot_exp.DataType.Type.BINARY})


@dataclass(frozen=True)
class KeyColumn:
    """Index-relevant facts of one column: its key width in bytes (None when
    the type cannot be indexed without a prefix) and its bytes per character
    (1 for non-character types)."""

    name: str
    width: Optional[int]
    bytes_per_char: int
    prefixable: bool


def _parse(sql: str) -> Optional[sqlglot_exp.Expr]:
    try:
        return sqlglot.parse_one(sql.strip().rstrip(";"), read="mysql")
    except sqlglot.errors.SqlglotError:
        return None


def _ident_name(node: sqlglot_exp.Expr) -> str:
    if isinstance(node, sqlglot_exp.Column):
        return node.name
    if isinstance(node, sqlglot_exp.Identifier):
        return node.this
    return node.name if isinstance(node, sqlglot_exp.Expr) else ""


def _length_arg(dtype: sqlglot_exp.DataType) -> Optional[int]:
    params = dtype.expressions
    if not params:
        return None
    first = params[0]
    lit = first.this if isinstance(first, sqlglot_exp.DataTypeParam) else first
    if not isinstance(lit, sqlglot_exp.Expr):
        return None
    try:
        return int(lit.name)
    except (TypeError, ValueError):
        return None


def _column_charset_maxlen(coldef: sqlglot_exp.ColumnDef, default: int) -> int:
    for c in coldef.constraints:
        kind = c.args.get("kind")
        if isinstance(kind, sqlglot_exp.CharacterSetColumnConstraint):
            return _CHARSET_MAXLEN.get(_ident_name(kind.this).lower(), 4)
        if isinstance(kind, sqlglot_exp.CollateColumnConstraint):
            coll = _ident_name(kind.this).lower()
            return _CHARSET_MAXLEN.get(coll.split("_", 1)[0], 4)
    return default


def _key_column(coldef: sqlglot_exp.ColumnDef) -> KeyColumn:
    name = coldef.name
    dtype = coldef.args.get("kind")
    if not isinstance(dtype, sqlglot_exp.DataType):
        return KeyColumn(name, 8, 1, False)
    t = dtype.this
    if t in _UNINDEXABLE:
        is_char = t in (
            sqlglot_exp.DataType.Type.TEXT, sqlglot_exp.DataType.Type.TINYTEXT,
            sqlglot_exp.DataType.Type.MEDIUMTEXT, sqlglot_exp.DataType.Type.LONGTEXT,
        )
        prefixable = t in (
            sqlglot_exp.DataType.Type.TEXT, sqlglot_exp.DataType.Type.TINYTEXT,
            sqlglot_exp.DataType.Type.MEDIUMTEXT, sqlglot_exp.DataType.Type.LONGTEXT,
            sqlglot_exp.DataType.Type.BLOB, sqlglot_exp.DataType.Type.TINYBLOB,
            sqlglot_exp.DataType.Type.MEDIUMBLOB, sqlglot_exp.DataType.Type.LONGBLOB,
        )
        return KeyColumn(name, None, _column_charset_maxlen(coldef, 4) if is_char else 1, prefixable)
    if t in _CHARACTER:
        mb = _column_charset_maxlen(coldef, 4)
        n = _length_arg(dtype)
        return KeyColumn(name, (n if n is not None else 1) * mb, mb, True)
    if t in _BINARY:
        n = _length_arg(dtype)
        return KeyColumn(name, n if n is not None else 1, 1, True)
    if t in (sqlglot_exp.DataType.Type.DECIMAL, sqlglot_exp.DataType.Type.UDECIMAL):
        return KeyColumn(name, 32, 1, False)
    return KeyColumn(name, 8, 1, False)


def column_key_width(data_type: str, collation: Optional[str] = None) -> Optional[int]:
    """Key width in bytes of a column declared ``data_type`` (with the
    column's collation, if known), or None when it cannot be indexed whole;
    unparsable types count as unindexable (fail closed)."""
    node = _parse(f"CREATE TABLE __mv_w (c {data_type})")
    if not isinstance(node, sqlglot_exp.Create) or not isinstance(node.this, sqlglot_exp.Schema):
        return None
    defs = [e for e in node.this.expressions if isinstance(e, sqlglot_exp.ColumnDef)]
    if not defs:
        return None
    coldef = defs[0]
    has_charset = any(
        isinstance(c.args.get("kind"), (sqlglot_exp.CollateColumnConstraint, sqlglot_exp.CharacterSetColumnConstraint))
        for c in coldef.constraints
    )
    if collation and not has_charset:
        coldef.append("constraints", sqlglot_exp.ColumnConstraint(
            kind=sqlglot_exp.CollateColumnConstraint(this=sqlglot_exp.to_identifier(collation))
        ))
    return _key_column(coldef).width


def table_key_columns(table_ddls: Sequence[str]) -> Dict[str, Dict[str, KeyColumn]]:
    """table name (lower case) -> column name (lower case) -> KeyColumn."""
    out: Dict[str, Dict[str, KeyColumn]] = {}
    for ddl in table_ddls:
        node = _parse(ddl)
        if not isinstance(node, sqlglot_exp.Create) or not isinstance(node.this, sqlglot_exp.Schema):
            continue
        table = node.this.this
        tname = table.name.lower() if isinstance(table, sqlglot_exp.Table) else ""
        cols: Dict[str, KeyColumn] = {}
        for e in node.this.expressions:
            if isinstance(e, sqlglot_exp.ColumnDef):
                cols[e.name.lower()] = _key_column(e)
        out[tname] = cols
    return out


def _unique_keys(table_ddls: Sequence[str]) -> List[Tuple[str, List[str]]]:
    """(table, [column, ...]) of every PRIMARY KEY / UNIQUE key declared inline."""
    keys: List[Tuple[str, List[str]]] = []
    for ddl in table_ddls:
        node = _parse(ddl)
        if not isinstance(node, sqlglot_exp.Create) or not isinstance(node.this, sqlglot_exp.Schema):
            continue
        table = node.this.this
        tname = table.name.lower() if isinstance(table, sqlglot_exp.Table) else ""
        for e in node.this.expressions:
            if isinstance(e, sqlglot_exp.ColumnDef):
                for c in e.constraints:
                    if isinstance(c.args.get("kind"), (sqlglot_exp.PrimaryKeyColumnConstraint, sqlglot_exp.UniqueColumnConstraint)):
                        keys.append((tname, [e.name]))
            elif isinstance(e, sqlglot_exp.PrimaryKey):
                keys.append((tname, [_ident_name(x) for x in e.expressions]))
            elif isinstance(e, sqlglot_exp.UniqueColumnConstraint):
                schema = e.this
                exprs = schema.expressions if isinstance(schema, sqlglot_exp.Schema) else []
                keys.append((tname, [_ident_name(x) for x in exprs]))
    return keys


def _index_ddl_parts(ddl: str) -> Optional[Tuple[bool, sqlglot_exp.Create, str, List[str]]]:
    node = _parse(ddl)
    if not isinstance(node, sqlglot_exp.Create) or str(node.args.get("kind") or "").upper() != "INDEX":
        return None
    index = node.this
    if not isinstance(index, sqlglot_exp.Index):
        return None
    table = index.args.get("table")
    params = index.args.get("params")
    cols = params.args.get("columns") if isinstance(params, sqlglot_exp.IndexParameters) else None
    if not isinstance(table, sqlglot_exp.Table) or not cols:
        return None
    names = []
    for c in cols:
        inner = c.this if isinstance(c, sqlglot_exp.Ordered) else c
        if not isinstance(inner, (sqlglot_exp.Column, sqlglot_exp.Identifier)):
            return None  # an expression or an existing prefix: left as written
        names.append(_ident_name(inner))
    return bool(node.args.get("unique")), node, table.name.lower(), names


def unrepresentable_unique_key(table_ddls: Sequence[str], index_ddls: Sequence[str] = ()) -> Optional[str]:
    """Why a PRIMARY KEY / UNIQUE key of these tables cannot hold its values
    exactly in InnoDB (an unindexable column or more than 3072 bytes), or None."""
    types = table_key_columns(table_ddls)
    keys = _unique_keys(table_ddls)
    for ddl in index_ddls:
        parts = _index_ddl_parts(ddl)
        if parts is not None and parts[0]:
            keys.append((parts[2], parts[3]))
    for tname, cols in keys:
        tcols = types.get(tname, {})
        total = 0
        for c in cols:
            kc = tcols.get(c.lower())
            if kc is None:
                continue
            if kc.width is None:
                return f"unique key ({', '.join(cols)}) of {tname} includes {c}, a TEXT/BLOB/JSON value that InnoDB indexes only by a prefix"
            total += kc.width
        if total > INNODB_MAX_KEY_BYTES:
            return (
                f"unique key ({', '.join(cols)}) of {tname} needs up to {total} bytes, more than the "
                f"{INNODB_MAX_KEY_BYTES}-byte InnoDB key limit"
            )
    return None


def prefix_unindexable_index_ddls(
    table_ddls: Sequence[str], index_ddls: Sequence[str]
) -> Tuple[List[str], List[str]]:
    """Non-unique indexes rewritten with prefix lengths where a column cannot
    be indexed whole (TEXT/BLOB) or the key would exceed 3072 bytes. A prefix
    only makes the index less selective; every lookup still compares the
    stored value itself. Returns (index DDLs, names of the indexes dropped
    because none of their columns can be indexed)."""
    types = table_key_columns(table_ddls)
    out: List[str] = []
    dropped: List[str] = []
    for ddl in index_ddls:
        parts = _index_ddl_parts(ddl)
        if parts is None or parts[0] or parts[2] not in types:
            out.append(ddl)
            continue
        _, node, tname, names = parts
        kcs = [types[tname].get(n.lower()) for n in names]
        if any(k is None for k in kcs):
            out.append(ddl)
            continue
        kcols = [k for k in kcs if k is not None]
        total = sum(k.width or 0 for k in kcols)
        if all(k.width is not None for k in kcols) and total <= INNODB_MAX_KEY_BYTES:
            out.append(ddl)
            continue
        # JSON/spatial columns cannot be in a B-tree index even by a prefix:
        # leave them out (the index only narrows the lookup; the stored value is
        # still compared), and drop an index left without columns.
        keep = [k.width is not None or k.prefixable for k in kcols]
        if not any(keep):
            dropped.append(_ident_name(node.this.this))
            continue
        fixed = sum(k.width or 0 for k in kcols if not k.prefixable)
        variable = [k for k in kcols if k.prefixable]
        if fixed >= INNODB_MAX_KEY_BYTES:
            out.append(ddl)  # no prefix can fix it; the server reports it
            continue
        budget = (INNODB_MAX_KEY_BYTES - fixed) // max(len(variable), 1)
        index = node.this
        params = index.args["params"]
        rendered: List[str] = []
        for col, k, kept in zip(params.args["columns"], kcols, keep):
            if not kept:
                continue
            inner = col.this if isinstance(col, sqlglot_exp.Ordered) else col
            ident = inner.this if isinstance(inner, sqlglot_exp.Column) else inner
            order = " DESC" if isinstance(col, sqlglot_exp.Ordered) and col.args.get("desc") else ""
            if k.prefixable and (k.width is None or k.width > budget):
                chars = max(budget // k.bytes_per_char, 1)
                rendered.append(f"{ident.sql(dialect='mysql')}({chars}){order}")
            else:
                rendered.append(f"{inner.sql(dialect='mysql')}{order}")
        name_sql = index.this.sql(dialect="mysql")
        table_sql = index.args["table"].sql(dialect="mysql")
        out.append(f"CREATE INDEX {name_sql} ON {table_sql} ({', '.join(rendered)});")
    return out, dropped
