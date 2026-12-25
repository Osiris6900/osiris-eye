"""Regression: quickstart must not strand the user at dashboard Connect.

A fresh clone has no OSIRIS_ADMIN_TOKENS configured, so the admin /
control-plane routes fail closed and the dashboard Connect box can
never succeed. scripts/quickstart.sh therefore mints a strong one-run
analyst token when the variable is unset/empty (and the API is being
started), exports it for the API child, and prints it once with a
do-not-share warning. A preset value is left untouched and never
printed; --web-only mints nothing.

The real script is executed against a stub tree (stub uvicorn / npm
that record the environment they inherit), so no server, install, or
network is involved. Paper-only throughout.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "quickstart.sh"
QUICKSTART_MD = ROOT / "QUICKSTART.md"

TOKEN_LINE = re.compile(
    r"^Dashboard Connect token \(analyst, this run only\): ([0-9a-f]{64})$",
    re.MULTILINE,
)
PRESET = json.dumps({"analyst": "fixture-preset-analyst-token-0001"})


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _stub_tree(tmp_path: Path) -> Path:
    """Minimal repo layout quickstart.sh expects, with stub children."""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copyfile(SCRIPT, root / "scripts" / "quickstart.sh")
    (root / "apps" / "web").mkdir(parents=True)
    venv_bin = root / "services" / "quant-api" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    # Existing venv python: quickstart must not try to create/install.
    (venv_bin / "python").symlink_to(sys.executable)
    # Stub API child: record the inherited token env, then exit 0.
    _write_executable(
        venv_bin / "uvicorn",
        "#!/bin/sh\n"
        'printf %s "${OSIRIS_ADMIN_TOKENS-__UNSET__}" > "$STUB_ENV_FILE"\n',
    )
    # Stub npm for --web-only: same recording, no dev server.
    _write_executable(
        tmp_path / "bin" / "npm",
        "#!/bin/sh\n"
        'printf %s "${OSIRIS_ADMIN_TOKENS-__UNSET__}" > "$STUB_ENV_FILE"\n',
    )
    return root


def _run(tmp_path: Path, *args: str, admin_tokens: str | None) -> tuple[str, str]:
    root = _stub_tree(tmp_path)
    env_file = tmp_path / "child-env.txt"
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "OSIRIS_QUICKSTART_SKIP_INSTALL": "1",
        "STUB_ENV_FILE": str(env_file),
    }
    env.pop("OSIRIS_ADMIN_TOKENS", None)
    env.pop("OSIRIS_RUST_VERIFIERS_ENV_FILE", None)
    env.pop("OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS", None)
    if admin_tokens is not None:
        env["OSIRIS_ADMIN_TOKENS"] = admin_tokens
    proc = subprocess.run(
        ["bash", str(root / "scripts" / "quickstart.sh"), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout, env_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("admin_tokens", [None, ""])
def test_unset_or_empty_admin_tokens_mints_one_run_analyst_token(
    tmp_path: Path, admin_tokens: str | None,
) -> None:
    stdout, child_env = _run(tmp_path, "--api-only", admin_tokens=admin_tokens)
    matches = TOKEN_LINE.findall(stdout)
    assert len(matches) == 1, stdout  # printed exactly once
    token = matches[0]
    assert "share/screenshot mat karo" in stdout
    # The API child inherits exactly that token, as the analyst role.
    assert json.loads(child_env) == {"analyst": token}
    assert "live_trading_authorized=false" in stdout


def test_each_run_mints_a_fresh_token(tmp_path: Path) -> None:
    first, _ = _run(tmp_path / "a", "--api-only", admin_tokens=None)
    second, _ = _run(tmp_path / "b", "--api-only", admin_tokens=None)
    assert TOKEN_LINE.search(first).group(1) != TOKEN_LINE.search(second).group(1)


def test_preset_admin_tokens_untouched_and_never_printed(tmp_path: Path) -> None:
    stdout, child_env = _run(tmp_path, "--api-only", admin_tokens=PRESET)
    assert child_env == PRESET
    assert "fixture-preset-analyst-token-0001" not in stdout
    assert "Dashboard Connect token" not in stdout


def test_web_only_mints_no_token(tmp_path: Path) -> None:
    stdout, child_env = _run(tmp_path, "--web-only", admin_tokens=None)
    assert child_env == "__UNSET__"
    assert "Dashboard Connect token" not in stdout


def test_quickstart_docs_describe_token_and_current_keyless_count() -> None:
    text = QUICKSTART_MD.read_text(encoding="utf-8")
    assert "Dashboard Connect token (analyst, this run only)" in text
    assert "share/screenshot mat karo" in text
    assert "19 keyless sources are registered in total" in text
    assert "14 keyless sources" not in text
