"""
etl.py — Ingest raw data files into claimguard.db.

Data sources (all in ./data/):
  NCCI PTP edits:  data/ccipra-v322r0-f{1..4}/*.TXT  (tab-delimited, 6 header rows)
  MUE table:       data/practitionerservicesmuetable-*/MCR_MUE_*.csv
  ICD-10-CM:       data/icd10cm-Code Descriptions-2026/icd10cm-order-2026.txt (fixed-width)
"""

import glob
import os
import sqlite3
import sys

import pandas as pd

DB_PATH = os.path.join(os.path.dirname(__file__), "claimguard.db")
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_file(pattern: str) -> str:
    matches = glob.glob(pattern, recursive=True)
    if not matches:
        sys.exit(f"ERROR: Required file not found matching: {pattern}\n"
                 f"  Make sure the data directory is present at: {DATA_DIR}")
    return sorted(matches)[0]


def _require_files(pattern: str) -> list[str]:
    matches = glob.glob(pattern, recursive=True)
    if not matches:
        sys.exit(f"ERROR: No files found matching: {pattern}\n"
                 f"  Make sure the data directory is present at: {DATA_DIR}")
    return sorted(matches)


# ---------------------------------------------------------------------------
# Seed data
# ---------------------------------------------------------------------------

NECESSITY_MAP: dict[str, list[str]] = {
    "29881": ["M23.2", "M23.3", "S83.2"],
    "93000": ["I20", "I21", "I25", "I48", "I49", "R00", "R07.9", "Z01.810"],
    "70450": ["S06", "R51", "G43", "R41.82", "I63"],
    "80061": ["E78", "Z13.220", "I25", "E11"],
    "45378": ["K92.1", "K62.5", "D12", "Z12.11", "K51", "K52.9"],
    "27447": ["M17"],
    "99213": ["ANY"],
    "99214": ["ANY"],
    "20610": ["M17", "M16", "M25.5", "M06", "M05"],
    "71046": ["R05", "R06.02", "J18.9", "R07.9", "J44"],
    "82947": ["E11", "E10", "R73", "Z13.1"],
}

CPT_LABELS: dict[str, str] = {
    "29881": "Knee arthroscopy w/ meniscectomy",
    "93000": "ECG 12-lead",
    "70450": "CT head w/o contrast",
    "80061": "Lipid panel",
    "45378": "Colonoscopy, diagnostic",
    "27447": "Total knee arthroplasty",
    "99213": "Office visit, est. patient (level 3)",
    "99214": "Office visit, est. patient (level 4)",
    "20610": "Major joint aspiration/injection",
    "71046": "Chest X-ray, 2 views",
    "82947": "Glucose, quantitative",
}


# ---------------------------------------------------------------------------
# ETL functions
# ---------------------------------------------------------------------------

def load_icd10(conn: sqlite3.Connection) -> int:
    path = _require_file(os.path.join(DATA_DIR, "icd10cm-Code Descriptions-2026", "icd10cm-order-2026.txt"))
    print(f"  ICD-10-CM: {path}")

    # Fixed-width format:
    #   0-4   : sequence number (5 chars)
    #   5     : space
    #   6-12  : code (7 chars, right-padded)
    #   13    : space
    #   14    : billable flag (0 = header/non-billable, 1 = billable)
    #   15    : space
    #   16-75 : short description (60 chars)
    #   76    : space
    #   77+   : long description
    colspecs = [(0, 5), (6, 13), (14, 15), (16, 76), (77, 200)]
    col_names = ["seq", "code_raw", "billable", "short_desc", "long_desc"]

    df = pd.read_fwf(path, colspecs=colspecs, header=None, names=col_names,
                     dtype=str, encoding="latin-1")
    df.dropna(subset=["code_raw", "billable"], inplace=True)
    df["code"] = df["code_raw"].str.strip()
    df["is_billable"] = pd.to_numeric(df["billable"], errors="coerce").fillna(0).astype(int)
    df["description"] = df["long_desc"].fillna(df["short_desc"]).str.strip()

    # A code is non-billable (category header) if is_billable == 0 in the source file.
    # The source already marks headers with 0 and leaf codes with 1.
    records = df[["code", "description", "is_billable"]].drop_duplicates(subset=["code"])
    records.to_sql("icd10", conn, if_exists="replace", index=False)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_icd10_code ON icd10(code)")
    count = conn.execute("SELECT COUNT(*) FROM icd10").fetchone()[0]
    print(f"    -> {count:,} ICD-10-CM codes loaded")
    return count


def load_mue(conn: sqlite3.Connection) -> int:
    path = _require_file(os.path.join(DATA_DIR, "practitionerservicesmuetable-*", "MCR_MUE_*.csv"))
    print(f"  MUE: {path}")

    # The CSV has two multi-line header rows before real data:
    #   Row 0 (CSV): copyright text (multi-line quoted cell)
    #   Row 1 (CSV): column headers ("HCPCS/\nCPT Code", ...)
    # We skip row 0 and use row 1 as header.
    df = pd.read_csv(path, skiprows=1, header=0, dtype=str, encoding="latin-1")

    # Normalize the header that spans two text-lines
    df.columns = [c.replace("\n", " ").strip() for c in df.columns]

    # Find the code and units columns
    code_col = next((c for c in df.columns if "HCPCS" in c or "CPT" in c), df.columns[0])
    units_col = next((c for c in df.columns if "MUE" in c and "Value" in c), df.columns[1])

    df = df[[code_col, units_col]].copy()
    df.columns = ["code", "max_units"]
    df.dropna(subset=["code"], inplace=True)
    df["code"] = df["code"].str.strip()
    df["max_units"] = pd.to_numeric(df["max_units"], errors="coerce")
    df.dropna(subset=["max_units"], inplace=True)
    df["max_units"] = df["max_units"].astype(int)

    # Remove any rows where the code is not a valid HCPCS/CPT (skip header remnants)
    df = df[df["code"].str.match(r"^[0-9A-Z][0-9A-Z]{4}[A-Z0-9U]?$", na=False)]
    df.drop_duplicates(subset=["code"], inplace=True)
    df.to_sql("mue", conn, if_exists="replace", index=False)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_mue_code ON mue(code)")
    count = conn.execute("SELECT COUNT(*) FROM mue").fetchone()[0]
    print(f"    -> {count:,} MUE entries loaded")
    return count


