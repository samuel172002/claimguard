"""
main.py — FastAPI application for ClaimGuard.

Serves:
  POST /api/validate      — run the validation engine
  GET  /api/lookup/icd    — typeahead search over ICD-10-CM
  GET  /api/demo-claims   — 3 preloaded example claims
  GET  /                  — static/index.html
"""

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

from engine import Claim, CptLine, validate

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(__file__)
DB_PATH = os.path.join(BASE_DIR, "claimguard.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = FastAPI(title="ClaimGuard", version="1.0.0")


def _fmt_icd(code: str) -> str:
    """Format raw ICD-10-CM code (no dots) into standard dot notation (e.g. M1711 -> M17.11)."""
    code = code.strip()
    if len(code) > 3:
        return code[:3] + "." + code[3:]
    return code


def _get_conn() -> sqlite3.Connection:
    if not os.path.exists(DB_PATH):
        raise HTTPException(
            status_code=503,
            detail=f"Database not found at {DB_PATH}. Run etl.py first.",
        )
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class CptLineIn(BaseModel):
    code: str
    units: int = 1
    modifiers: list[str] = []

    @field_validator("code")
    @classmethod
    def normalize_code(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("modifiers")
    @classmethod
    def normalize_modifiers(cls, v: list[str]) -> list[str]:
        return [m.strip().upper() for m in v]


class ClaimIn(BaseModel):
    cpt_lines: list[CptLineIn]
    icd_codes: list[str]

    @field_validator("icd_codes")
    @classmethod
    def normalize_icd(cls, v: list[str]) -> list[str]:
        return [c.strip().upper() for c in v]


# ---------------------------------------------------------------------------
# Demo claims
# ---------------------------------------------------------------------------

DEMO_CLAIMS = [
    {
        "name": "Clean claim (low risk)",
        "description": (
            "Knee arthroscopy with a specific, billable meniscus derangement diagnosis at 1 unit. "
            "Expected result: 0 findings, Low risk."
        ),
        "claim": {
            "cpt_lines": [{"code": "29881", "units": 1, "modifiers": []}],
            "icd_codes": ["M23.221"],
        },
    },
    {
        "name": "NCCI conflict + unspecified DX",
        "description": (
            "Diagnostic colonoscopy (45378) billed with a bundled component code (45380, MI=0 PTP edit) "
            "and a vague 'unspecified digestive disease' diagnosis. "
            "Expected: NCCI_PTP high, ICD_UNSPECIFIED medium, NECESSITY_MISMATCH medium."
        ),
        "claim": {
            "cpt_lines": [
                {"code": "45378", "units": 1, "modifiers": []},
                {"code": "45380", "units": 1, "modifiers": []},
            ],
            "icd_codes": ["K92.9"],
        },
    },
    {
        "name": "MUE exceeded + necessity mismatch",
        "description": (
            "Knee arthroscopy billed at 3 units (MUE limit = 1) with a hyperlipidemia diagnosis "
            "that does not support the procedure. "
            "Expected: MUE_EXCEEDED high, NECESSITY_MISMATCH medium, ICD_UNSPECIFIED medium."
        ),
        "claim": {
            "cpt_lines": [{"code": "29881", "units": 3, "modifiers": []}],
            "icd_codes": ["E78.5"],
        },
    },
]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post("/api/validate")
def api_validate(claim_in: ClaimIn) -> dict[str, Any]:
    conn = _get_conn()
    try:
        claim = Claim(
            cpt_lines=[
                CptLine(code=l.code, units=l.units, modifiers=l.modifiers)
                for l in claim_in.cpt_lines
            ],
            icd_codes=claim_in.icd_codes,
        )
        result = validate(conn, claim)
    finally:
        conn.close()

    return {
        "score": result.score,
        "band": result.band,
        "findings": [asdict(f) for f in result.findings],
    }


@app.get("/api/lookup/icd")
def api_lookup_icd(q: str = Query("", min_length=0)) -> list[dict]:
    if not q.strip():
        return []
    conn = _get_conn()
    try:
        term = q.strip().upper()
        # Match by code prefix first, then description substring
        rows = conn.execute(
            """
            SELECT code, description, is_billable FROM icd10
            WHERE (code LIKE ? OR UPPER(description) LIKE ?)
              AND is_billable = 1
            ORDER BY
              CASE WHEN code LIKE ? THEN 0 ELSE 1 END,
              LENGTH(code)
            LIMIT 20
            """,
            (term + "%", "%" + term + "%", term + "%"),
        ).fetchall()
    finally:
        conn.close()
    return [{"code": _fmt_icd(r["code"]), "description": r["description"]} for r in rows]


@app.get("/api/demo-claims")
def api_demo_claims() -> list[dict]:
    return DEMO_CLAIMS


@app.get("/")
def serve_index():
    index = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index):
        raise HTTPException(status_code=404, detail="Frontend not found.")
    return FileResponse(index)


# Mount static files (CSS/JS if ever added)
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
