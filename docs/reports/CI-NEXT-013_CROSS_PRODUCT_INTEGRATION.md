# CI-NEXT-013 Cross Product Integration

Date: 2026-12-07  
CI base: `c45ff4c936fba1c2c6df95b7082a26b0de32ef2b`  
MindOS base: `bf68ddd91e5e547554d870fc313b2fcf98e060a1`  
RI base: `6f9214e3c04a8f71eb79ede920cd67524b1495ca`

## Implemented in Content Intelligence

- `ci research bundle` now requires exactly one complete dataset generation and
  includes the producer manifest, dataset scope, generation, watermark, rights
  register fingerprint, source scope, validity and artifact hashes.
- `ci research publish` writes an immutable bundle below a fixed output root and
  atomically replaces the dataset/topic `current.json` pointer. Unknown,
  missing, expired or insufficient source permissions and unknown/restricted
  evidence produce a blocked pointer. A blocked pointer supersedes any older
  approved package for consumers that resolve through the current pointer.
- The portable Newsroom reader verifies bundle and producer-manifest integrity,
  exact dataset scope, symlink/path boundaries, pointer binding and authorization
  expiry. Draft validation blocks unauthorized bundles and marks stale evidence
  or changed rights fingerprints stale.
- Source health reports a bounded 5,000-job scan, available/scanned coverage and
  truncation, network request counts, and blocked/disabled states separately.
  Duplicate rate uses aggregate unchanged/discovered counts.

Example operator flow (run only against a reviewed rights register):

```text
ci research build --config <config> --rules <topic-rules> --dataset <dataset>
ci research publish --config <config> --topic <topic> --dataset <dataset> --output-root <trusted-root>
python examples/read_research_package.py --current-root <trusted-root> --dataset <dataset> --topic <topic>
```

The repository's current `config/source-rights-register.yaml` has no approved
sources. It therefore cannot publish a business-authorized snapshot. Synthetic
authorization in tests is labeled synthetic and uses no network.

## Cross-repository evidence and remaining gates

| Gate | Result | Evidence / limit |
|---|---|---|
| A01 synthetic contract fixtures | Partial pass | CI publication, rights revocation and current-pointer reader tests use synthetic content and rights only. Joint A/B generation replay across all products is not run. |
| A02 CI suite | Pass | `python -m pytest -q`: 184 passed, 1 skipped. |
| A03 stale/revision invalidation | Pass in component tests | Newsroom draft validation rejects changed evidence/revision; publisher recalculates generation and rights on publish. |
| A04 integrity/path/authorization failure | Pass in component tests | Bundle hash/scope/path checks and revoked-rights pointer rejection are covered. Full symlink matrix is not run on all supported filesystems. |
| A05 tenant/owner isolation | Existing RI contract | RI importer state is owner scoped; no combined two-tenant host exercise was run. |
| A06 RI preview/confirmation | Existing RI tests pass | `tests/unit/test_content_intelligence_import.py`: 11 passed, including short-lived scope-bound confirmation and replay/freshness cases. |
| A07 revision/replay/rights downgrade | Existing RI contract | RI tests cover `REVIEW_DUE`, rights downgrade, idempotent replay and owner isolation. No two-product process was run. |
| A08 real MindOS task/Agent/artifacts | Blocked | MindOS now has a disabled Newsroom task template and thin Skill, but this baseline has no `content_intelligence.snapshot.read` capability adapter. |
| A09 human review and injection handling | Partial | Skill contract requires a human reviewer and treats source text as untrusted; no real Agent run or human review event was available. |
| A10 cross-product revocation visibility | Partial | CI current pointer changes to blocked after rights revocation; MindOS adapter and RI live invalidation from rights-fingerprint-only changes are not jointly exercised. |
| A11 missing/mixed/resync rejection | Existing RI contract | Importer tests cover invalid scope/watermark and `resync_required`; joint publication fixture not run. |
| A12 independent host/VM | Blocked | No separate host/VM was provisioned for this run. |
| A13 isolated migrations | Pass by scope | No migration or database schema was added. RI migration 068 remains pre-existing and untouched. |
| A14 real source/model/admin approval | Blocked | No source permission, model, live Agent, or administrator approval was supplied. No live source was accessed. |
| A15 24h/7d and 10k/50k/100k benchmarks | Blocked | Not run; no long-running or staged-load result is claimed. |

The independent products must complete their own connector and runtime acceptance
before this integration can be called production ready. A file hash is an
integrity check, not publisher authentication. The receiving host must configure
the trusted root, ACL and dataset allowlist out of band.
