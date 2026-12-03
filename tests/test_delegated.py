import sqlite3
from pathlib import Path

import pytest

from rir_netdata import db
from rir_netdata.config import RIRS
from rir_netdata.sources import delegated

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(rir: str) -> Path:
    return FIXTURES / f"delegated-{rir}.txt"


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    db.create_table(c, "numres")
    yield c
    c.close()


def _rows(conn, where="1=1", params=()):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(f"SELECT * FROM numres WHERE {where}", params)]


def test_preamble():
    pre = delegated.read_preamble(_fixture("lacnic"))
    assert pre.registry == "lacnic"
    assert pre.serial == "20261110"
    assert pre.summary == {"asn": 7, "ipv4": 7, "ipv6": 8}


def test_preamble_skips_leading_comments():
    assert delegated.read_preamble(_fixture("apnic")).registry == "apnic"


@pytest.mark.parametrize("rir", RIRS)
def test_every_rir_loads_and_reconciles(conn, rir):
    pre, n, dups = delegated.load(conn, _fixture(rir))
    assert n == sum(pre.summary.values())
    assert dups == []
    rows = _rows(conn)
    assert {r["rir"] for r in rows} == {rir}
    assert not [r for r in rows if r["block"] == "*" or r["status"] == "summary"]
    assert not [r for r in rows if r["rir"][:1].isdigit() or r["rir"].startswith("#")]


def test_all_rirs_into_one_table(conn):
    for rir in RIRS:
        delegated.load(conn, _fixture(rir))
    assert {r[0] for r in conn.execute("SELECT DISTINCT rir FROM numres")} == set(RIRS)


def test_ipv4_record(conn):
    delegated.load(conn, _fixture("lacnic"))
    (r,) = _rows(conn, "block = ?", ("2.152.0.0",))
    assert r == {
        "id": r["id"],
        "rir": "lacnic",
        "cc": "GT",
        "type": "ipv4",
        "block": "2.152.0.0",
        "length": 1024,
        "date": 20260714,
        "status": "allocated",
        "orgid": 71316,
        "istart": 43515904,
        "iend": 43516927,
        "prefix": "2.152.0.0/22",
        "equiv": 4,
    }


def test_non_cidr_ipv4_gets_range_prefix(conn):
    delegated.load(conn, _fixture("arin"))
    (r,) = _rows(conn, "block = ?", ("23.128.1.0",))
    assert r["prefix"] == "23.128.1.0-23.128.3.255"
    assert r["iend"] - r["istart"] + 1 == 768


def test_seven_field_row_has_null_orgid(conn):
    delegated.load(conn, _fixture("lacnic"))
    (r,) = _rows(conn, "block = ?", ("192.135.95.0",))
    assert (r["status"], r["cc"], r["orgid"]) == ("available", "", None)


def test_extension_fields_dropped(conn):
    delegated.load(conn, _fixture("lacnic"))
    (r,) = _rows(conn, "type = 'asn' AND block = '64512'")
    assert (r["orgid"], r["istart"], r["iend"], r["prefix"], r["equiv"]) == (
        99999,
        64512,
        64513,
        "na/asn",
        2,
    )


def test_ipv6_in_slash64_units(conn):
    delegated.load(conn, _fixture("lacnic"))
    (r,) = _rows(conn, "block = ?", ("2001:1200::",))
    assert (r["istart"], r["iend"], r["equiv"]) == (0x2001120000000000, 0x20011200FFFFFFFF, 1)


def test_truncated_file_fails_reconcile(conn, tmp_path):
    lines = _fixture("lacnic").read_text().splitlines()
    truncated = tmp_path / "delegated-lacnic.txt"
    truncated.write_text("\n".join(lines[:-3]) + "\n")
    with pytest.raises(delegated.ReconcileError):
        delegated.load(conn, truncated)


# AFRINIC's 20261203 file: AS328908 both allocated and reserved, counted once in the summary.
CONFLICT = "afrinic|ZZ|asn|1228|1||reserved|\n"


def _with_lines(tmp_path, extra: str, rir: str = "afrinic") -> Path:
    f = tmp_path / f"delegated-{rir}.txt"
    f.write_text(_fixture(rir).read_text() + extra)
    return f


def test_duplicate_resource_dropped_entirely(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(delegated, "MAX_DUPLICATE_SHARE", 0.1)  # the fixture is only 25 lines
    pre, n, dups = delegated.load(conn, _with_lines(tmp_path, CONFLICT))
    assert dups == [delegated.Duplicate("asn", "1228", 2)]
    assert n == sum(pre.summary.values()) - 1
    assert _rows(conn, "type = 'asn' AND block = '1228'") == []
    assert len(_rows(conn, "type = 'asn' AND block = '1229'")) == 1


def test_duplicate_found_across_types_by_start(tmp_path):
    f = _with_lines(tmp_path, "afrinic|ZZ|ipv4|1228|1||reserved|\n" + CONFLICT + CONFLICT)
    dups, records = delegated.find_duplicates(f)
    assert dups == [delegated.Duplicate("asn", "1228", 3)]  # ipv4 "1228" is another resource
    assert records == 27


def test_duplicates_above_threshold_fail(conn, tmp_path):
    with pytest.raises(delegated.ReconcileError, match=r"2 of 25 record lines .*\(over 1%\)"):
        delegated.load(conn, _with_lines(tmp_path, CONFLICT))


def test_duplicate_does_not_excuse_other_mismatches(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(delegated, "MAX_DUPLICATE_SHARE", 0.1)
    extra = CONFLICT + "afrinic|ZZ|asn|99999|1||available|\n"  # not in the summary
    with pytest.raises(delegated.ReconcileError, match="1 duplicated resources dropped"):
        delegated.load(conn, _with_lines(tmp_path, extra))


def test_duplicate_counted_twice_in_summary_fails(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(delegated, "MAX_DUPLICATE_SHARE", 0.1)
    f = _with_lines(tmp_path, CONFLICT)
    f.write_text(f.read_text().replace("afrinic|*|asn|*|6|summary", "afrinic|*|asn|*|7|summary"))
    with pytest.raises(delegated.ReconcileError):
        delegated.load(conn, f)


def test_missing_header_rejected(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("# just a comment\n")
    with pytest.raises(ValueError, match="no version header"):
        delegated.read_preamble(f)
