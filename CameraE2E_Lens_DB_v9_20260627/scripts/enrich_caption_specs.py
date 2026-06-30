#!/usr/bin/env python3
"""Apply caption-level optical specs to a CameraE2E lens patent DB.

Some patent rows, especially Largan mobile lenses, disclose f, Fno, and HFOV
in the table caption while the normalized variable-distance CSV is empty.  The
base CameraE2E builder then falls back to paraxial/proxy estimates, which can
produce unusable f-numbers.  This post-process keeps explicit variable-distance
rows untouched and only replaces proxy/paraxial rows when the caption provides
clear values.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


WAVELENGTH_NM = 550.0
COC_DIAMETER_M = 10e-6


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--source-sqlite", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    caption_specs = load_caption_specs(args.source_sqlite)
    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row

    updates: list[dict[str, Any]] = []
    for row in con.execute("SELECT * FROM simulation_results ORDER BY simulation_id"):
        prescription_id = int(str(row["lens_id"]).lstrip("p"))
        spec = caption_specs.get(prescription_id)
        if spec is None or spec.get("focal_length_mm") is None or spec.get("f_number") is None:
            continue
        if not should_update(row, spec):
            continue
        apply_update(con, row, spec)
        updates.append(
            {
                "simulation_id": row["simulation_id"],
                "company": row["company"],
                "publication_number": row["publication_number"],
                "configuration": row["configuration"],
                "old_focal_length_mm": row["focal_length_mm"],
                "new_focal_length_mm": spec["focal_length_mm"],
                "old_f_number": row["f_number"],
                "new_f_number": spec["f_number"],
                "half_field_deg": spec.get("half_field_deg"),
            }
        )

    summary = computed_summary(con)
    con.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        ("summary", json.dumps(summary, sort_keys=True)),
    )
    con.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        (
            "caption_enrichment",
            json.dumps(
                {
                    "applied_at": datetime.now(timezone.utc).isoformat(),
                    "source_sqlite": str(args.source_sqlite),
                    "updated_rows": len(updates),
                    "updates": updates,
                    "policy": (
                        "Only non-variable-distance proxy/paraxial rows were updated "
                        "from captions containing explicit f and Fno values."
                    ),
                },
                sort_keys=True,
            ),
        ),
    )
    con.commit()
    con.close()
    print(json.dumps({"updated_rows": len(updates), "summary": summary}, indent=2, sort_keys=True))
    return 0


def load_caption_specs(source_sqlite: Path) -> dict[int, dict[str, float]]:
    con = sqlite3.connect(source_sqlite)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT id, caption FROM simulation_prescriptions").fetchall()
    finally:
        con.close()

    specs: dict[int, dict[str, float]] = {}
    for row in rows:
        caption = str(row["caption"] or "")
        focal = first_number(
            caption,
            [
                r"(?<![A-Za-z])f\s*=\s*([-+]?\d+(?:\.\d+)?)\s*(?:mm)?\b",
                r"focal\s+length\s*[:=]\s*([-+]?\d+(?:\.\d+)?)\s*(?:mm)?\b",
            ],
        )
        f_number = first_number(
            caption,
            [
                r"\bF\s*no\.?\s*=\s*([-+]?\d+(?:\.\d+)?)\b",
                r"\bfNO\s*=\s*([-+]?\d+(?:\.\d+)?)\b",
                r"\bFNO\s*=\s*([-+]?\d+(?:\.\d+)?)\b",
                r"\bF-number\s*[:=]\s*([-+]?\d+(?:\.\d+)?)\b",
            ],
        )
        half_field = first_number(
            caption,
            [
                r"\bHFOV\s*=\s*([-+]?\d+(?:\.\d+)?)\s*(?:deg|degrees?)?\b",
                r"\bhalf\s+field(?:\s+angle)?\s*[:=]\s*([-+]?\d+(?:\.\d+)?)\s*(?:deg|degrees?)?\b",
            ],
        )
        if focal is not None or f_number is not None or half_field is not None:
            specs[int(row["id"])] = {
                "focal_length_mm": focal,
                "f_number": f_number,
                "half_field_deg": half_field,
            }
    return specs


def first_number(text: str, patterns: list[str]) -> float | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            value = float(match.group(1))
            if math.isfinite(value) and value > 0:
                return value
    return None


def should_update(row: sqlite3.Row, spec: dict[str, float]) -> bool:
    focal_source = str(row["focal_length_source"] or "")
    f_number_source = str(row["f_number_source"] or "")
    if focal_source.startswith("variable_distance:") and f_number_source.startswith("variable_distance:"):
        return False
    if "proxy:" in f_number_source or focal_source.startswith("paraxial_matrix:"):
        return True

    old_focal = row["focal_length_mm"]
    old_fno = row["f_number"]
    new_focal = spec["focal_length_mm"]
    new_fno = spec["f_number"]
    if old_fno is None or old_fno < 0.7 or old_fno > 64.0:
        return True
    if old_focal is None:
        return True
    focal_delta = abs(float(old_focal) - new_focal) / max(abs(new_focal), 1e-12)
    fno_delta = abs(float(old_fno) - new_fno) / max(abs(new_fno), 1e-12)
    return focal_delta > 0.05 or fno_delta > 0.05


def apply_update(con: sqlite3.Connection, row: sqlite3.Row, spec: dict[str, float]) -> None:
    focal_length = float(spec["focal_length_mm"])
    f_number = float(spec["f_number"])
    half_field = spec.get("half_field_deg")
    image_height = (
        focal_length * math.tan(math.radians(float(half_field)))
        if half_field is not None
        else row["image_height_mm"]
    )
    aperture = focal_length / f_number
    optics = json.loads(str(row["optics_json"] or "{}"))
    optics["focal_length_m"] = focal_length / 1000.0
    optics["nominal_focal_length_m"] = focal_length / 1000.0
    optics["f_number"] = f_number
    if half_field is not None:
        optics["max_fov_deg"] = float(half_field) * 2.0
    lens_patent = dict(optics.get("lens_patent", {}))
    lens_patent.update(
        {
            "caption_specs_applied": True,
            "focal_length_source": "caption:f",
            "f_number_source": "caption:fno",
        }
    )
    if half_field is not None:
        lens_patent["field_source"] = "caption:hfov"
    optics["lens_patent"] = lens_patent

    notes = split_notes(row["notes"])
    notes.append("caption optical specs applied")
    if row["focal_length_source"]:
        notes.append(f"previous focal_length_source={row['focal_length_source']}")
    if row["f_number_source"]:
        notes.append(f"previous f_number_source={row['f_number_source']}")

    con.execute(
        """
        UPDATE simulation_results
        SET simulation_status = ?,
            simulation_model = ?,
            focal_length_mm = ?,
            focal_length_source = ?,
            f_number = ?,
            f_number_source = ?,
            aperture_diameter_mm = ?,
            aperture_source = ?,
            image_height_mm = ?,
            half_field_deg = ?,
            field_of_view_deg = ?,
            field_source = ?,
            airy_disk_diameter_um_550 = ?,
            diffraction_cutoff_lpmm_550 = ?,
            hyperfocal_m_coc_10um = ?,
            dof_m_at_1m_coc_10um = ?,
            optics_json = ?,
            notes = ?
        WHERE simulation_id = ?
        """,
        (
            "camerae2e_ready",
            "caption_proxy",
            focal_length,
            "caption:f",
            f_number,
            "caption:fno",
            aperture,
            "derived:caption_f/caption_fno",
            image_height,
            half_field,
            None if half_field is None else float(half_field) * 2.0,
            "" if half_field is None else "caption:hfov",
            airy_disk_diameter_um(f_number),
            diffraction_cutoff_lpmm(f_number),
            hyperfocal_m(focal_length, f_number),
            dof_at_1m(focal_length, f_number),
            json.dumps(optics, sort_keys=True),
            "; ".join(dict.fromkeys(notes)),
            row["simulation_id"],
        ),
    )


def split_notes(value: Any) -> list[str]:
    return [note.strip() for note in str(value or "").split(";") if note.strip()]


def airy_disk_diameter_um(f_number: float) -> float:
    return 2.44 * f_number * (WAVELENGTH_NM * 1e-3)


def diffraction_cutoff_lpmm(f_number: float) -> float:
    return 1.0 / ((WAVELENGTH_NM * 1e-6) * f_number)


def hyperfocal_m(focal_length_mm: float, f_number: float) -> float:
    focal_length_m = focal_length_mm / 1000.0
    return (focal_length_m * focal_length_m) / (f_number * COC_DIAMETER_M) + focal_length_m


def dof_at_1m(focal_length_mm: float, f_number: float) -> float:
    focal_length_m = focal_length_mm / 1000.0
    return (2.0 * f_number * COC_DIAMETER_M) / max(focal_length_m * focal_length_m, 1e-30)


def computed_summary(con: sqlite3.Connection) -> dict[str, Any]:
    def one(query: str) -> int:
        return int(con.execute(query).fetchone()[0])

    return {
        "companies": one("SELECT count(*) FROM companies"),
        "lenses": one("SELECT count(*) FROM lenses"),
        "surfaces": one("SELECT count(*) FROM lens_surfaces"),
        "simulation_results": one("SELECT count(*) FROM simulation_results"),
        "status_counts": {
            row["simulation_status"]: row["count"]
            for row in con.execute(
                "SELECT simulation_status, count(*) AS count FROM simulation_results GROUP BY simulation_status"
            )
        },
        "readiness_counts": {
            row["readiness"]: row["count"]
            for row in con.execute("SELECT readiness, count(*) AS count FROM lenses GROUP BY readiness")
        },
        "camerae2e_ready_by_company": {
            row["company"]: row["count"]
            for row in con.execute(
                """
                SELECT company, count(*) AS count
                FROM simulation_results
                WHERE simulation_status = 'camerae2e_ready'
                GROUP BY company
                ORDER BY company
                """
            )
        },
    }


if __name__ == "__main__":
    raise SystemExit(main())
