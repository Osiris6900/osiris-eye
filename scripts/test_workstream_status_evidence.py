"""Ensure completed local workstream evidence is not left marked as a baseline."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = (ROOT / "docs/workstreams/evidence/admin-ci-local-regressions.md").read_text(encoding="utf-8")


WORKSTREAMS = {
    "admin-control-centre.md": (
        ("apps/web/src/test/AdminCentre.test.tsx", "services/quant-api/tests/test_admin_api_180.py"),
        ("AdminCentre.test.tsx", "original admin authorization test"),
    ),
    "ci-deployment-readiness.md": (
        ("scripts/test_generate_dependency_sbom.py", "scripts/test_integration_ci_targets.py"),
        ("test_generate_dependency_sbom.py", "test_integration_ci_targets.py"),
    ),
}


def test_workstream_documents_match_retained_local_evidence():
    for name, (evidence_paths, progress_evidence) in WORKSTREAMS.items():
        document = (ROOT / "docs/workstreams" / name).read_text(encoding="utf-8")
        assert "baseline plan committed; implementation and tests not yet verified" not in document
        gates = [line for line in document.splitlines() if line.startswith("- [")]
        assert len(gates) == 5
        assert all(line.startswith("- [x]") for line in gates[:4])
        assert gates[4].startswith("- [ ]"), "independent review/merge gate must remain open"
        for path in evidence_paths:
            assert (ROOT / path).is_file()
        for evidence in progress_evidence:
            assert evidence in EVIDENCE
        assert "external" in document.lower()
