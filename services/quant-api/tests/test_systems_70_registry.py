"""Validator for docs/systems_70_registry.json + docs/SYSTEMS_70_MAP.md.

Fails if ids are not exactly 1..70, a cited code/test path disappears,
status counts drift from the systems list, or paper-only flags flip.
"""
import collections
import json
import os
from pathlib import Path

ROOT = Path(os.environ.get("OSIRIS_REPO_ROOT") or Path(__file__).resolve().parents[3])


def _registry():
    return json.loads((ROOT / "docs" / "systems_70_registry.json").read_text())


def test_systems_70_registry_shape_and_paper_only():
    reg = _registry()
    assert reg["paper_only"] is True
    assert reg["live_trading_authorized"] is False
    assert reg["total_systems"] == 70
    systems = reg["systems"]
    assert [s["id"] for s in systems] == list(range(1, 71))
    assert all(s["paper_only"] is True for s in systems)
    assert all(s["status"] in {"implemented", "partial", "gap"} for s in systems)
    counted = collections.Counter(s["status"] for s in systems)
    # Zero-fill: a status with no systems (e.g. gap: 0) is absent from
    # Counter but must still match the registry's explicit count.
    assert {k: counted.get(k, 0) for k in reg["status_counts"]} \
        == reg["status_counts"]
    assert set(counted) <= set(reg["status_counts"])


def test_systems_70_cited_paths_exist_and_map_matches():
    reg = _registry()
    missing = [
        p
        for s in reg["systems"]
        for p in s["code_paths"] + s["tests"]
        if not (ROOT / p).is_file()
    ]
    assert missing == []
    doc = (ROOT / "docs" / "SYSTEMS_70_MAP.md").read_text()
    for s in reg["systems"]:
        assert f"| {s['id']} | {s['name']} | {s['status']} |" in doc
        # Map must not drift from the registry it claims to mirror:
        # every cited path appears in the map row set.
        for p in s["code_paths"] + s["tests"]:
            assert f"`{p}`" in doc, f"map missing {p} (system {s['id']})"
    assert "live_trading_authorized=false" in doc


def test_systems_70_partial_classification():
    """51 partials split code-deepenable vs external-blocked.

    Classification is a next-blocker label only; it must never act as
    a status promotion, and implemented systems carry no blocker.
    """
    reg = _registry()
    partials = [s for s in reg["systems"] if s["status"] == "partial"]
    assert all(s.get("next_blocker") in {"code", "external"}
               for s in partials)
    assert all("next_blocker" not in s for s in reg["systems"]
               if s["status"] != "partial")
    counted = collections.Counter(s["next_blocker"] for s in partials)
    assert dict(counted) == reg["partial_classification"]["counts"]
    assert sum(counted.values()) == reg["status_counts"]["partial"]
    doc = (ROOT / "docs" / "SYSTEMS_70_MAP.md").read_text()
    for s in partials:
        assert f"[next_blocker: {s['next_blocker']}]" in doc
