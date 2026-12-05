#!/usr/bin/env python3
"""Write a synthetic model-risk review pack. This is not an approval.

The pack is a process-level fixture. ``check_model_risk_review_pack.py``
rejects acceptance bits and always reports the independent review unverified.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.model_risk_review_pack import (
    build_synthetic_review_pack,
    file_sha256,
    pack_bytes,
)


def worktree_clean(root: Path) -> bool:
    result = subprocess.run(
        ["git", "status", "--porcelain"], cwd=root, check=True, capture_output=True, text=True
    )
    return result.stdout == ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--commit-sha", required=True)
    args = parser.parse_args(argv)
    pack = build_synthetic_review_pack(
        commit_sha=args.commit_sha, worktree_clean=worktree_clean(ROOT)
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    payload = pack_bytes(pack)
    path = args.output_dir / "review-pack.json"
    path.write_bytes(payload)
    (args.output_dir / "sha256sum.txt").write_text(
        f"{file_sha256(payload)}  review-pack.json\n", encoding="utf-8"
    )
    print(json.dumps({
        "schema": pack["schema"],
        "commit_sha": pack["commit_sha"],
        "evidence_class": pack["evidence_class"],
        "pack_sha256": pack["pack_sha256"],
        "file_sha256": file_sha256(payload),
        "decision": "pending",
        "independent_review_verified": False,
        "t11_accepted": False,
        "t12_accepted": False,
        "t13_accepted": False,
        "gates_accepted": False,
        "live_trading_authorized": False,
        "worktree_clean": pack["worktree_clean"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