def load_ptp(conn: sqlite3.Connection) -> int:
    # 4 table files: f1=Surgery, f2=Radiology/Medicine, f3=Anesthesia, f4=E/M
    patterns = [
        os.path.join(DATA_DIR, "ccipra-v322r0-f1", "ccipra-v322r0-f1.TXT"),
        os.path.join(DATA_DIR, "ccipra-v322r0-f2", "ccipra-v322r0-f2.TXT"),
        os.path.join(DATA_DIR, "ccipra-v322r0-f3", "ccipra-v322r0-f3.txt"),
        os.path.join(DATA_DIR, "ccipra-v322r0-f4", "ccipra-v322r0-f4.txt"),
    ]
    paths = []
    for p in patterns:
        matches = glob.glob(p, recursive=False)
        if matches:
            paths.extend(matches)
        else:
            # Try case-insensitive glob
            folder = os.path.dirname(p)
            base = os.path.basename(p).lower()
            for f in os.listdir(folder):
                if f.lower() == base:
                    paths.append(os.path.join(folder, f))

    if not paths:
        sys.exit(f"ERROR: No NCCI PTP files found in {DATA_DIR}/ccipra-v322r0-f*/")

    all_dfs = []
    for path in paths:
        print(f"  PTP: {path}")
        # Tab-delimited, skip first 6 rows (copyright + 2-line header + 3 sub-header rows)
        # Columns: code1, code2, prior_1996, effective, deleted, modifier_indicator, rationale
        df = pd.read_csv(
            path, sep="\t", skiprows=6, header=None,
            names=["code1", "code2", "prior_1996", "effective", "deleted",
                   "modifier_indicator", "rationale"],
            dtype=str, encoding="latin-1", on_bad_lines="skip"
        )
        df.dropna(subset=["code1", "code2"], inplace=True)
        df["code1"] = df["code1"].str.strip()
        df["code2"] = df["code2"].str.strip()
        df["modifier_indicator"] = pd.to_numeric(df["modifier_indicator"], errors="coerce").fillna(9).astype(int)
        df["effective"] = df["effective"].str.strip()
        df["deleted"] = df["deleted"].str.strip()
        # Filter out rows where modifier_indicator == 9 (not applicable) to save space
        df = df[df["modifier_indicator"] != 9]
        all_dfs.append(df[["code1", "code2", "modifier_indicator", "effective", "deleted"]])

    combined = pd.concat(all_dfs, ignore_index=True)
    combined.drop_duplicates(subset=["code1", "code2"], inplace=True)
    combined.to_sql("ptp_edits", conn, if_exists="replace", index=False)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ptp_code1 ON ptp_edits(code1)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ptp_code2 ON ptp_edits(code2)")
    count = conn.execute("SELECT COUNT(*) FROM ptp_edits").fetchone()[0]
    print(f"    -> {count:,} PTP edits loaded")
    return count


def seed_necessity(conn: sqlite3.Connection) -> int:
    rows = []
    for cpt, prefixes in NECESSITY_MAP.items():
        for prefix in prefixes:
            rows.append((cpt, prefix))
    conn.execute("DROP TABLE IF EXISTS necessity_map")
    conn.execute("CREATE TABLE necessity_map (cpt TEXT, icd_prefix TEXT)")
    conn.executemany("INSERT INTO necessity_map VALUES (?, ?)", rows)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_necessity_cpt ON necessity_map(cpt)")
    count = conn.execute("SELECT COUNT(*) FROM necessity_map").fetchone()[0]
    print(f"    -> {count} necessity map entries seeded")
    return count


def seed_cpt_labels(conn: sqlite3.Connection) -> int:
    conn.execute("DROP TABLE IF EXISTS demo_cpt_labels")
    conn.execute("CREATE TABLE demo_cpt_labels (cpt TEXT PRIMARY KEY, label TEXT)")
    conn.executemany("INSERT INTO demo_cpt_labels VALUES (?, ?)", CPT_LABELS.items())
    count = conn.execute("SELECT COUNT(*) FROM demo_cpt_labels").fetchone()[0]
    print(f"    -> {count} CPT labels seeded")
    return count


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print(f"Building {DB_PATH} ...\n")
    conn = sqlite3.connect(DB_PATH)

    print("Loading ICD-10-CM codes …")
    load_icd10(conn)

    print("\nLoading MUE table …")
    load_mue(conn)

    print("\nLoading NCCI PTP edits …")
    load_ptp(conn)

    print("\nSeeding curated tables …")
    seed_necessity(conn)
    seed_cpt_labels(conn)

    conn.commit()
    conn.close()

    print("\nDone. Database written to:", DB_PATH)


if __name__ == "__main__":
    main()
