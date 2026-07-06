# ClaimGuard

> **Pre-submission medical claim denial prevention — fully local, zero external API calls.**

ClaimGuard validates CPT procedure codes and ICD-10-CM diagnosis codes *before* a claim is submitted to insurance, catching the most common denial triggers in real time. Every finding cites its exact CMS data source and is fully deterministic — no LLM, no cloud dependency, no subscription.

---

## Demo

| Clean claim | NCCI conflict + unspecified DX | MUE exceeded + necessity mismatch |
|---|---|---|
| Score **0** · Low risk · 0 findings | Score **70** · High risk · 3 findings | Score **70** · High risk · 3 findings |

Load any of the three prebuilt demo claims from the in-app dropdown to see the engine in action.

---

## What it checks

| Rule | Severity | Description |
|------|----------|-------------|
| `ICD_INVALID` | **High** | ICD-10-CM code not found in the FY2026 code list |
| `ICD_NONBILLABLE` | **High** | Code exists but is a non-billable category header — a more specific child code is required |
| `ICD_UNSPECIFIED` | Medium | Code contains "unspecified" — payers routinely downgrade or deny these; up to 3 more-specific siblings are suggested |
| `NCCI_PTP` | High / Medium / Low | CMS NCCI Procedure-to-Procedure edit: MI=0 → never billable together; MI=1 → requires bypass modifier |
| `MUE_EXCEEDED` | **High** | Units billed exceeds the CMS Medicare Utilization Edit (daily limit) for that code |
| `NECESSITY_MISMATCH` | Medium | No submitted diagnosis code matches any accepted prefix for the procedure |
| `DUPLICATE_LINE` | Medium | Same CPT billed twice with identical modifier set |

**Scoring:** +40 per High · +15 per Medium · +5 per Low · capped at 100  
**Risk bands:** 0–19 = Low · 20–49 = Moderate · 50+ = High

---

## Tech stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.11+, FastAPI, SQLite |
| Frontend | Vanilla HTML/CSS/JS — single file, no build step |
| Data ingestion | Pandas, openpyxl |
| Tests | pytest (27 tests, in-memory fixture DB) |

---

## Setup

### 1. Install Python dependencies

```bash
pip install fastapi uvicorn pandas openpyxl pytest
```

### 2. Download the CMS data files

Create a `data/` directory in the project root and download the following. All files are free from CMS.

#### NCCI Procedure-to-Procedure (PTP) edits

URL: **https://www.cms.gov/medicare/coding-billing/national-correct-coding-initiative-ncci-edits/medicare-ncci-procedure-to-procedure-edits**

Download the four quarterly table files for the current quarter (e.g. Q3 2026):

| File | Save as |
|------|---------|
| Table 1 (Surgery) | `data/ccipra-v322r0-f1/ccipra-v322r0-f1.TXT` |
| Table 2 (Radiology / Medicine) | `data/ccipra-v322r0-f2/ccipra-v322r0-f2.TXT` |
| Table 3 (Anesthesia) | `data/ccipra-v322r0-f3/ccipra-v322r0-f3.txt` |
| Table 4 (E/M) | `data/ccipra-v322r0-f4/ccipra-v322r0-f4.txt` |

The ETL uses a glob pattern (`data/ccipra-v322r0-f*/`) so any version string will work as long as the folder structure is preserved.

#### MUE Practitioner Services table

URL: **https://www.cms.gov/medicare/coding-billing/medicare-utilization-edits-mues/medicare-utilization-edit-files**

Download the CSV for the current effective date and save as:

```
data/practitionerservicesmuetable-effective-07-01-2026/
    MCR_MUE_PractitionerServices_Eff_07-01-2026.csv
```

Again, any version in the glob pattern `data/practitionerservicesmuetable-*/MCR_MUE_*.csv` works.

#### ICD-10-CM FY2026 code list

URL: **https://www.cms.gov/medicare/coding-billing/icd-10-codes/2026-icd-10-cm**

Download the **"Code Descriptions in Tabular Order"** ZIP and extract `icd10cm-order-2026.txt` to:

```
data/icd10cm-Code Descriptions-2026/icd10cm-order-2026.txt
```

### 3. Build the database

```bash
python etl.py
```

Expected output:

