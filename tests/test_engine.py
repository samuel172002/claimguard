"""
tests/test_engine.py — Unit tests for engine.py.

Uses a tiny in-memory SQLite fixture database instead of claimguard.db.
Each test exercises exactly one rule.
"""

import sqlite3

import pytest

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from engine import (
    Claim,
    CptLine,
    Finding,
    check_duplicate_line,
    check_icd_invalid,
    check_icd_nonbillable,
    check_icd_unspecified,
    check_mue_exceeded,
    check_ncci_ptp,
    check_necessity_mismatch,
    validate,
)


# ---------------------------------------------------------------------------
# Fixture: minimal in-memory DB
# ---------------------------------------------------------------------------

@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE icd10 (code TEXT PRIMARY KEY, description TEXT, is_billable INT);
        CREATE TABLE mue   (code TEXT PRIMARY KEY, max_units INT);
        CREATE TABLE ptp_edits (
            code1 TEXT, code2 TEXT, modifier_indicator INT,
            effective TEXT, deleted TEXT
        );
        CREATE INDEX idx_ptp_code1 ON ptp_edits(code1);
        CREATE INDEX idx_ptp_code2 ON ptp_edits(code2);
        CREATE TABLE necessity_map (cpt TEXT, icd_prefix TEXT);
        CREATE INDEX idx_necessity_cpt ON necessity_map(cpt);

        -- ICD codes (stored without dots, matching raw ICD-10-CM file format)
        INSERT INTO icd10 VALUES ('M17',   'Osteoarthritis of knee',               0);
        INSERT INTO icd10 VALUES ('M1711', 'Primary osteoarthritis, right knee',   1);
        INSERT INTO icd10 VALUES ('M1712', 'Primary osteoarthritis, left knee',    1);
        INSERT INTO icd10 VALUES ('M1719', 'Primary osteoarthritis, other',        1);
        INSERT INTO icd10 VALUES ('R519',  'Headache, unspecified',                1);
        INSERT INTO icd10 VALUES ('S832',  'Tear of meniscus, unspecified',        1);
        INSERT INTO icd10 VALUES ('BOGUS', 'Should not be here',                   1);

        -- MUE
        INSERT INTO mue VALUES ('29881', 1);
        INSERT INTO mue VALUES ('71046', 2);

        -- PTP edits
        INSERT INTO ptp_edits VALUES ('29881', '29875', 0, '20230101', NULL);
        INSERT INTO ptp_edits VALUES ('93000', '99213', 1, '20230101', NULL);

        -- Necessity map
        INSERT INTO necessity_map VALUES ('29881', 'M23.2');
        INSERT INTO necessity_map VALUES ('29881', 'M23.3');
        INSERT INTO necessity_map VALUES ('29881', 'S83.2');
        INSERT INTO necessity_map VALUES ('99213', 'ANY');
    """)
    yield db
    db.close()


# ---------------------------------------------------------------------------
# ICD_INVALID
# ---------------------------------------------------------------------------

def test_icd_invalid_raises_finding(conn):
    claim = Claim(cpt_lines=[], icd_codes=["Z99.999"])
    findings = check_icd_invalid(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "ICD_INVALID"
    assert findings[0].severity == "high"
    assert "Z99.999" in findings[0].message


def test_icd_invalid_no_finding_for_valid_code(conn):
    # With dot notation — engine should normalize M17.11 -> M1711 and find it
    claim = Claim(cpt_lines=[], icd_codes=["M17.11"])
    findings = check_icd_invalid(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# ICD_NONBILLABLE
# ---------------------------------------------------------------------------

def test_icd_nonbillable_raises_for_header(conn):
    claim = Claim(cpt_lines=[], icd_codes=["M17"])
    findings = check_icd_nonbillable(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "ICD_NONBILLABLE"
    assert findings[0].severity == "high"


def test_icd_nonbillable_ok_for_leaf(conn):
    # Dot notation: M17.11 -> M1711 (billable in fixture)
    claim = Claim(cpt_lines=[], icd_codes=["M17.11"])
    findings = check_icd_nonbillable(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# ICD_UNSPECIFIED
# ---------------------------------------------------------------------------

def test_icd_unspecified_raises(conn):
    # R51.9 -> R519 in fixture (has "unspecified" in description)
    claim = Claim(cpt_lines=[], icd_codes=["R51.9"])
    findings = check_icd_unspecified(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "ICD_UNSPECIFIED"
    assert findings[0].severity == "medium"
    assert "unspecified" in findings[0].message.lower()


def test_icd_unspecified_ok_for_specific(conn):
    # M17.11 -> M1711 (not unspecified)
    claim = Claim(cpt_lines=[], icd_codes=["M17.11"])
    findings = check_icd_unspecified(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# NCCI_PTP
# ---------------------------------------------------------------------------

def test_ncci_ptp_mi0_high(conn):
    claim = Claim(
        cpt_lines=[CptLine("29881", 1, []), CptLine("29875", 1, [])],
        icd_codes=[],
    )
    findings = check_ncci_ptp(conn, claim)
    ptp = [f for f in findings if f.rule_id == "NCCI_PTP"]
    assert any(f.severity == "high" for f in ptp), "Expected at least one high-severity PTP finding"


def test_ncci_ptp_mi1_medium_no_modifier(conn):
    claim = Claim(
        cpt_lines=[CptLine("93000", 1, []), CptLine("99213", 1, [])],
        icd_codes=[],
    )
    findings = check_ncci_ptp(conn, claim)
    ptp = [f for f in findings if f.rule_id == "NCCI_PTP"]
    assert any(f.severity == "medium" for f in ptp)


def test_ncci_ptp_mi1_low_with_bypass_modifier(conn):
    claim = Claim(
        cpt_lines=[CptLine("93000", 1, []), CptLine("99213", 1, ["25"])],
        icd_codes=[],
    )
    # 25 is not a bypass modifier for PTP; but 59 is
    findings_no_bypass = check_ncci_ptp(conn, claim)

    claim2 = Claim(
        cpt_lines=[CptLine("93000", 1, []), CptLine("99213", 1, ["59"])],
        icd_codes=[],
    )
    findings_bypass = check_ncci_ptp(conn, claim2)
    ptp_bypass = [f for f in findings_bypass if f.rule_id == "NCCI_PTP"]
    assert any(f.severity == "low" for f in ptp_bypass)


def test_ncci_ptp_no_edit(conn):
    claim = Claim(
        cpt_lines=[CptLine("71046", 1, []), CptLine("80061", 1, [])],
        icd_codes=[],
    )
    findings = check_ncci_ptp(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# MUE_EXCEEDED
# ---------------------------------------------------------------------------

def test_mue_exceeded_raises(conn):
    claim = Claim(
        cpt_lines=[CptLine("29881", 3, [])],
        icd_codes=[],
    )
    findings = check_mue_exceeded(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "MUE_EXCEEDED"
    assert findings[0].severity == "high"
    assert "3" in findings[0].message
    assert "1" in findings[0].message


def test_mue_exceeded_ok_within_limit(conn):
    claim = Claim(cpt_lines=[CptLine("71046", 2, [])], icd_codes=[])
    findings = check_mue_exceeded(conn, claim)
    assert findings == []


def test_mue_not_in_table(conn):
    # Code 99213 not in MUE table — no finding expected
    claim = Claim(cpt_lines=[CptLine("99213", 99, [])], icd_codes=[])
    findings = check_mue_exceeded(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# NECESSITY_MISMATCH
# ---------------------------------------------------------------------------

def test_necessity_mismatch_raises_when_no_match(conn):
    claim = Claim(
        cpt_lines=[CptLine("29881", 1, [])],
        icd_codes=["M17.11"],  # M17 prefix, but 29881 needs M23.2 / M23.3 / S83.2
    )
    findings = check_necessity_mismatch(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "NECESSITY_MISMATCH"
    assert findings[0].severity == "medium"


def test_necessity_mismatch_ok_when_matched(conn):
    # S83.211 normalized -> S83211, prefix S83.2 -> S832; "S83211".startswith("S832") = True
    claim = Claim(
        cpt_lines=[CptLine("29881", 1, [])],
        icd_codes=["S83.211"],
    )
    findings = check_necessity_mismatch(conn, claim)
    assert findings == []


def test_necessity_mismatch_skipped_for_any(conn):
    claim = Claim(
        cpt_lines=[CptLine("99213", 1, [])],
        icd_codes=["Z99.999"],  # ANY — no necessity check
    )
    # Necessity check should be skipped; Z99.999 itself would fail ICD_INVALID
    # but that's a different check
    findings = check_necessity_mismatch(conn, claim)
    assert findings == []


def test_necessity_mismatch_cpt_not_in_map(conn):
    # 80061 not seeded in fixture — should produce no finding
    claim = Claim(cpt_lines=[CptLine("80061", 1, [])], icd_codes=["E11.9"])
    findings = check_necessity_mismatch(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# DUPLICATE_LINE
# ---------------------------------------------------------------------------

def test_duplicate_line_raises(conn):
    claim = Claim(
        cpt_lines=[CptLine("29881", 1, []), CptLine("29881", 1, [])],
        icd_codes=[],
    )
    findings = check_duplicate_line(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "DUPLICATE_LINE"
    assert findings[0].severity == "medium"


def test_duplicate_line_ok_with_different_modifiers(conn):
    claim = Claim(
        cpt_lines=[CptLine("29881", 1, ["LT"]), CptLine("29881", 1, ["RT"])],
        icd_codes=[],
    )
    findings = check_duplicate_line(conn, claim)
    assert findings == []


def test_duplicate_line_ok_single_instance(conn):
    claim = Claim(cpt_lines=[CptLine("29881", 1, [])], icd_codes=[])
    findings = check_duplicate_line(conn, claim)
    assert findings == []


# ---------------------------------------------------------------------------
# Scoring + band
# ---------------------------------------------------------------------------

def test_score_high_band(conn):
    # Two high findings -> score = 80, band = High
    claim = Claim(
        cpt_lines=[CptLine("29881", 3, []), CptLine("29875", 1, [])],
        icd_codes=["ZZZBAD"],
    )
    result = validate(conn, claim)
    assert result.band == "High"
    assert result.score >= 50


def test_score_low_band_clean_claim(conn):
    # M17.11 -> M1711 (valid, billable, specific) + 99213 (ANY necessity) -> clean
    claim = Claim(
        cpt_lines=[CptLine("99213", 1, [])],
        icd_codes=["M17.11"],
    )
    result = validate(conn, claim)
    assert result.band == "Low"
    assert result.score < 20
    assert result.findings == []


def test_score_capped_at_100(conn):
    # Many violations — score must not exceed 100
    claim = Claim(
        cpt_lines=[
            CptLine("29881", 5, []),   # MUE exceeded (high)
            CptLine("29875", 5, []),   # MUE exceeded (high) + PTP (high)
        ],
        icd_codes=["ZZZBAD", "M17", "R51.9"],
    )
    result = validate(conn, claim)
    assert result.score <= 100


# ---------------------------------------------------------------------------
# ICD_INVALID normalization — the four canonical cases
# ---------------------------------------------------------------------------

def test_icd_invalid_fires_for_garbage_code(conn):
    # Completely bogus alphanumeric — must never silently pass
    claim = Claim(cpt_lines=[CptLine("99213", 1, [])], icd_codes=["XXXXX"])
    findings = check_icd_invalid(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "ICD_INVALID"
    assert findings[0].severity == "high"
    assert "XXXXX" in findings[0].message


def test_icd_invalid_fires_for_empty_string(conn):
    # Empty string after strip is not a valid code
    claim = Claim(cpt_lines=[CptLine("99213", 1, [])], icd_codes=[""])
    findings = check_icd_invalid(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "ICD_INVALID"


def test_icd_invalid_fires_for_z99_999(conn):
    # Well-formed but nonexistent code (Z99.999 -> Z99999, not in FY2026 table)
    claim = Claim(cpt_lines=[CptLine("99213", 1, [])], icd_codes=["Z99.999"])
    findings = check_icd_invalid(conn, claim)
    assert len(findings) == 1
    assert findings[0].rule_id == "ICD_INVALID"


def test_icd_invalid_clean_for_m17_11(conn):
    # M17.11 -> M1711 (in fixture, billable=1) — must NOT fire ICD_INVALID
    claim = Claim(cpt_lines=[CptLine("99213", 1, [])], icd_codes=["M17.11"])
    findings = check_icd_invalid(conn, claim)
    assert findings == [], f"Expected no ICD_INVALID for M17.11, got: {findings}"
