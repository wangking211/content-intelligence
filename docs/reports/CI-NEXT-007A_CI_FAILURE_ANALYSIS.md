# CI-NEXT-007A CI Failure Analysis

- Diagnosed baseline SHA: `38139d13c150d03eb2bbda336b0e62add6eb1988`
- Corrective implementation SHA: `fbdffed2c427ce79d918941bcdbdc5aa932569b1`
- CI run: [run 47491662084](https://github.com/wangking211/content-intelligence/actions/runs/47491662084)
- Diagnosis date: 2026-12-05 (Asia/Shanghai)
- Full workflow-job logs were retrieved for all four matrix jobs before edits.

## Original run #11 failures

All four jobs passed checkout, Python setup, editable install, compileall and JavaScript syntax validation. All failed at `pytest`; the wheel step was skipped as a consequence.

| Runner | Python | pytest / pluggy | Failing test | Exact failure |
|---|---|---|---|---|
| Windows Server 2025 | 3.11.9 | 9.2.0 / 1.7.0 | `tests/test_ci007_governance.py::test_web_asset_download_requires_item_and_asset_rights_and_blocks_symlink` | `ModuleNotFoundError: No module named 'fastapi'` at line 366 |
| Ubuntu | 3.11.18 | 9.2.0 / 1.7.0 | same | same |
| Ubuntu | 3.12.16 | 9.2.0 / 1.7.0 | same | same |
| Windows Server 2025 | 3.12.10 | 9.2.0 / 1.7.0 | same | same |

Each job reported 1 failed, 112 passed and 2 skipped. The failing test imports the optional FastAPI Web adapter, while the workflow installed only `-e .` (the base package). This was a test-environment dependency omission, not a product runtime defect, platform-specific behavior or flaky assertion.

## Reproduction and correction

On a clean Windows Python 3.12.9 virtual environment, the original base-only install reproduced the exact `ModuleNotFoundError: fastapi` failure. Installing `.[web]` exposed a second test-harness requirement in the current dependency set: Starlette's `TestClient` needs the optional `httpx2` package. Starlette's [TestClient documentation](https://www.starlette.io/testclient/) now specifies `httpx2`; therefore CI installs it explicitly for tests.

The workflow now installs `-e ".[web]" pytest httpx2`. The Web stack remains optional at runtime: `scripts/verify_package_install.py` separately builds clean base and Web wheel environments, checks that the base CLI starts without FastAPI, and exercises the packaged Web app in the Web environment. No tests were removed, skipped, or weakened to address the original failures.

## Additional Windows process-lock finding

After installing the complete test dependencies, the existing abrupt-process-release tests could fail on this Windows host when immediately reacquiring an OS byte-range lock after `TerminateProcess`. Microsoft documents that lock release after process termination can be asynchronous and dependent on system resources ([Windows lock-file behavior](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-unlockfile)). The tests now poll for release for at most five seconds and still fail if the lock does not become available within that bound. This is separate from the four original run #11 failures.

## Added operational evidence

`tests/test_ci007a_release_gates.py` adds a foreground-runner collision test and a deterministic local RSS interruption test. The latter kills the runner after response headers arrive but before the feed body, confirms the checkpoint remains at its prior ETag, restarts the runner, verifies the interrupted scheduled job and successful retry, then lets a queued Web request replay the same item. The test asserts one revision only, an `unchanged=1` replay, and bounded graceful shutdown (`CTRL_BREAK_EVENT` on Windows, `SIGTERM` on POSIX).

Captured local fixture evidence from Windows 11 / Python 3.12.9:

```text
first runner exit code: 1 (forced termination)
interrupted scheduled job: 7d651225-aa75-4dad-a261-5b593b4bd0e0
retry scheduled job:      763b090d-c581-426f-8d0a-a1d6eab6b3a3
queued Web request:       web-during-runner-restart
Web request job:          fcfa7c78-80bb-4a6c-aad3-d060b051f795
checkpoint before kill:   {"etag":"\"before\""}
checkpoint after retry:   {"etag":"\"retry\"","last_modified":""}
checkpoint after replay:  {"etag":"\"replayed\""}
revisions after retry/replay: 1 (revision 1)
manual replay outcome:    unchanged=1, inserted=0, updated=0
```

The machine-readable evidence file was emitted under the test's pytest temporary directory as `ci007a-crash-recovery-evidence.json`; the test and output are generated from the local fixture, not an authorized live source.

## Post-fix verification

On the clean Windows Python 3.12.9 virtual environment with `[web]`, `pytest`, and `httpx2` installed:

- `pytest -q`: 116 passed, 1 skipped in 33.63s. The skip is the symlink creation case, unavailable on this local Windows host.
- `python -m compileall -q src examples scripts`: passed.
- `node --check src/content_intelligence/web_static/app.js`: passed.
- `git diff --check`: passed.
- Wheel build and `scripts/verify_package_install.py`: base and Web wheel install checks passed; wheel SHA-256 `750fb849513607b3a017f0bdf2fa7e069e1ebb85f5f9eea921abf8b000776919`.

The corrected remote Ubuntu/Windows × Python 3.11/3.12 matrix was not yet available when this analysis was committed. Linux symlink execution and cross-matrix results remain gated on the new Actions run.

## 007A acceptance status at this SHA

| ID | Status | Evidence / remaining gate |
|---|---|---|
| A01 | PASS | Full run #11 job logs captured; common root cause recorded above |
| A02 | PARTIAL | Workflow corrected, local Windows 3.12.9 suite passes; await four remote jobs |
| A03 | PASS | Wheel built; isolated base and Web wheel install checks passed |
| A04 | PARTIAL | Local process/request collision tests pass; await matrix results, including Linux |
| A05 | PARTIAL | Deterministic forced-kill/restart/replay test passes locally; await matrix results |
| A06 | PARTIAL | Browser-executed XSS was not run; no real browser script-execution/network assertion evidence |
| A07 | PARTIAL | Windows local symlink test skips by platform; await Ubuntu matrix to prove it executes and passes |
| A08 | PARTIAL | Foreground Runner start/restart/graceful stop tested; no systemd service was installed (host is Windows) |
| A09 | BLOCKED | No source permission or approved live trial was supplied; metrics must not be fabricated |
| A10 | PASS | Exact SHA, evidence limits and remaining blocked/partial gates documented |

No production-ready claim is made. Run #11 was red; the new Actions run must pass before A02, A04, A05 and A07 can be upgraded based on cross-platform evidence.
