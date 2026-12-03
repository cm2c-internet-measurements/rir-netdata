"""RIR delegated-extended files → ``numres`` (SPEC.md §4.1)."""

import csv
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import petl

from rir_netdata.addr import from_delegated
from rir_netdata.sources import Tick, ticking

SRC_COLS = ("rir", "cc", "type", "block", "length", "date", "status", "orgid")
OUT_COLS = (*SRC_COLS, "istart", "iend", "prefix", "equiv")
ENCODING = {"encoding": "utf-8", "errors": "replace"}

# Above this share of a file's record lines, duplicates mean a broken file, not a one-off slip.
MAX_DUPLICATE_SHARE = 0.01


class ReconcileError(ValueError):
    """Loaded record counts don't match the file's own summary lines (e.g. truncated download)."""


@dataclass(frozen=True)
class Preamble:
    registry: str
    serial: str
    summary: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Duplicate:
    """A resource (``type``, ``block``) listed on more than one record line; all are dropped."""

    type: str
    block: str
    lines: int


def _is_comment(row: list[str]) -> bool:
    return not row or not row[0] or row[0].startswith("#")


def _is_version(row) -> bool:
    return row[0][:1].isdigit()


def _is_summary(row) -> bool:
    return len(row) > 5 and row[5] == "summary"


def _is_record(row) -> bool:
    return not (_is_comment(row) or _is_version(row) or _is_summary(row))


def read_preamble(path: Path) -> Preamble:
    """Parse the version header and summary lines that precede the records."""
    header, summary = None, {}
    with path.open(newline="", **ENCODING) as fh:
        for row in csv.reader(fh, delimiter="|"):
            if _is_comment(row):
                continue
            if _is_version(row):
                header = row
            elif _is_summary(row):
                summary[row[2]] = int(row[4])
            else:
                break
    if header is None:
        raise ValueError(f"{path}: no version header line")
    return Preamble(registry=header[1], serial=header[2], summary=summary)


def find_duplicates(path: Path) -> tuple[list[Duplicate], int]:
    """Resources listed more than once, in file order, and the number of record lines."""
    with path.open(newline="", **ENCODING) as fh:
        keys = Counter(tuple(r[2:4]) for r in csv.reader(fh, delimiter="|") if _is_record(r))
    dups = [Duplicate(t, b, n) for (t, b), n in keys.items() if n > 1]
    return dups, keys.total()


def _derive(row) -> tuple:
    res = from_delegated(row.type, row.block, int(row.length))
    return (*row, res.istart, res.iend, res.prefix, res.equiv)


def table(path: Path) -> petl.Table:
    """Lazy petl table of ``numres`` rows: records only, extensions dropped, columns derived."""
    return petl.rowmap(
        petl.fromcsv(str(path), delimiter="|", header=list(SRC_COLS), **ENCODING)
        .select(_is_record)
        .cut(*SRC_COLS),
        _derive,
        header=list(OUT_COLS),
    )


def load(
    conn: sqlite3.Connection, path: Path, tick: Tick | None = None
) -> tuple[Preamble, int, list[Duplicate]]:
    """Append one RIR's file to ``numres``; return its preamble, the number of rows loaded and
    the duplicated resources that were dropped.

    Every line of a duplicated resource is dropped, since there's no telling which one is right.
    The summary lines must then account for each duplicated resource once; any other mismatch
    (a truncated download, say) fails, and so do duplicates above ``MAX_DUPLICATE_SHARE``.
    """
    pre = read_preamble(path)
    dups, records = find_duplicates(path)
    dup_lines = sum(d.lines for d in dups)
    if dup_lines > MAX_DUPLICATE_SHARE * records:
        raise ReconcileError(
            f"{pre.registry}: {dup_lines:,} of {records:,} record lines list a resource more "
            f"than once (over {MAX_DUPLICATE_SHARE:.0%})"
        )
    rows = table(path)
    if dups:
        dropped = {(d.type, d.block) for d in dups}
        rows = rows.select(lambda r: (r.type, r.block) not in dropped)
    petl.appenddb(ticking(rows, tick), conn, "numres", commit=False)
    counts = dict(
        conn.execute(
            "SELECT type, count(*) FROM numres WHERE rir = ? GROUP BY type", (pre.registry,)
        ).fetchall()
    )
    if pre.summary and Counter(counts) + Counter(d.type for d in dups) != Counter(pre.summary):
        also = f" (+ {len(dups)} duplicated resources dropped)" if dups else ""
        raise ReconcileError(
            f"{pre.registry}: loaded {counts}{also}, file summary says {pre.summary}"
        )
    return pre, sum(counts.values()), dups
