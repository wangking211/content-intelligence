# CI-NEXT-010A — Windows/Python 3.11 CI failure analysis

## Scope and commits

- Failed workflow: `47518223641`, tested commit `63a5dadbfb75ab97bd85dfda0c7b3907886ccc65`.
- Fix commit: `ada24c45c1d7d27b8b6712e3ab386965049906c9`.
- Clean matrix after the fix: workflow `47522130259`; all four OS/Python jobs passed, including wheel build and clean install.
- The failure was in an existing Runner crash-recovery integration test, not in the new Newsroom code path.

## Original CI evidence

The failed job was `python (windows-latest, 3.11)`. The runner reported Windows Server 2025, build `10.0.26100`, GitHub runner `2.338.2`, image `windows-2025-vs2026` version `20261129.326.1`, CPython `3.11.9`, pytest `9.2.0`, pluggy `1.7.0`, and AnyIO `4.16.0`. It collected 144 tests: 143 passed and one failed after 54.72 seconds. Dependency install and compile/JavaScript checks passed; wheel build was skipped because pytest failed.

The failed case was `tests/test_ci007a_release_gates.py::test_kill_runner_during_feed_read_preserves_checkpoint_and_retry_is_idempotent`. The assertion at `tests/test_ci007a_release_gates.py:259` found `completed_job is None` after the restart wait. The pytest assertion payload showed the attempt-2 runner job snapshot but did not establish that the job was actually absent. No application exception traceback was emitted for that assertion.

The successful Windows/Python 3.11 run `47517992632` used the same CPython `3.11.9`, pytest `9.2.0`, pluggy `1.7.0`, and installed package versions as the failed run. Re-running the failed job in workflow `47518223641` also passed; that confirms the failure was intermittent, but by itself does not explain it.

## Reproduced cause

On the local Windows host (Python `3.12.9`; Python 3.11 is not installed locally), a repeated run reproduced a Windows file-observation race in this same integration test. While the Runner atomically replaced `jobs/requests/web-during-runner-restart.json`, the test's direct `Path.read_text()` raised `PermissionError: [Errno 13] Permission denied`. `read_jobs()` also suppressed transient `OSError` and omitted that file from a polling snapshot, and the test asserted from the last sample without a final reread. This makes a completed or transitioning job appear missing on Windows. Local repetition before the fix produced 11 passes followed by this concrete `PermissionError` failure on run 12.

The original CI traceback itself stopped at the missing-job assertion, so it did not contain this lower-level exception. The local reproduction identifies the same observer path and Windows atomic-replace timing as the cause of the false-negative job observation. The task's clean Windows/Python 3.11 environment was exercised by the original failed job, its successful rerun, and the fixed commit's successful CI matrix; a local Python 3.11 interpreter was unavailable.

An earlier local attempt also observed a queued request ending with generic `RUN_FAILED`; the old Runner state did not preserve its exception category, so that separate observation could not be diagnosed retrospectively. The fix now records only the exception class (for example, `OSError`) alongside the stable error code; it never persists exception text, URLs, response bodies, or credentials. That diagnostic branch has a regression test proving the error string is redacted.

## Fix

- Retry job and request JSON reads for a bounded interval during atomic replacement.
- Re-read the final job snapshot after the wait before asserting restart recovery.
- Retry transient `OSError`/JSON decode failures while polling the manual request result.
- Preserve the original success, checkpoint, idempotency, and graceful-shutdown assertions; no skip, xfail, or weakened pass condition was added.
- Add a regression test that failed queued work records a redacted exception category without persisting the exception message.

## Verification

- Reproduced the Windows `PermissionError` before the read-retry fix.
- After the fix, five consecutive runs of the focused crash/restart test passed on local Windows/Python `3.12.9`.
- `python -m pytest -q` — 148 passed, 1 skipped, 1 Starlette/AnyIO deprecation warning.
- `python scripts/validate_source_rights_register.py` — valid empty register, 0 sources enabled.
- `node --check src/content_intelligence/web_static/app.js` — passed.
- `python -m compileall -q src tests examples scripts` — passed.
- GitHub Actions `47522130259` — Windows/Python 3.11, Windows/Python 3.12, Linux/Python 3.11 and Linux/Python 3.12 all passed pytest, compilation/JS check, wheel build and clean install smoke test.

## Conclusion

The CI regression was a Windows test-observer race around atomic JSON replacement. The bounded reread fix is covered by the original crash/restart test and the full matrix is green at the fix commit. This does not close source-approval, 24-hour, browser-audit, human-label or seven-day production gates.
