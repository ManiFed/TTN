# Network Science Expansion

> **Note (2026-12-05):** parts of this document describe features that have since
> been archived. See [ARCHIVED_FEATURES.md](ARCHIVED_FEATURES.md).

This release adds three network capabilities: a photometric calibration mesh,
global transient-event tiling, and bounded disconnected-night autonomy. It
also publishes the occultation-array readiness design as a deferred program.

The scheduler remains cloud-directed. These features do not add node bidding,
peer-to-peer scheduling, weather-mesh coordination, follow-the-night relays,
or a separate display application. Local safety remains authoritative.

## Rollout state

| Capability | Code state | Production default |
|---|---|---|
| Calibration mesh | Collects, fits, validates, versions, and can roll back models | Shadow only; `apply_qualified: false` |

The shadow and kill-switch defaults are intentional. Enabling one capability
does not enable the others.

## Self-calibrating photometric mesh

Survey uploads now carry stable-star instrumental photometry alongside the
existing frame data. The cloud stores only calibration-eligible samples:
catalog-matched, unsaturated, unblended, non-variable sources from good
zero-point frames with a trusted timestamp and response fingerprint.

Each response fingerprint captures the node, telescope/camera and sensor
identity, physical filter/effective response, gain, binning, processing mode,
and hardware-characterization version. A response-changing edit creates a new
fingerprint and starts a new shadow model; earlier measurements retain their
original model provenance.

The nightly worker fits robust weighted zero-point, color, extinction, and
slow-drift terms. It uses source-level held-out validation and treats each
fingerprint independently, while allowing sparse nodes to receive a cautious
family prior. A prior alone cannot qualify a model.

Qualification requires configured sample, star, night, overlap, color,
airmass, RMS, improvement, residual-color-slope, and consecutive-validation
gates. Standard bands require matching catalog-band reference photometry.
`CV` remains a fingerprinted natural system (`TN-CV/<fingerprint>`) unless a
future validated transformation explicitly qualifies it; it is never relabeled
as Johnson V by default.

Raw node values stay immutable in `measurements.magnitude` and
`measurements.uncertainty`. Network fields record the proposed or applied
correction, model version, uncertainty, state, and magnitude system. Existing
AAVSO records are never rewritten. Once enabled, qualified models affect only
new exports; a rollback immediately stops future application.

Optional CHORUS calibration-debt visits are disabled by default and require
operator-supplied standard fields. They are limited to 5% of usable night time
and two fields per node per week, and are suppressed when normal science needs
the capacity.

Relevant modules: `cloud/calibration.py`, `src/calibration_identity.py`,
`src/photometry.py`, `cloud/data_pipeline.py`, and `cloud/survey.py`.

## Validation

`tests/test_network_expansion.py` covers synthetic calibration recovery,
qualification safeguards, GCN normalization, Classic notice parsing,
RA-wrap/polar deterministic tiling, signed-bundle tamper/rollback/key-rotation
handling, restart-safe journals, and durable outbox behavior beyond the legacy
500-record ceiling. Existing CHORUS, supervisor, telemetry, and survey-upload
tests remain the compatibility guardrails.