```
Building claimguard.db ...

Loading ICD-10-CM codes ...
  -> 98,186 ICD-10-CM codes loaded

Loading MUE table ...
  -> 15,162 MUE entries loaded

Loading NCCI PTP edits ...
  -> 2,247,838 PTP edits loaded

Seeding curated tables ...
  -> 43 necessity map entries seeded
  -> 11 CPT labels seeded

Done. Database written to: claimguard.db
```

### 4. Run the tests

```bash
python -m pytest tests/ -v
```

All 27 tests should pass. The test suite uses an in-memory SQLite fixture — no dependency on `claimguard.db`.

### 5. Start the server

```bash
python -m uvicorn main:app --reload
```

Open **http://127.0.0.1:8000** in your browser.

---

## Project structure

```
claimguard/
├── etl.py              Data ingestion → claimguard.db
├── engine.py           Deterministic validation engine (7 rules)
├── main.py             FastAPI application (4 routes)
├── static/
│   └── index.html      Single-page UI (no build step)
├── tests/
│   ├── __init__.py
│   └── test_engine.py  27 pytest unit tests (in-memory fixture DB)
├── .gitignore
└── README.md

data/                   ← not committed; download from CMS (see above)
claimguard.db           ← not committed; built by etl.py
```

---

## API reference

### `POST /api/validate`

Validate a claim and return findings.

**Request body:**
```json
{
  "cpt_lines": [
    { "code": "29881", "units": 1, "modifiers": ["59"] }
  ],
  "icd_codes": ["M23.221"]
}
```

**Response:**
```json
{
  "score": 0,
  "band": "Low",
  "findings": []
}
```

A finding object:
```json
{
  "rule_id": "NCCI_PTP",
  "severity": "high",
  "message": "CPT 29875 and 29881 cannot be billed together (modifier indicator = 0)...",
  "evidence": "CMS NCCI PTP edit file; col1=29875, col2=29881, MI=0, effective=20230101"
}
```

### `GET /api/lookup/icd?q=<term>`

Typeahead search over the ICD-10-CM table. Returns up to 20 billable codes matching by code prefix or description substring. Codes are returned in standard dot notation (e.g. `M23.221`).

### `GET /api/demo-claims`

Returns the three preloaded example claims used by the in-app dropdown.

### `GET /`

Serves `static/index.html`.

---

## How the engine works

```
POST /api/validate
       │
       ▼
  ClaimIn (Pydantic)       ← strips whitespace, uppercases ICD + CPT
       │
       ▼
  engine.validate()
       │
       ├─ check_icd_invalid()       → ICD10 table lookup (codes stored sans dots)
       ├─ check_icd_nonbillable()   → is_billable == 0
       ├─ check_icd_unspecified()   → description LIKE '%unspecified%'
       ├─ check_ncci_ptp()          → ptp_edits table, both code directions
       ├─ check_mue_exceeded()      → mue table, units > max_units
       ├─ check_necessity_mismatch()→ necessity_map prefix match
       └─ check_duplicate_line()    → same CPT + modifier set seen twice
       │
       ▼
  score = Σ(weights), capped 100
  band  = Low | Moderate | High
       │
       ▼
  { score, band, findings[] }
```

**ICD-10-CM code normalization:** The CMS source file stores codes without dots (`M23221`). The engine's `_norm_icd()` strips dots from user input before every DB lookup, so both `M23.221` and `M23221` resolve correctly.

---

## Seed data: curated medical necessity map

The `necessity_map` table is seeded at ETL time with procedure → acceptable diagnosis prefix pairs. A claim satisfies necessity if at least one submitted ICD code starts with any accepted prefix (after dot normalization).

| CPT | Procedure | Accepted ICD-10 prefixes |
|-----|-----------|--------------------------|
| 29881 | Knee arthroscopy w/ meniscectomy | M23.2, M23.3, S83.2 |
| 93000 | ECG 12-lead | I20, I21, I25, I48, I49, R00, R07.9, Z01.810 |
| 70450 | CT head w/o contrast | S06, R51, G43, R41.82, I63 |
| 80061 | Lipid panel | E78, Z13.220, I25, E11 |
| 45378 | Colonoscopy, diagnostic | K92.1, K62.5, D12, Z12.11, K51, K52.9 |
| 27447 | Total knee arthroplasty | M17 |
| 99213/99214 | Office visit, est. patient | ANY (E/M codes skip necessity check) |
| 20610 | Major joint aspiration/injection | M17, M16, M25.5, M06, M05 |
| 71046 | Chest X-ray, 2 views | R05, R06.02, J18.9, R07.9, J44 |
| 82947 | Glucose, quantitative | E11, E10, R73, Z13.1 |

