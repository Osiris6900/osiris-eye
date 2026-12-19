# Local Admin Centre and CI regression evidence

Evidence reproduced from the retained development progress report on
2026-12-03. These are local regression results; hosted CI and independent
acceptance remain open.

## Admin Centre

- `apps/web/src/test/AdminCentre.test.tsx` was included in the Web run of 126
  tests across 11 files; that run included 33 Admin Centre tests. Type check
  and production build passed.
- `services/quant-api/tests/test_admin_api_180.py` contains the original admin authorization test. It was included in the socket-enabled Python run of
  2,399 tests and 39 subtests, with zero skips.

## Dependency and CI

- `scripts/test_generate_dependency_sbom.py` passed 26 tests.
- SBOM verification passed 10 tests.
- The workflow contract tests passed 2 tests, and action-pinning tests passed
  6 tests.
- Focused command recorded for the SBOM and CI contract area:
  `/home/hayat/.osiris-test-env/bin/python -m pytest -q scripts/test_generate_dependency_sbom.py scripts/test_integration_ci_targets.py`

The local evidence does not resolve the tracked `paste` advisory, establish
hosted artifact retention, or satisfy independent review or release approval.
