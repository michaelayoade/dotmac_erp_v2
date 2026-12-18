"""Receipt-safe text for a database or owner error.

The first line of a PostgreSQL error can carry the offending row value (``invalid input syntax for type integer:
"..."``), and the importer receipt is evidence that is kept and shared. So the receipt records structure only:

- SQLSTATE class 22 (data exception): the class, and the column when the server names it;
- SQLSTATE class 23 (integrity violation): the constraint name, else the column name, never the DETAIL line;
- any other SQLSTATE: the class only;
- an error with no SQLSTATE (an owner refusal, an unknown driver): its type name only, plus a ``code`` attribute when
  it is a short machine token. sqlite messages carry no row values, so their first line is kept (unit-test harness).

Callers keep their existing reason prefix ``<what> rejected (<ExceptionType>): ``; the evidence parsers match on
``constraint "<name>"``, which class 23 detail preserves.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_$]{1,63}$")


def _sqlstate(orig: Any) -> str | None:
    for candidate in (
        getattr(orig, "sqlstate", None),
        getattr(getattr(orig, "diag", None), "sqlstate", None),
        getattr(orig, "pgcode", None),
    ):
        if isinstance(candidate, str) and len(candidate) == 5:
            return candidate
    return None


def _diag(orig: Any, field: str) -> str | None:
    value = getattr(getattr(orig, "diag", None), field, None)
    return value if isinstance(value, str) and _IDENTIFIER.match(value) else None


def safe_detail(exc: BaseException) -> str:
    """Structure-only description of ``exc`` (a SQLAlchemy DBAPIError, its ``orig``, or any exception)."""

    orig = getattr(exc, "orig", None)
    if orig is None:
        orig = exc
    state = _sqlstate(orig)
    if state is not None:
        klass = state[:2]
        if klass == "23":
            constraint = _diag(orig, "constraint_name")
            if constraint is not None:
                return f'violates constraint "{constraint}"'
            column = _diag(orig, "column_name")
            if column is not None:
                return f'violates column "{column}"'
            return "integrity violation (SQLSTATE class 23)"
        if klass == "22":
            column = _diag(orig, "column_name")
            suffix = f' column "{column}"' if column is not None else ""
            return f"data exception (SQLSTATE class 22){suffix}"
        return f"SQLSTATE class {klass}"
    if isinstance(orig, sqlite3.Error):
        return (str(orig).splitlines() or [""])[0][:160]
    code = getattr(orig, "code", None)
    if isinstance(code, str) and _TOKEN.match(code):
        return f"code {code}"
    return "no SQLSTATE; message withheld"


__all__ = ["safe_detail"]
