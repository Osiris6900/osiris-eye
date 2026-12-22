#!/usr/bin/env python3
"""Reproducible, paper-only release bundle builder + manifest verifier.

Builds a deterministic bundle from a clean checkout:
  * osiris-eye-<short-sha>-source.tar.gz  (tracked files only, sorted,
    mtime=SOURCE_DATE_EPOCH, uid/gid 0, normalized modes, gzip mtime=epoch)
  * release-sbom.cdx.json                 (scripts/generate_release_sbom.py)
  * compiled artifacts (optional, --compiled): cargo --locked --release
    binaries and/or the web dist/ tree, built with locked dependencies
    (cargo --locked, npm ci) under a normalized environment
    (SOURCE_DATE_EPOCH, TZ=UTC, LC_ALL=C, ZERO_AR_DATE=1, PYTHONHASHSEED=0,
    CARGO_INCREMENTAL=0, --remap-path-prefix for build paths)
  * release-manifest.json + SHA256SUMS    (SHA-256 of every artifact)

Fail-closed: dirty tree, missing lockfile/toolchain, or a failed build step
aborts unless the operator passes an explicit --allow-* flag, and every such
allowance is recorded in the manifest completeness label. The bundle is
UNSIGNED: provenance attestation / cosign signing happens only when a human
runs the draft-release workflow (docs/RELEASE_PIPELINE.md). Nothing here
publishes, tags, or promotes any gate. live_trading_authorized=false.

Reproducibility scope, honestly: the source tarball, SBOM and manifest are
byte-deterministic for a given commit. Compiled binaries are best-effort
(lockfiles + env normalization); rustc/npm toolchains are not themselves
pinned by this script, so bit-for-bit binary reproduction across machines
is NOT claimed -- the manifest records the exact toolchain versions used.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_release_sbom import build_release_sbom  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "release-manifest.json"
SUMS = "SHA256SUMS"
SBOM = "release-sbom.cdx.json"
CARGO_PROJECTS = ("crates/risk-kernel", "crates/native-feed", "services/p2p-node")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalized_env(root: Path, epoch: int, base: dict | None = None) -> dict:
    env = dict(os.environ if base is None else base)
    env.update({
        "SOURCE_DATE_EPOCH": str(epoch), "TZ": "UTC", "LC_ALL": "C",
        "LANG": "C", "ZERO_AR_DATE": "1", "PYTHONHASHSEED": "0",
        "CARGO_INCREMENTAL": "0", "CARGO_TERM_COLOR": "never",
        "RUSTFLAGS": (f"--remap-path-prefix={root}=/osiris-eye "
                      f"--remap-path-prefix={Path.home()}=/home/builder"),
        "npm_config_update_notifier": "false", "CI": "true",
    })
    return env


def git(root: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(root), *args],
                         capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout.strip()


def resolve_epoch(root: Path, explicit: int | None) -> int:
    if explicit is not None:
        return explicit
    env = os.environ.get("SOURCE_DATE_EPOCH", "")
    if env.isdigit():
        return int(env)
    return int(git(root, "log", "-1", "--format=%ct"))


def deterministic_tar_gz(files: list[tuple[str, bytes, bool]], epoch: int) -> bytes:
    """files: (arcname, data, executable). Byte-deterministic tar.gz."""
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for arcname, data, executable in sorted(files):
            info = tarfile.TarInfo(arcname)
            info.size, info.mtime = len(data), epoch
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o755 if executable else 0o644
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=epoch,
                       compresslevel=9) as gz:
        gz.write(tar_buf.getvalue())
    return out.getvalue()


def source_tarball(root: Path, short_sha: str, epoch: int) -> bytes:
    tracked = git(root, "ls-files").splitlines()
    if not tracked:
        raise ValueError("git ls-files is empty; refusing to bundle nothing")
    files = []
    for rel in tracked:
        path = root / rel
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"tracked path is not a regular file: {rel}")
        files.append((f"osiris-eye-{short_sha}/{rel}", path.read_bytes(),
                      bool(path.stat().st_mode & 0o111)))
    return deterministic_tar_gz(files, epoch)


def tool_version(name: str, env: dict) -> str | None:
    exe = shutil.which(name, path=env.get("PATH"))
    if exe is None:
        return None
    out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                         env=env, check=False)
    return (out.stdout or out.stderr).strip().splitlines()[0] if out.returncode == 0 else None


def run_step(label: str, cmd: list[str], cwd: Path, env: dict) -> None:
    print(f"+ {' '.join(cmd)}  (in {cwd})")
    proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    if proc.returncode != 0:
        raise ValueError(f"build step failed ({label}): {' '.join(cmd)}")


def cargo_binaries(root: Path, project: str) -> list[Path]:
    manifest = tomllib.loads((root / project / "Cargo.toml").read_text())
    names = [b["name"] for b in manifest.get("bin", [])]
    if not names and (root / project / "src/main.rs").exists():
        names = [manifest["package"]["name"]]
    release = root / project / "target/release"
    return [release / n for n in names]


def build_compiled(root: Path, out: Path, epoch: int, env: dict,
                   kinds: set[str], allow_missing: bool) -> tuple[list[str], list[str]]:
    """Returns (artifact relpaths written under out/, completeness notes)."""
    artifacts, notes = [], []
    if "cargo" in kinds:
        if tool_version("cargo", env) is None:
            if not allow_missing:
                raise ValueError("cargo not found (pass --allow-missing-toolchain to record a partial bundle)")
            notes.append("cargo toolchain missing: no Rust binaries in bundle")
        else:
            for project in CARGO_PROJECTS:
                run_step(project, ["cargo", "build", "--locked", "--release",
                                   "--manifest-path", f"{project}/Cargo.toml"], root, env)
                for binary in cargo_binaries(root, project):
                    if not binary.is_file():
                        raise ValueError(f"expected binary missing after build: {binary}")
                    dest = out / "bin" / binary.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(binary, dest)
                    dest.chmod(0o755)
                    artifacts.append(str(dest.relative_to(out)))
            if not artifacts:
                notes.append("cargo projects built but produced no binaries (libraries only)")
    if "web" in kinds:
        if tool_version("npm", env) is None:
            if not allow_missing:
                raise ValueError("npm not found (pass --allow-missing-toolchain to record a partial bundle)")
            notes.append("npm toolchain missing: no web dist in bundle")
        else:
            web = root / "apps/web"
            run_step("npm ci", ["npm", "ci", "--no-audit", "--no-fund"], web, env)
            run_step("web build", ["npm", "run", "build"], web, env)
            dist = web / "dist"
            if not dist.is_dir():
                raise ValueError("web build produced no apps/web/dist")
            files = [(f"osiris-eye-web-dist/{p.relative_to(dist)}", p.read_bytes(), False)
                     for p in sorted(dist.rglob("*")) if p.is_file()]
            if not files:
                raise ValueError("apps/web/dist is empty")
            dest = out / "osiris-eye-web-dist.tar.gz"
            dest.write_bytes(deterministic_tar_gz(files, epoch))
            artifacts.append(dest.name)
    return artifacts, notes


def build(root: Path, out: Path, epoch: int | None, compiled: str,
          allow_dirty: bool, allow_missing: bool) -> dict:
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"output directory is not empty: {out} (refusing to overwrite)")
    commit = git(root, "rev-parse", "HEAD")
    dirty = git(root, "status", "--porcelain")
    if dirty and not allow_dirty:
        raise ValueError("working tree is dirty; commit/stash or pass --allow-dirty (recorded in manifest)")
    epoch = resolve_epoch(root, epoch)
    env = normalized_env(root, epoch)
    out.mkdir(parents=True, exist_ok=True)
    notes = []
    if dirty:
        notes.append("built from a DIRTY working tree (--allow-dirty); source tarball is tracked files only")
    kinds = {"none": set(), "cargo": {"cargo"}, "web": {"web"},
             "all": {"cargo", "web"}}[compiled]
    if not kinds:
        notes.append("compiled artifacts not requested (--compiled none): source+SBOM bundle only")
    tarball_name = f"osiris-eye-{commit[:12]}-source.tar.gz"
    (out / tarball_name).write_bytes(source_tarball(root, commit[:12], epoch))
    sbom = build_release_sbom(root, epoch)
    (out / SBOM).write_text(json.dumps(sbom, indent=2, sort_keys=True) + "\n")
    compiled_artifacts, compiled_notes = build_compiled(
        root, out, epoch, env, kinds, allow_missing)
    notes.extend(compiled_notes)
    artifact_names = sorted([tarball_name, SBOM] + compiled_artifacts)
    artifacts = [{"path": name, "sha256": sha256_bytes((out / name).read_bytes()),
                  "size": (out / name).stat().st_size} for name in artifact_names]
    manifest = {
        "schema": "osiris.release-manifest.v1",
        "paper_only": True, "live_trading_authorized": False,
        "signed": False,
        "signing_note": ("unsigned until a human runs the draft-release workflow; "
                         "see docs/RELEASE_PIPELINE.md"),
        "git_commit": commit, "source_date_epoch": epoch,
        "built_at_utc": datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "toolchains": {name: tool_version(name, env) for name in
                       ("python3",) + (("cargo", "rustc") if "cargo" in kinds else ())
                       + (("node", "npm") if "web" in kinds else ())},
        "compiled": compiled,
        "completeness": notes or ["full bundle as requested"],
        "sbom_components": len(sbom["components"]),
        "artifacts": artifacts,
        "manifest_note": f"{MANIFEST} and {SUMS} hash every artifact above; they do not hash themselves",
    }
    (out / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    sums = "".join(f"{a['sha256']}  {a['path']}\n" for a in artifacts)
    sums += f"{sha256_bytes((out / MANIFEST).read_bytes())}  {MANIFEST}\n"
    (out / SUMS).write_text(sums)
    return manifest


def verify(out: Path) -> list[str]:
    """Return list of problems (empty = verified). Fail-closed on any drift."""
    problems = []
    manifest_path = out / MANIFEST
    if not manifest_path.is_file():
        return [f"{MANIFEST} missing in {out}"]
    try:
        manifest = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as err:
        return [f"{MANIFEST} is not valid JSON: {err}"]
    if manifest.get("paper_only") is not True:
        problems.append("manifest paper_only is not true")
    if manifest.get("live_trading_authorized") is not False:
        problems.append("manifest live_trading_authorized is not false")
    listed = {}
    for entry in manifest.get("artifacts", []):
        listed[entry["path"]] = entry
        path = out / entry["path"]
        if not path.is_file():
            problems.append(f"artifact missing: {entry['path']}")
        elif sha256_bytes(path.read_bytes()) != entry["sha256"]:
            problems.append(f"sha256 mismatch: {entry['path']}")
        elif path.stat().st_size != entry["size"]:
            problems.append(f"size mismatch: {entry['path']}")
    on_disk = {str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()}
    expected = set(listed) | {MANIFEST, SUMS}
    for extra in sorted(on_disk - expected):
        problems.append(f"unlisted file in bundle: {extra}")
    for missing in sorted(expected - on_disk):
        problems.append(f"listed file absent: {missing}")
    sums_path = out / SUMS
    if sums_path.is_file():
        for line in sums_path.read_text().splitlines():
            digest, _, name = line.partition("  ")
            target = out / name
            if not target.is_file() or sha256_bytes(target.read_bytes()) != digest:
                problems.append(f"{SUMS} entry does not verify: {name}")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--root", type=Path, default=ROOT)
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--source-date-epoch", type=int)
    b.add_argument("--compiled", choices=("none", "cargo", "web", "all"), default="all")
    b.add_argument("--allow-dirty", action="store_true")
    b.add_argument("--allow-missing-toolchain", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            manifest = build(args.root.resolve(), args.out, args.source_date_epoch,
                             args.compiled, args.allow_dirty, args.allow_missing_toolchain)
            print(f"release bundle: {len(manifest['artifacts'])} artifacts, "
                  f"commit {manifest['git_commit'][:12]}, unsigned, paper-only -> {args.out}")
            for note in manifest["completeness"]:
                print(f"  completeness: {note}")
        else:
            problems = verify(args.out)
            for problem in problems:
                print(f"verify: FAIL: {problem}", file=sys.stderr)
            print(f"release bundle verify: {'FAIL' if problems else 'PASS'} ({args.out})")
            return 1 if problems else 0
    except (ValueError, OSError) as err:
        print(f"reproducible release build: FAIL: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
