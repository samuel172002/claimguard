"""
engine.py — Deterministic claim validation engine.

All checks are pure functions over an sqlite3.Connection.
No external calls, no randomness.
"""

import sqlite3
from dataclasses import dataclass, field
from typing import Literal

# Modifiers that bypass an NCCI PTP edit (column-2 code must carry one)
BYPASS_MODIFIERS = {"59", "XE", "XS", "XP", "XU"}


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class CptLine:
    code: str
    units: int
    modifiers: list[str] = field(default_factory=list)


@dataclass
class Claim:
    cpt_lines: list[CptLine]
    icd_codes: list[str]


@dataclass
class Finding:
    rule_id: str
    severity: Literal["high", "medium", "low"]
    message: str
    evidence: str


@dataclass
class ValidationResult:
    score: int
    band: Literal["Low", "Moderate", "High"]
    findings: list[Finding]


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

_SEVERITY_WEIGHT = {"high": 40, "medium": 15, "low": 5}


def _score(findings: list[Finding]) -> tuple[int, str]:
    raw = sum(_SEVERITY_WEIGHT[f.severity] for f in findings)
    score = min(raw, 100)
    if score >= 50:
        band = "High"
    elif score >= 20:
        band = "Moderate"
    else:
        band = "Low"
    return score, band


# ---------------------------------------------------------------------------
# Rule helpers
# ---------------------------------------------------------------------------

def _norm_icd(code: str) -> str:
    """Strip dots from ICD-10-CM code for DB lookup (DB stores raw format without dots)."""
    return code.replace(".", "").upper()


def _icd_row(conn: sqlite3.Connection, code: str):
    return conn.execute(
        "SELECT code, description, is_billable FROM icd10 WHERE code = ?", (_norm_icd(code),)
    ).fetchone()


def _siblings(conn: sqlite3.Connection, code: str) -> list[tuple]:
    """Return up to 3 billable sibling codes sharing the same 3-char parent."""
    parent = _norm_icd(code)[:3]
    return conn.execute(
        "SELECT code, description FROM icd10 "
        "WHERE code LIKE ? AND is_billable = 1 AND code != ? LIMIT 3",
        (parent + "%", _norm_icd(code)),
    ).fetchall()


def _ptp_row(conn: sqlite3.Connection, col1: str, col2: str):
    return conn.execute(
        "SELECT modifier_indicator, effective, deleted FROM ptp_edits "
        "WHERE code1 = ? AND code2 = ?",
        (col1, col2),
    ).fetchone()


def _mue_row(conn: sqlite3.Connection, code: str):
    return conn.execute(
        "SELECT max_units FROM mue WHERE code = ?", (code,)
    ).fetchone()


