"""Generated SQL whose bind positions the code generator marks itself.

A statement is literal SQL fragments with parameter slots between them. User
view text only ever lives inside a fragment, which is never searched for
markers: a ``%``, ``%s`` or ``?`` in it is SQL, not a placeholder.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, List, Optional, Sequence, Tuple, Union

from .engines import Dialect


@dataclass(frozen=True)
class Param:
    """A slot bound to ``params[index]``."""

    index: int


class Slot(Enum):
    NEXT = "next"  # the next positional parameter (numbered by ``bound_sql``)
    EVERY = "every"  # all parameters, comma separated (``IN (...)`` lists)


# Parameters of a pk-range backfill chunk: pk > lower AND pk <= upper.
CHUNK_LOWER = Param(0)
CHUNK_UPPER = Param(1)


def sqlite_placeholder(index: int) -> str:
    """SQLite's numbered placeholder for ``params[index]``. SQLite's own parser
    binds it, so a generator may also write it into a nested subexpression that
    must read a parameter again."""
    return f"?{index + 1}"


@dataclass(frozen=True)
class BoundSQL:
    parts: Tuple[Union[str, Param, Slot], ...]

    def __format__(self, format_spec: str) -> str:
        raise TypeError("compose BoundSQL with bound_sql(), not with string formatting")

    def render(
        self, dialect: Dialect, params: Sequence[Any] = (), *, escape_percent: Optional[bool] = True
    ) -> Tuple[str, Tuple[Any, ...]]:
        """The DB-API statement and arguments that execute this with ``params``.
        ``escape_percent`` says whether the driver reads ``%%`` as ``%`` (True),
        sends it as written (False), or is unknown (None: a ``%`` is refused)."""
        if Slot.EVERY in self.parts and not params:
            raise ValueError("an every-parameter slot needs at least one parameter")
        if dialect == Dialect.SQLITE:
            every = ", ".join(sqlite_placeholder(i) for i in range(len(params)))
            text = "".join(
                p if isinstance(p, str) else every if p is Slot.EVERY else sqlite_placeholder(_index(p))
                for p in self.parts
            )
            return text, tuple(params)
        # pyformat: a driver %-formats the text only when it is given arguments.
        if all(isinstance(p, str) for p in self.parts):
            if params:
                raise ValueError(f"statement takes no parameters, got {len(params)}")
            return self.substitute(), ()
        out: List[str] = []
        used: List[int] = []
        for part in self.parts:
            if isinstance(part, str):
                if escape_percent is None and "%" in part:
                    raise ValueError(
                        "this database driver is not known to read '%%' as '%', so a statement with parameters "
                        "and a '%' cannot be executed safely; connect with psycopg2, psycopg, PyMySQL or mysqlclient"
                    )
                out.append(part.replace("%", "%%") if escape_percent else part)
                continue
            indexes = range(len(params)) if part is Slot.EVERY else (_index(part),)
            out.append(", ".join("%s" for _ in indexes))
            used.extend(indexes)
        if set(used) != set(range(len(params))):
            raise ValueError(f"statement uses parameters {sorted(set(used))}, got {len(params)}")
        return "".join(out), tuple(params[i] for i in used)

    def execute(
        self, cur: Any, dialect: Dialect, params: Sequence[Any] = (), *, escape_percent: Optional[bool] = True
    ) -> Any:
        text, args = self.render(dialect, params, escape_percent=escape_percent)
        return cur.execute(text, args) if args else cur.execute(text)

    def substitute(self, *expressions: str) -> str:
        """The statement with SQL expressions (procedure variables) in the slots."""
        return "".join(p if isinstance(p, str) else expressions[_index(p)] for p in self.parts)


def _index(part: Union[Param, Slot]) -> int:
    if not isinstance(part, Param):
        raise ValueError(f"{part} has no single parameter")
    return part.index


def bound_sql(*parts: Union[str, Param, Slot, BoundSQL]) -> BoundSQL:
    """Concatenate literal SQL, slots and already bound statements."""
    out: List[Union[str, Param, Slot]] = []
    positional = 0
    if Slot.NEXT in parts and any(isinstance(p, BoundSQL) and any(isinstance(q, Param) for q in p.parts) for p in parts):
        raise ValueError("Slot.NEXT would renumber from 0 beside a statement that already has parameters")
    for part in parts:
        for piece in part.parts if isinstance(part, BoundSQL) else (part,):
            if piece is Slot.NEXT:
                piece = Param(positional)
                positional += 1
            if isinstance(piece, str) and out and isinstance(out[-1], str):
                out[-1] = f"{out[-1]}{piece}"
            else:
                out.append(piece)
    return BoundSQL(tuple(out))
