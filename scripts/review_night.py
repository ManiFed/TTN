#!/usr/bin/env python3
"""Review captured FITS through production photometry; never submit or move hardware.

Writes a checksum-pinned evidence record and local AAVSO-format drafts. A draft
is a quality-screened candidate, not an external accuracy or acceptance claim.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import photometry
from src.aavso_submission import submit
from src.photometry import run_pipeline_ex


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def review(frames: list[tuple[Path, dict]], out: Path, observer: str,
           synthetic: bool = False) -> dict:
    # The pipeline feeds each solved frame into the node's rolling
    # data/characterization.json, which the dashboard reports as real hardware
    # capability. Rehearsals and re-reviewed frames must not touch it.
    original = photometry._record_characterization
    photometry._record_characterization = lambda *a, **k: None
    try:
        return _review(frames, out, observer, synthetic)
    finally:
        photometry._record_characterization = original


def _review(frames: list[tuple[Path, dict]], out: Path, observer: str,
            synthetic: bool = False) -> dict:
    # New directories prevent stale drafts from masquerading as this run's output.
    out.mkdir(parents=True, exist_ok=False)
    records, seen = [], set()
    for path, config in frames:
        record = {"fits_path": str(path.resolve())}
        try:
            record["sha256"] = digest(path)
            if record["sha256"] in seen:
                record["status"] = "duplicate"
                records.append(record)
                continue
            seen.add(record["sha256"])
            cfg = copy.deepcopy(config)
            catalog = cfg.get("photometry", {}).get("comparison_star_file")
            if catalog:
                record["catalog_sha256"] = digest(Path(catalog))
            # Solvers may update FITS headers. Work on a copy, leaving the
            # original acquisition bytes untouched for the capture audit.
            working = out / "processed" / record["sha256"] / path.name
            working.parent.mkdir(parents=True)
            shutil.copyfile(path, working)
            record["processed_path"] = str(working.resolve())
            measurement, rejection = run_pipeline_ex(str(working), cfg)
            record["processed_sha256"] = digest(working)
            record.update(measurement=measurement, rejection=rejection)
            if measurement is None:
                record["status"] = "rejected"
            elif measurement.get("quality_flag") not in ("good", "acceptable"):
                record["status"] = "held_quality"
            else:
                # Force a local-only draft regardless of credentials/live settings.
                cfg["aavso"] = {
                    "observer_code": observer,
                    "dry_run": True,
                    "audit_dir": str(out / "drafts" / record["sha256"][:16]),
                    "chart_id": cfg.get("aavso", {}).get("chart_id", "na"),
                }
                draft = submit(measurement, cfg)
                record["draft"] = draft
                record["status"] = "candidate" if draft["status"] == "dry_run" else "held_format"
        except Exception as exc:
            record.update(status="error", error=f"{type(exc).__name__}: {exc}")
        records.append(record)

    counts = {status: sum(r["status"] == status for r in records) for status in
              ("candidate", "held_quality", "held_format", "rejected", "duplicate", "error")}
    report = {
        "mode": "synthetic_rehearsal" if synthetic else "captured_frames",
        "counts": counts,
        "has_candidates": counts["candidate"] > 0,
        "submitted": False,
        "submission_ready": False,
        "remaining_checks": [
            "Confirm real stack DATE-OBS/EXPTIME semantics against independent wall times (C1).",
            "Establish on-sky accuracy against a frozen independent sequence (C3).",
            "Review comparison sequence, observer attribution, and cloud cross-validation hold before submission.",
        ],
        "frames": records,
    }
    (out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = ["# Observing-night review", "", f"Mode: {report['mode']}", "",
             f"Frames: {len(records)}; quality-screened drafts: {counts['candidate']}.",
             "No observations submitted. Drafts require scientific review.", "",
             "Synthetic data cannot demonstrate an actual observing night." if synthetic else
             "These are captured-frame results; passing software gates does not establish external accuracy.",
             "", "| Frame | Result | Quality |", "|---|---|---|"]
    for r in records:
        name = Path(r["fits_path"]).name.replace("|", "\\|")
        lines.append(f"| {name} | {r['status']} | {(r.get('measurement') or {}).get('quality_flag', '—')} |")
    lines += ["", "## Remaining checks", ""] + [f"- {s}" for s in report["remaining_checks"]]
    (out / "report.md").write_text("\n".join(lines) + "\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fits-dir", type=Path)
    mode.add_argument("--synthetic", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--observer-code")
    parser.add_argument("--out", type=Path, required=True, help="New output directory")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be a new directory")
    if args.synthetic:
        from scripts.validate_photometry import build_synthetic_corpus
        import tempfile
        with tempfile.TemporaryDirectory(prefix="night-rehearsal-") as tmp:
            corpus, _ = build_synthetic_corpus(tmp)
            # Preserve generated inputs so the checksum evidence can be replayed.
            inputs = args.out.parent / (args.out.name + "-inputs")
            if inputs.exists():
                parser.error(f"rehearsal input directory already exists: {inputs}")
            shutil.copytree(tmp, inputs)
            frames = []
            for item in corpus:
                cfg = item["config"]
                catalog = Path(cfg["photometry"]["comparison_star_file"])
                cfg["photometry"]["comparison_star_file"] = str((inputs / catalog.relative_to(tmp)).resolve())
                frames.append((inputs / Path(item["fits_path"]).relative_to(tmp), cfg))
            report = review(frames, args.out, "TEST", synthetic=True)
    else:
        if not args.config or not args.observer_code:
            parser.error("captured frames require --config and --observer-code")
        import yaml
        cfg = yaml.safe_load(args.config.read_text())
        if not isinstance(cfg, dict):
            parser.error("config must contain a mapping")
        paths = sorted(p for p in args.fits_dir.rglob("*") if p.is_file() and
                       p.suffix.lower() in (".fit", ".fits", ".fts"))
        if not paths:
            parser.error("no FITS files found")
        report = review([(p, cfg) for p in paths], args.out, args.observer_code)
    print(json.dumps({"mode": report["mode"], "counts": report["counts"],
                      "report": str(args.out / "report.md")}, indent=2))
    return 0 if report["has_candidates"] and not report["counts"]["error"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
