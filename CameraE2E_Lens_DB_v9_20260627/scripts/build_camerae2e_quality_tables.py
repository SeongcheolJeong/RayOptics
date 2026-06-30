#!/usr/bin/env python3
"""Build CameraE2E quality and PSF asset tables for the packaged DB."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--lens-data-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "lens_patents",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    lens_data_dir = args.lens_data_dir.resolve()
    master_db = lens_data_dir / "lens_patent_simulation_v9.sqlite"
    debug_manifest = load_manifest(lens_data_dir / "raytrace_psf" / "manifest.json")
    highres_manifest = load_manifest(lens_data_dir / "raytrace_psf_highres" / "manifest.json")

    quality_rows, asset_rows, summary = build_rows(master_db, debug_manifest, highres_manifest)
    write_quality_tables(master_db, quality_rows, asset_rows, summary)
    write_inventory(lens_data_dir / "camerae2e_inventory.csv", quality_rows)
    write_manifest(lens_data_dir / "camerae2e_manifest.json", summary, quality_rows, asset_rows)
    write_psf_grid_spec(lens_data_dir / "psf_grid_spec.json", debug_manifest, highres_manifest)
    write_company_quality_tables(lens_data_dir, quality_rows, asset_rows)

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def load_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"rows": [], "summary": {}, "settings": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def build_rows(
    db_path: Path,
    debug_manifest: dict[str, Any],
    highres_manifest: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    debug_by_id = {str(row.get("simulation_id")): row for row in debug_manifest.get("rows", [])}
    highres_by_id = {str(row.get("simulation_id")): row for row in highres_manifest.get("rows", [])}

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT * FROM simulation_results ORDER BY company, simulation_id").fetchall()
    finally:
        con.close()

    quality_rows: list[dict[str, Any]] = []
    asset_rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    company_counts: dict[str, dict[str, int]] = {}
    for row in rows:
        sim_id = str(row["simulation_id"])
        debug = debug_by_id.get(sim_id, {})
        highres = highres_by_id.get(sim_id, {})
        debug_status = str(debug.get("status", "not_attempted"))
        highres_status = str(highres.get("status", "not_attempted"))
        sim_status = str(row["simulation_status"])
        if highres_status in {"generated", "exists"}:
            use_tier = "highres_psf"
        elif debug_status in {"generated", "exists"}:
            use_tier = "raytrace_psf"
        elif sim_status == "camerae2e_ready":
            use_tier = "proxy_only"
        elif sim_status == "partial":
            use_tier = "partial"
        else:
            use_tier = "metadata_only"

        notes = notes_for(row, debug, highres, use_tier)
        source = optical_spec_source(row)
        quality_row = {
            "simulation_id": sim_id,
            "lens_id": row["lens_id"],
            "company": row["company"],
            "company_slug": row["company_slug"],
            "publication_number": row["publication_number"],
            "configuration": row["configuration"],
            "simulation_status": sim_status,
            "simulation_model": row["simulation_model"],
            "use_tier": use_tier,
            "recommended_for_camerae2e": 1 if use_tier in {"highres_psf", "raytrace_psf"} else 0,
            "optical_spec_source": source,
            "focal_length_mm": row["focal_length_mm"],
            "f_number": row["f_number"],
            "half_field_deg": row["half_field_deg"],
            "psf_debug_status": debug_status,
            "psf_debug_file": debug.get("file", ""),
            "psf_highres_status": highres_status,
            "psf_highres_file": highres.get("file", ""),
            "warnings_json": json.dumps(notes, sort_keys=True),
        }
        quality_rows.append(quality_row)
        counts[use_tier] = counts.get(use_tier, 0) + 1
        per_company = company_counts.setdefault(str(row["company"]), {"total": 0})
        per_company["total"] += 1
        per_company[use_tier] = per_company.get(use_tier, 0) + 1

        for asset_tier, manifest_row, manifest in [
            ("debug", debug, debug_manifest),
            ("highres", highres, highres_manifest),
        ]:
            if manifest_row:
                asset_rows.append(asset_row(sim_id, asset_tier, manifest_row, manifest))

    summary = {
        "schema": "camerae2e_lens_patent_package_v1",
        "built_at": datetime.now(timezone.utc).isoformat(),
        "total_simulation_results": len(quality_rows),
        "use_tier_counts": counts,
        "recommended_for_camerae2e": sum(
            1 for row in quality_rows if int(row["recommended_for_camerae2e"]) == 1
        ),
        "psf_debug_summary": debug_manifest.get("summary", {}),
        "psf_highres_summary": highres_manifest.get("summary", {}),
        "by_company": company_counts,
        "caveats": [
            "Raytrace PSF files are RayOptics geometric ray-histogram PSFs; diffraction is not included.",
            "Rows with use_tier=proxy_only can feed thin-lens/proxy CameraE2E optics but do not have generated RayOptics PSF assets.",
            "Caption-derived rows preserve patent f/Fno/HFOV values and are marked with optical_spec_source=caption.",
        ],
    }
    return quality_rows, asset_rows, summary


def notes_for(
    row: sqlite3.Row,
    debug: dict[str, Any],
    highres: dict[str, Any],
    use_tier: str,
) -> list[str]:
    notes = [
        "RayOptics geometric ray-histogram PSF; diffraction is not included.",
    ]
    if str(row["simulation_model"]) == "caption_proxy":
        notes.append("Patent caption f/Fno/HFOV applied.")
    if use_tier == "proxy_only":
        notes.append("No generated PSF asset; use diffractionlimited/proxy optics only.")
    if debug.get("status") == "failed":
        notes.append(f"debug PSF failed: {debug.get('error_type', 'error')}: {debug.get('error', '')}")
    if highres.get("status") == "failed":
        notes.append(f"highres PSF failed: {highres.get('error_type', 'error')}: {highres.get('error', '')}")
    row_notes = [part.strip() for part in str(row["notes"] or "").split(";") if part.strip()]
    notes.extend(row_notes)
    return list(dict.fromkeys(notes))


def optical_spec_source(row: sqlite3.Row) -> str:
    focal_source = str(row["focal_length_source"] or "")
    f_number_source = str(row["f_number_source"] or "")
    if focal_source.startswith("caption:") or f_number_source.startswith("caption:"):
        return "caption"
    if focal_source.startswith("variable_distance:") and f_number_source.startswith("variable_distance:"):
        return "variable_distance"
    if "proxy:" in f_number_source or focal_source.startswith("paraxial_matrix:"):
        return "paraxial_or_proxy"
    return "metadata"


def asset_row(
    simulation_id: str,
    asset_tier: str,
    manifest_row: dict[str, Any],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    return {
        "simulation_id": simulation_id,
        "asset_tier": asset_tier,
        "preset": manifest_row.get("preset", manifest.get("settings", {}).get("preset", "")),
        "status": manifest_row.get("status", "not_attempted"),
        "file": manifest_row.get("file", ""),
        "psf_shape_json": json.dumps(manifest_row.get("psf_shape"), sort_keys=True),
        "field_height_mm_json": json.dumps(manifest_row.get("field_height_mm"), sort_keys=True),
        "wavelength_nm_json": json.dumps(manifest_row.get("wavelength_nm"), sort_keys=True),
        "sample_spacing_mm_json": json.dumps(manifest_row.get("sample_spacing_mm"), sort_keys=True),
        "success_min": manifest_row.get("success_min"),
        "success_max": manifest_row.get("success_max"),
        "error_type": manifest_row.get("error_type", ""),
        "error": manifest_row.get("error", ""),
        "settings_json": json.dumps(manifest.get("settings", {}), sort_keys=True),
        "notes_json": json.dumps(manifest_row.get("notes", []), sort_keys=True),
    }


def write_quality_tables(
    db_path: Path,
    quality_rows: list[dict[str, Any]],
    asset_rows: list[dict[str, Any]],
    summary: dict[str, Any],
) -> None:
    con = sqlite3.connect(db_path)
    try:
        create_quality_schema(con)
        insert_quality_rows(con, quality_rows, asset_rows)
        con.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            ("camerae2e_package_summary", json.dumps(summary, sort_keys=True)),
        )
        con.commit()
    finally:
        con.close()


def create_quality_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        DROP TABLE IF EXISTS camerae2e_quality;
        DROP TABLE IF EXISTS camerae2e_psf_assets;

        CREATE TABLE camerae2e_quality (
            simulation_id TEXT PRIMARY KEY,
            lens_id TEXT NOT NULL,
            company TEXT NOT NULL,
            company_slug TEXT NOT NULL,
            publication_number TEXT NOT NULL,
            configuration TEXT NOT NULL,
            simulation_status TEXT NOT NULL,
            simulation_model TEXT NOT NULL,
            use_tier TEXT NOT NULL,
            recommended_for_camerae2e INTEGER NOT NULL,
            optical_spec_source TEXT NOT NULL,
            focal_length_mm REAL,
            f_number REAL,
            half_field_deg REAL,
            psf_debug_status TEXT NOT NULL,
            psf_debug_file TEXT NOT NULL,
            psf_highres_status TEXT NOT NULL,
            psf_highres_file TEXT NOT NULL,
            warnings_json TEXT NOT NULL
        );

        CREATE TABLE camerae2e_psf_assets (
            simulation_id TEXT NOT NULL,
            asset_tier TEXT NOT NULL,
            preset TEXT NOT NULL,
            status TEXT NOT NULL,
            file TEXT NOT NULL,
            psf_shape_json TEXT NOT NULL,
            field_height_mm_json TEXT NOT NULL,
            wavelength_nm_json TEXT NOT NULL,
            sample_spacing_mm_json TEXT NOT NULL,
            success_min INTEGER,
            success_max INTEGER,
            error_type TEXT NOT NULL,
            error TEXT NOT NULL,
            settings_json TEXT NOT NULL,
            notes_json TEXT NOT NULL,
            PRIMARY KEY(simulation_id, asset_tier)
        );

        CREATE INDEX idx_camerae2e_quality_tier ON camerae2e_quality(use_tier, company_slug);
        CREATE INDEX idx_camerae2e_quality_recommended ON camerae2e_quality(recommended_for_camerae2e, company_slug);
        """
    )