---

## Test inputs

Use these in the claim builder to exercise individual rules:

| Rule to trigger | CPT | Units | Modifiers | ICD |
|----------------|-----|-------|-----------|-----|
| `ICD_INVALID` | 99213 | 1 | — | `XXXXX` |
| `ICD_NONBILLABLE` | 99213 | 1 | — | `M17` |
| `ICD_UNSPECIFIED` | 93000 | 1 | — | `I25.9` |
| `NCCI_PTP` (MI=0, never) | 29881 + 29875 | 1 each | — | M23.221 |
| `NCCI_PTP` (MI=1, needs modifier) | 93000 + 99213 | 1 each | — | I25.10 |
| `NCCI_PTP` (MI=1, bypass present) | 93000 + 99213 | 1 each | `25` on 99213 | I25.10 |
| `MUE_EXCEEDED` | 29881 | **2** | — | M23.221 |
| `NECESSITY_MISMATCH` | 27447 | 1 | — | `E11.9` |
| `DUPLICATE_LINE` | 29881 × 2 | 1 each | — (identical) | M23.221 |
| All at once → score 100 | 29881 + 29875 | 3 each | — | `M17` + `XXXXX` |

---

## Data sources

| Source | Publisher | URL |
|--------|-----------|-----|
| NCCI PTP edit tables v32.2 | CMS | https://www.cms.gov/medicare/coding-billing/national-correct-coding-initiative-ncci-edits |
| MUE Practitioner Services, eff. 07-01-2026 | CMS | https://www.cms.gov/medicare/coding-billing/medicare-utilization-edits-mues |
| ICD-10-CM FY2026 code list | CMS | https://www.cms.gov/medicare/coding-billing/icd-10-codes/2026-icd-10-cm |

All source files are published by the Centers for Medicare & Medicaid Services (CMS) and are freely available. CPT codes are copyright American Medical Association.

---

## Demo script (2-minute video)

**Setup** *(before recording)*: DB built, server running, browser open at `localhost:8000`.

**[0:00 – 0:20] The problem**
> "Every year, U.S. providers lose billions of dollars to claim denials — most of which are preventable. ClaimGuard catches the most common denial triggers before the claim ever leaves your system."

**[0:20 – 0:45] Demo 1 — Clean claim**
Load *"Clean claim (low risk)"* → Validate.
> "A knee arthroscopy for a confirmed meniscus derangement, billed at one unit with a specific billable diagnosis. The engine checks all seven rules across 2.2 million NCCI edits and 98,000 ICD codes — score zero, green band, ready to submit."

**[0:45 – 1:15] Demo 2 — NCCI conflict + unspecified diagnosis**
Load *"NCCI conflict + unspecified DX"* → Validate. Expand the NCCI_PTP evidence.
> "Two colonoscopy codes that CMS says can never be billed together — High severity. The diagnosis is 'unspecified' — Medium severity, because payers routinely downgrade vague codes. And the diagnosis doesn't clinically support a colonoscopy — another Medium. Score 70, High risk. Every finding cites the exact CMS source file and edit parameters."

**[1:15 – 1:45] Demo 3 — MUE exceeded + necessity mismatch**
Load *"MUE exceeded + necessity mismatch"* → Validate.
> "Knee arthroscopy billed at three units — the Medicare Utilization Edit allows one per day. The diagnosis is hyperlipidemia, which has nothing to do with a knee scope. Both caught before submission."

**[1:45 – 2:00] Typeahead + close**
Clear the claim, type "M23" in the diagnosis field.
> "Clinicians can search by code or description. Everything runs locally — no data leaves the building, no API keys, no subscriptions. Just fast, deterministic denial prevention at the point of entry."

---

## License

MIT — see [LICENSE](LICENSE) for details.  
CPT codes are copyright © American Medical Association. All rights reserved.