def _necessity_prefixes(conn: sqlite3.Connection, cpt: str) -> list[str]:
    rows = conn.execute(
        "SELECT icd_prefix FROM necessity_map WHERE cpt = ?", (cpt,)
    ).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def check_icd_invalid(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    for code in claim.icd_codes:
        row = _icd_row(conn, code)
        if row is None:
            findings.append(Finding(
                rule_id="ICD_INVALID",
                severity="high",
                message=f"ICD-10-CM code '{code}' is not a recognized code.",
                evidence="ICD-10-CM FY2026 code list (icd10cm-order-2026.txt)",
            ))
    return findings


def check_icd_nonbillable(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    for code in claim.icd_codes:
        row = _icd_row(conn, code)
        if row is not None and row[2] == 0:
            findings.append(Finding(
                rule_id="ICD_NONBILLABLE",
                severity="high",
                message=(
                    f"ICD-10-CM code '{code}' ({row[1]}) is a non-billable category "
                    "header. Use a more specific child code."
                ),
                evidence="ICD-10-CM FY2026 code list; billable flag = 0",
            ))
    return findings


def check_icd_unspecified(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    for code in claim.icd_codes:
        row = _icd_row(conn, code)
        if row is None or row[2] == 0:
            continue
        if "unspecified" in row[1].lower():
            siblings = _siblings(conn, code)
            if siblings:
                sib_text = "; ".join(f"{s[0]} – {s[1]}" for s in siblings)
                suggestion = f" More specific alternatives: {sib_text}."
            else:
                suggestion = ""
            findings.append(Finding(
                rule_id="ICD_UNSPECIFIED",
                severity="medium",
                message=(
                    f"ICD-10-CM code '{code}' ({row[1]}) is an 'unspecified' code. "
                    "Payers may downgrade or deny claims with unspecified diagnoses." + suggestion
                ),
                evidence="ICD-10-CM FY2026 code list; description contains 'unspecified'",
            ))
    return findings


def check_ncci_ptp(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    lines = claim.cpt_lines
    for i in range(len(lines)):
        for j in range(i + 1, len(lines)):
            a, b = lines[i], lines[j]
            # Check both directions; CMS defines column1/column2 ordering
            for col1_line, col2_line in [(a, b), (b, a)]:
                row = _ptp_row(conn, col1_line.code, col2_line.code)
                if row is None:
                    continue
                mi, eff, del_ = row
                if mi == 0:
                    findings.append(Finding(
                        rule_id="NCCI_PTP",
                        severity="high",
                        message=(
                            f"CPT {col1_line.code} and {col2_line.code} cannot be billed together "
                            "(modifier indicator = 0). This edit is never bypassable."
                        ),
                        evidence=(
                            f"CMS NCCI PTP edit file; col1={col1_line.code}, "
                            f"col2={col2_line.code}, MI=0, effective={eff}"
                        ),
                    ))
                elif mi == 1:
                    col2_mods = {m.upper() for m in col2_line.modifiers}
                    has_bypass = bool(col2_mods & BYPASS_MODIFIERS)
                    if has_bypass:
                        findings.append(Finding(
                            rule_id="NCCI_PTP",
                            severity="low",
                            message=(
                                f"CPT {col1_line.code} and {col2_line.code} have an NCCI PTP edit "
                                "(MI=1). A bypass modifier is present on the column-2 code — "
                                "ensure documentation supports separate performance."
                            ),
                            evidence=(
                                f"CMS NCCI PTP edit file; col1={col1_line.code}, "
                                f"col2={col2_line.code}, MI=1, effective={eff}"
                            ),
                        ))
                    else:
                        findings.append(Finding(
                            rule_id="NCCI_PTP",
                            severity="medium",
                            message=(
                                f"CPT {col1_line.code} and {col2_line.code} have an NCCI PTP edit "
                                "(MI=1) and no bypass modifier (59/XE/XS/XP/XU) is present on "
                                f"{col2_line.code}. Add a modifier if separately performed and "
                                "document accordingly."
                            ),
                            evidence=(
                                f"CMS NCCI PTP edit file; col1={col1_line.code}, "
                                f"col2={col2_line.code}, MI=1, effective={eff}"
                            ),
                        ))
                # mi == 9 is filtered out during ETL; skip if encountered
    return findings


def check_mue_exceeded(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    for line in claim.cpt_lines:
        row = _mue_row(conn, line.code)
        if row is not None and line.units > row[0]:
            findings.append(Finding(
                rule_id="MUE_EXCEEDED",
                severity="high",
                message=(
                    f"CPT {line.code}: {line.units} unit(s) billed exceeds the "
                    f"Medicare Utilization Edit (MUE) limit of {row[0]} unit(s) per day."
                ),
                evidence=(
                    f"CMS MUE Practitioner Services table effective 07-01-2026; "
                    f"code={line.code}, max_units={row[0]}"
                ),
            ))
    return findings


def check_necessity_mismatch(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    for line in claim.cpt_lines:
        prefixes = _necessity_prefixes(conn, line.code)
        if not prefixes:
            continue  # CPT not in necessity map — no check
        if "ANY" in prefixes:
            continue  # E/M codes or codes with universal acceptance

        matched = any(
            icd.replace(".", "").startswith(prefix.replace(".", ""))
            for icd in claim.icd_codes
            for prefix in prefixes
        )
        if not matched:
            prefix_list = ", ".join(prefixes)
            findings.append(Finding(
                rule_id="NECESSITY_MISMATCH",
                severity="medium",
                message=(
                    f"CPT {line.code}: None of the submitted diagnosis codes support "
                    "medical necessity for this procedure. Accepted diagnosis prefixes: "
                    f"{prefix_list}."
                ),
                evidence=(
                    f"ClaimGuard curated medical necessity map; "
                    f"cpt={line.code}, required_prefixes=[{prefix_list}]"
                ),
            ))
    return findings


def check_duplicate_line(conn: sqlite3.Connection, claim: Claim) -> list[Finding]:
    findings = []
    seen: dict[str, set] = {}
    for line in claim.cpt_lines:
        mod_set = frozenset(m.upper() for m in line.modifiers)
        if line.code not in seen:
            seen[line.code] = {mod_set}
        else:
            if mod_set in seen[line.code]:
                findings.append(Finding(
                    rule_id="DUPLICATE_LINE",
                    severity="medium",
                    message=(
                        f"CPT {line.code} appears more than once with identical modifier set "
                        f"({', '.join(sorted(mod_set)) or 'none'}). "
                        "Duplicate lines are typically denied or consolidated by the payer."
                    ),
                    evidence="ClaimGuard duplicate-line detection; same CPT + modifier combination submitted twice",
                ))
            else:
                seen[line.code].add(mod_set)
    return findings


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

ALL_CHECKS = [
    check_icd_invalid,
    check_icd_nonbillable,
    check_icd_unspecified,
    check_ncci_ptp,
    check_mue_exceeded,
    check_necessity_mismatch,
    check_duplicate_line,
]


def validate(conn: sqlite3.Connection, claim: Claim) -> ValidationResult:
    findings: list[Finding] = []
    for check in ALL_CHECKS:
        findings.extend(check(conn, claim))

    # Deduplicate PTP findings (both-direction check can produce duplicates for same pair)
    seen_ptp: set[tuple] = set()
    deduped = []
    for f in findings:
        if f.rule_id == "NCCI_PTP":
            # Normalize the pair from the evidence string
            key = (frozenset(f.evidence.split(";")[1].strip().split(",")), f.severity)
            if key in seen_ptp:
                continue
            seen_ptp.add(key)
        deduped.append(f)

    score, band = _score(deduped)
    return ValidationResult(score=score, band=band, findings=deduped)