def insert_quality_rows(
    con: sqlite3.Connection,
    quality_rows: list[dict[str, Any]],
    asset_rows: list[dict[str, Any]],
) -> None:
    if quality_rows:
        columns = list(quality_rows[0])
        placeholders = ", ".join("?" for _ in columns)
        con.executemany(
            f"INSERT INTO camerae2e_quality({', '.join(columns)}) VALUES ({placeholders})",
            ([row[column] for column in columns] for row in quality_rows),
        )
    if asset_rows:
        columns = list(asset_rows[0])
        placeholders = ", ".join("?" for _ in columns)
        con.executemany(
            f"INSERT INTO camerae2e_psf_assets({', '.join(columns)}) VALUES ({placeholders})",
            ([row[column] for column in columns] for row in asset_rows),
        )


def write_inventory(path: Path, quality_rows: list[dict[str, Any]]) -> None:
    columns = [
        "simulation_id",
        "company",
        "publication_number",
        "configuration",
        "use_tier",
        "recommended_for_camerae2e",
        "optical_spec_source",
        "focal_length_mm",
        "f_number",
        "half_field_deg",
        "psf_debug_status",
        "psf_highres_status",
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(quality_rows)


def write_manifest(
    path: Path,
    summary: dict[str, Any],
    quality_rows: list[dict[str, Any]],
    asset_rows: list[dict[str, Any]],
) -> None:
    payload = {
        **summary,
        "files": {
            "master_db": "lens_patent_simulation_v9.sqlite",
            "inventory_csv": "camerae2e_inventory.csv",
            "psf_debug_dir": "raytrace_psf",
            "psf_highres_dir": "raytrace_psf_highres",
            "company_sets_dir": "companies",
        },
        "sample_highres_ids": [
            row["simulation_id"]
            for row in quality_rows
            if row["use_tier"] == "highres_psf"
        ],
        "asset_rows": len(asset_rows),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def write_psf_grid_spec(
    path: Path,
    debug_manifest: dict[str, Any],
    highres_manifest: dict[str, Any],
) -> None:
    payload = {
        "schema": "camerae2e_psf_grid_spec_v1",
        "default_runtime_policy": {
            "prefer": "raytrace_psf_highres when available",
            "fallback": "raytrace_psf debug assets, then diffractionlimited/proxy optics",
            "downsample": "Use lens_patent_raytrace_optics(..., target_psf_size=N) to preserve PSF energy.",
        },
        "debug_grid": debug_manifest.get("settings", {}),
        "highres_sample_grid": highres_manifest.get("settings", {}),
        "recommended_future_production_grid": {
            "field_count": 7,
            "wavelengths": [450.0, 500.0, 550.0, 600.0, 650.0],
            "pupil_samples": 97,
            "psf_size": 768,
            "model": "rayoptics_geometric_histogram",
        },
        "caveat": "These PSFs are geometric ray histograms. Add diffraction/wavefront PSF before treating them as final image-quality PSFs.",
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def write_company_quality_tables(
    lens_data_dir: Path,
    quality_rows: list[dict[str, Any]],
    asset_rows: list[dict[str, Any]],
) -> None:
    manifest_path = lens_data_dir / "companies" / "manifest.json"
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for company in manifest.get("companies", []):
        company_slug = str(company["company_slug"])
        db_path = lens_data_dir / "companies" / str(company["db"])
        if not db_path.exists():
            continue
        filtered_quality = [row for row in quality_rows if row["company_slug"] == company_slug]
        sim_ids = {row["simulation_id"] for row in filtered_quality}
        filtered_assets = [row for row in asset_rows if row["simulation_id"] in sim_ids]
        con = sqlite3.connect(db_path)
        try:
            create_quality_schema(con)
            insert_quality_rows(con, filtered_quality, filtered_assets)
            con.commit()
        finally:
            con.close()


if __name__ == "__main__":
    raise SystemExit(main())
