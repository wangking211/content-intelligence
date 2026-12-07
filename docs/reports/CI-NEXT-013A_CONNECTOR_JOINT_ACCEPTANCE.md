# CI-NEXT-013A Connector Joint Acceptance

Date: 2026-12-07

This report records repository-level implementation and local synthetic
verification. It does not claim a production pilot, live source permission,
publisher authentication by hash, real Agent invocation, or human approval.

## Repository state

| Product | Branch | Reviewed base / implementation |
|---|---|---|
| Content Intelligence | `codex/ci-next-013` | producer baseline `c417bc1ef338e1538520dbab2c29dd5ef7a0389d` |
| MindOS | `codex/ci-next-013` | rebased onto `f897df539551806f1d780d1f511cdd7b56ae4b2f` |
| Reading Intelligence | `codex/ci-next-013` | rebased onto `7a56ac9554e81007ad218aa1434b19a25552ef44` |

## Joint gate status

| Gate | Status | Evidence / limit |
|---|---|---|
| A01 Baseline and workflow evidence | PARTIAL | CI 013 workflow `47750382345` passed its four Python 3.11/3.12 OS jobs. MindOS run `47750401661` and post-push run `47756150343` are failed; both return `total_count=0, jobs=[]`, and log downloads return 404 through the connected GitHub API, so the failure step cannot be verified. RI run `47743232012` failed at source-hash audit; the seven source drift entries are now reconciled locally. |
| A02 CI producer and A/B/C/D | PARTIAL | Existing producer, Data Hub, rights downgrade, withdrawal, pointer, and Newsroom reader component suites are present. This turn did not execute a single shared A/B/C/D harness spanning all three repositories. No live approved right was added. |
| A03 MindOS workflow diagnosis | PARTIAL | The connector is now statically registered and invoked through the existing capability gateway. The prior and post-push workflows have no retrievable job records/logs (`jobs=[]`, logs 404), so their concrete failure causes remain unknown. |
| A04 RI migrations and source audit | PARTIAL | Seven stale `legacy/aibookskill/` hashes were reconciled after reviewing their committed file history; `python scripts/check_source_hashes.py` reports 40 files OK. No SQL migration or applied migration hash was changed. A clean install/upgrade migration matrix was not run. |
| A05 Trust and scope | PARTIAL | MindOS accepts dataset/topic only, obtains tenant/workspace/actor from authenticated gateway context, and reads only the configured service root. It requires expected store, workspace allowlist, bounded pointer age, and is disabled by default. Deployment ACL and publisher transfer identity remain operator-owned and unconfigured here. |
| A06 Registered connector | PARTIAL | Existing gateway test invokes `content_intelligence.snapshot.read`; malicious extra path input is blocked. Tenant capability definition and deployment config must still be seeded by an administrator. |
| A07 Real Agent and four artifacts | BLOCKED | No live eligible Agent Node, model endpoint, task dispatch evidence, or artifact store session was provided. The connector test is not an Agent run. |
| A08 Human review binding | BLOCKED | No authenticated human review event or exact rendered-draft approval was available. Skill instructions continue to prohibit auto-publish. |
| A09 RI preview and confirmation | PASS (synthetic) | `tests/unit/test_content_intelligence_import.py`: 12 passed, including short-lived owner-bound token, replay idempotency, and rights-fingerprint binding. |
| A10 Revision propagation | PARTIAL | Existing CI/RI component invalidation paths remain covered independently; no live joint draft/Knowledge propagation was run. |
| A11 Rights-only C | PASS (synthetic components) | New RI test changes only the rights register digest while preserving item revision, generation, manifest bytes, and watermark. It rejects the old confirmation token, restricts the reviewed source, revokes linked Knowledge, and verifies repeat sync idempotency. No combined MindOS/RI process test was run. |
| A12 Withdrawal/outage/expiry | PARTIAL | CI and portable reader already block missing/invalid/expired pointers; the MindOS capability maps missing/corrupt/stale current pointers to blocked results. No deployed producer outage or live cross-product withdrawal was exercised. |
| A13 Independent host | BLOCKED | No separate host/VM or ACL-controlled transfer was provisioned. |
| A14 Authorized live source | BLOCKED | No operator-approved RSS permission, permitted RI document, or human review was supplied. No real source was accessed. |
| A15 Production duration/load gates | BLOCKED | Browser/service, 24h/7d, and 10k/50k/100k measurements were not run. |

## Local checks run

- MindOS `apps/api-gateway/tests/test_capability_gateway.py`: **16 passed**.
- RI `tests/unit/test_content_intelligence_import.py`: **12 passed**.
- RI `python scripts/check_source_hashes.py`: **SOURCE_HASHES ok (40 files)**.
- CI `tests/test_ci009_research.py tests/test_ci011_data_hub.py`: **40 passed**.
- After push, GitHub reports MindOS workflow run `47756150343` as failed with zero visible jobs; the GitHub API cannot retrieve its logs. CI and RI returned no push workflow runs for their new commits through the connected GitHub workflow lookup.
- MindOS test command required the repository's sibling platform source packages on `PYTHONPATH`; the first run without those source roots failed collection because `ai_platform_sqlalchemy_adapter` was not installed. No production `sys.path` workaround was added.

## Operational boundary

The copied standard-library reader is pinned and attributed in
MindOS `apps/api-gateway/app/capability/CI_NEWSROOM_READER_PROVENANCE.md`.
Its hashes verify integrity only. Before enabling the feature, an operator must
provide the read-only transfer root and OS ACL, expected store, tenant/workspace
dataset/topic allowlist, and short freshness lease. Publisher identity must be
established by that transfer boundary or an authenticated publisher mechanism;
it is not inferred from a manifest hash. Historical bundles remain available
for audit but are not a fallback for the current pointer.
