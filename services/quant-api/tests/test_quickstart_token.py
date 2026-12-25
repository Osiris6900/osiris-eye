"""Regression: quickstart must not strand the user at dashboard Connect.

A fresh clone has no OSIRIS_ADMIN_TOKENS configured, so the admin /
control-plane routes fail closed and the dashboard Connect box can
never succeed. scripts/quickstart.sh therefore mints a strong one-run
analyst token when the variable is unset/empty (and the API is being
started) and exports it for the API child. In default mode the token
goes to the Vite dev-server process only, so the dashboard
auto-connects with no copy-paste and the token is never printed or
sent to the browser; --api-only prints it once with a do-not-share
warning for manual Connect. A preset value is left untouched, never
printed, and never auto-connects; --web-only mints nothing.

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
    # Stub API child: record the inherited token env, then linger
    # briefly so quickstart's wait/cleanup cannot kill the web stub
    # before it records its own env in default (both-children) mode.
    _write_executable(
        venv_bin / "uvicorn",
        "#!/bin/sh\n"
        'printf "%s|DB=%s" "${OSIRIS_ADMIN_TOKENS-__UNSET__}" '
        '"${OSIRIS_CONTROL_DB-__UNSET__}" > "$STUB_ENV_FILE"\n'
        "sleep 1\n",
    )
    # Stub npm: record the web-child env (auto-connect flag/token and
    # whether OSIRIS_ADMIN_TOKENS leaked in), no dev server.
    _write_executable(
        tmp_path / "bin" / "npm",
        "#!/bin/sh\n"
        'printf "%s|%s|%s" "${OSIRIS_QUICKSTART_AUTO_CONNECT-__UNSET__}" '
        '"${OSIRIS_QUICKSTART_ANALYST_TOKEN-__UNSET__}" '
        '"${OSIRIS_ADMIN_TOKENS-__UNSET__}" > "$STUB_ENV_FILE.web"\n',
    )
    return root


def _run(tmp_path: Path, *args: str, admin_tokens: str | None,
         control_db: str | None = None) -> tuple[str, str, str]:
    root = _stub_tree(tmp_path)
    env_file = tmp_path / "child-env.txt"
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "OSIRIS_QUICKSTART_SKIP_INSTALL": "1",
        "STUB_ENV_FILE": str(env_file),
    }
    env.pop("OSIRIS_ADMIN_TOKENS", None)
    env.pop("OSIRIS_CONTROL_DB", None)
    env.pop("OSIRIS_QUICKSTART_AUTO_CONNECT", None)
    env.pop("OSIRIS_QUICKSTART_ANALYST_TOKEN", None)
    env.pop("OSIRIS_RUST_VERIFIERS_ENV_FILE", None)
    env.pop("OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS", None)
    if admin_tokens is not None:
        env["OSIRIS_ADMIN_TOKENS"] = admin_tokens
    if control_db is not None:
        env["OSIRIS_CONTROL_DB"] = control_db
    proc = subprocess.run(
        ["bash", str(root / "scripts" / "quickstart.sh"), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    api_env = env_file.read_text(encoding="utf-8") if env_file.exists() else "__NONE__"
    web_file = Path(str(env_file) + ".web")
    web_env = web_file.read_text(encoding="utf-8") if web_file.exists() else "__NONE__"
    return proc.stdout, api_env, web_env


@pytest.mark.parametrize("admin_tokens", [None, ""])
def test_unset_or_empty_admin_tokens_mints_one_run_analyst_token(
    tmp_path: Path, admin_tokens: str | None,
) -> None:
    stdout, child_env, _web_env = _run(tmp_path, "--api-only", admin_tokens=admin_tokens)
    matches = TOKEN_LINE.findall(stdout)
    assert len(matches) == 1, stdout  # printed exactly once
    token = matches[0]
    assert "share/screenshot mat karo" in stdout
    # The API child inherits exactly that token, as the analyst role.
    assert json.loads(child_env.split("|DB=")[0]) == {"analyst": token}
    assert "live_trading_authorized=false" in stdout


def test_each_run_mints_a_fresh_token(tmp_path: Path) -> None:
    first, _, _ = _run(tmp_path / "a", "--api-only", admin_tokens=None)
    second, _, _ = _run(tmp_path / "b", "--api-only", admin_tokens=None)
    assert TOKEN_LINE.search(first).group(1) != TOKEN_LINE.search(second).group(1)


def test_preset_admin_tokens_untouched_and_never_printed(tmp_path: Path) -> None:
    stdout, child_env, _web_env = _run(tmp_path, "--api-only", admin_tokens=PRESET)
    assert child_env.split("|DB=")[0] == PRESET
    assert "fixture-preset-analyst-token-0001" not in stdout
    assert "Dashboard Connect token" not in stdout


def test_web_only_mints_no_token(tmp_path: Path) -> None:
    stdout, _api_env, web_env = _run(tmp_path, "--web-only", admin_tokens=None)
    assert web_env == "__UNSET__|__UNSET__|__UNSET__"
    assert "Dashboard Connect token" not in stdout
    assert "auto-connect" not in stdout


def test_default_mode_auto_connects_without_printing_token(tmp_path: Path) -> None:
    stdout, api_env, web_env = _run(tmp_path, admin_tokens=None)
    # Nothing token-shaped reaches the terminal.
    assert TOKEN_LINE.search(stdout) is None, stdout
    assert "Dashboard auto-connect: on" in stdout
    assert "live_trading_authorized=false" in stdout
    # API child gets the minted analyst token; web child gets the same
    # token for proxy injection only, and OSIRIS_ADMIN_TOKENS is scrubbed.
    token = json.loads(api_env.split("|DB=")[0])["analyst"]
    assert re.fullmatch(r"[0-9a-f]{64}", token)
    assert token not in stdout
    assert web_env == f"1|{token}|__UNSET__"


def test_preset_tokens_never_auto_connect(tmp_path: Path) -> None:
    stdout, api_env, web_env = _run(tmp_path, admin_tokens=PRESET)
    assert api_env.split("|DB=")[0] == PRESET
    assert "fixture-preset-analyst-token-0001" not in stdout
    assert "auto-connect" not in stdout
    # No flag, no token, and the preset does not leak to the web child.
    assert web_env == "__UNSET__|__UNSET__|__UNSET__"


def test_quickstart_docs_describe_token_and_current_keyless_count() -> None:
    text = QUICKSTART_MD.read_text(encoding="utf-8")
    assert "Dashboard Connect token (analyst, this run only)" in text
    assert "share/screenshot mat karo" in text
    assert "auto-connect" in text
    assert "19 keyless sources are registered in total" in text
    assert "14 keyless sources" not in text


def test_unset_control_db_defaults_to_repo_local_data_file(tmp_path: Path) -> None:
    # Regression (503 photo): token minted but OSIRIS_CONTROL_DB unset
    # made /control-plane/dashboard fail closed 503 forever.
    stdout, api_env, _web_env = _run(tmp_path, admin_tokens=None)
    assert api_env.endswith("|DB=" + str(tmp_path / "repo" / "data" / "control.sqlite3"))
    assert "Control DB:" in stdout


def test_preset_control_db_untouched(tmp_path: Path) -> None:
    preset = str(tmp_path / "elsewhere" / "control.sqlite3")
    stdout, api_env, _web_env = _run(
        tmp_path, "--api-only", admin_tokens=PRESET, control_db=preset)
    assert api_env.endswith("|DB=" + preset)
    assert "Control DB:" not in stdout


def test_web_only_sets_no_control_db(tmp_path: Path) -> None:
    stdout, _api_env, _web_env = _run(tmp_path, "--web-only", admin_tokens=None)
    assert "Control DB:" not in stdout
