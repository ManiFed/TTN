# First observing night

The milestone is a real captured measurement with inspectable quality evidence,
not a successful simulation. Night review never operates a telescope or posts to
AAVSO. It prepares local drafts for review through the production photometry and
Extended Format code.

## Rehearse without hardware

From the repository root, using its Python environment:

```sh
.venv/bin/python scripts/review_night.py --synthetic --out cloud_data/night-rehearsal
```

Choose a new output directory on every run. Generated FITS and frozen catalogs
are preserved in the adjacent `night-rehearsal-inputs` directory. Synthetic
drafts use observer code TEST and are not real observations.

## Capture a real night

1. Run `make preflight-active` on the actual observing node. Resolve failed
   disk, image-folder, solver, location, and authentication checks there.
2. Collect campaign C1 in FIXTURE_MANIFEST.md: record independent UTC start/end
   times for the exposure ladder. Determine whether DATE-OBS and EXPTIME describe
   individual subframes or the full stack before trusting midpoint timestamps.
3. Capture a sequenced field with unsaturated target and comparison stars.
   Freeze the comparison catalog and retain the original FITS. Use beta_capture.py
   to pin capture checksums. C3 specifies the longer external-accuracy campaign;
   one night alone does not complete it.
4. Review a directory containing that night's images:

```sh
.venv/bin/python scripts/review_night.py \
  --fits-dir /path/to/night/fits \
  --config /path/to/node-config.yaml \
  --observer-code YOUR_ACTUAL_CODE \
  --out cloud_data/first-night-review
```

Run from the repository root; relative paths in the node configuration use that
working directory. For reproducible comparison selection, set
`photometry.comparison_catalogs: [file]` and `comparison_star_file` to a frozen
catalog. On real data retain the normal plate-solving configuration; the
synthetic fixture's trusted header WCS is not evidence that Seestar astrometry
is accurate.

## Review the evidence

`report.md` summarizes every input. `results.json` contains original and processed
FITS checksums, frozen-catalog checksums when configured, quality reasons, full
measurement provenance, and rejection records. Plate solving uses working
copies under `processed/`, preserving acquired FITS unchanged. Identical file
contents are processed only once per run. Unexpected errors are recorded while
the rest of the night continues.

Only good/acceptable measurements that the production formatter can represent
produce local files under `drafts/`. Poor measurements and formatting failures
are held. Exit 0 means at least one candidate and no unexpected processing
errors; it does not mean every frame passed or any observation was accepted.

Before submission, verify timing against C1, external accuracy against C3,
comparison sequences and observer attribution. Preserve the cloud's existing
cross-validation and single-node hold behavior. `submission_ready` remains false
in this local review: it cannot certify these external checks. Review cannot
POST even if live credentials are present in the node configuration.
