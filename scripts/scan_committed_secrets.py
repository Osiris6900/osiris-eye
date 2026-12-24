"""Fail when a tracked file is a private key, a known token, or a dotenv file.

Content is scanned as UTF-8 and, when NUL bytes suggest UTF-16, as
UTF-16LE/BE as well -- re-encoding a token must not hide it. A tracked
path that is missing from the worktree (sparse checkout, deleted after
staging) was not scanned and fails closed instead of being skipped.

The scanner prints kinds and paths only. It does not print the matched secret.
``.env.example`` is allowed. Fixture strings that mention a key header without a
key body are not treated as private keys.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY-----"
    r"(?P<body>.*?)"
    r"-----END (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY-----"
    r"|-----BEGIN PGP PRIVATE KEY BLOCK-----"
    r"(?P<pgp_body>.*?)"
    r"-----END PGP PRIVATE KEY BLOCK-----",
    re.DOTALL,
)


def _has_private_key(text: str) -> bool:
    # A real PEM body wraps at 64 columns; requiring one line missed every
    # genuine key. Require a plausible base64 body between BEGIN and END so
    # a bare header mention in docs/fixtures still does not flag.
    for match in _PRIVATE_KEY.finditer(text):
        body = re.sub(r"^[A-Za-z-]+:[^\n]*$", "",
                      match.group("body") or match.group("pgp_body") or "",
                      flags=re.MULTILINE)
        if len(re.sub(r"[^A-Za-z0-9+/=]", "", body)) >= 32:
            return True
    return False
_TOKEN = re.compile(
    # GitHub: classic PAT, fine-grained PAT, and OAuth/app/installation/
    # refresh tokens (gho_/ghu_/ghs_/ghr_ were previously unscanned).
    r"gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|xapp-[A-Za-z0-9-]{10,}"
    r"|sk_live_[A-Za-z0-9]{16,}"
    r"|glpat-[A-Za-z0-9_\-]{20,}"
    r"|AIza[0-9A-Za-z_\-]{35}"
    r"|npm_[A-Za-z0-9]{36}"
    r"|pypi-[A-Za-z0-9_\-]{20,}"
    r"|tskey-(?:api|auth|client)-[A-Za-z0-9\-]{20,}"
    r"|sk-ant-[A-Za-z0-9_\-]{20,}"
    r"|sk-proj-[A-Za-z0-9_\-]{20,}"
    r"|AGE-SECRET-KEY-[A-Z0-9]{20,}"
    r"|hf_[A-Za-z0-9]{20,}"  # Hugging Face; redaction already knew it
    r"|dop_v1_[a-f0-9]{64}"
    r"|SG\.[A-Za-z0-9_\-]{22}\.[A-Za-z0-9_\-]{43}"
)


def repository_root() -> Path:
    start = Path(__file__).resolve().parent
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    raise SystemExit("repository_root_not_found")


def _is_dotenv(path: Path) -> bool:
    name = path.name
    if name.endswith(".example"):
        return False
    return (
        name in (".env", ".envrc")
        or name.startswith(".env.")
        or name.endswith(".env")
    )


_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".ppk", ".keystore")


def _decoded_texts(raw: bytes) -> list[str]:
    texts = [raw.decode("utf-8", errors="ignore")]
    if b"\x00" in raw:
        # UTF-16 encoded secrets have a NUL beside every ASCII byte; scan
        # both byte orders so re-encoding cannot hide a token or key.
        texts.append(raw.decode("utf-16-le", errors="ignore"))
        texts.append(raw.decode("utf-16-be", errors="ignore"))
    return texts


def scan_paths(paths) -> list[dict]:
    findings = []
    for path in paths:
        path = Path(path)
        if _is_dotenv(path):
            findings.append({"path": str(path), "kind": "dotenv_file"})
        if path.name.lower().endswith(_SENSITIVE_SUFFIXES):
            findings.append({"path": str(path), "kind": "key_file"})
        if not path.is_file():
            # A tracked path missing from the worktree (sparse checkout, or
            # deleted after `git add`) still enters the commit; it was not
            # scanned, so fail closed rather than report a clean scan.
            findings.append({"path": str(path), "kind": "unreadable_file"})
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            # A tracked file that cannot be read was not scanned; skipping
            # it would report a clean scan that never happened.
            findings.append({"path": str(path), "kind": "unreadable_file"})
            continue
        texts = _decoded_texts(raw)
        if any(_has_private_key(text) for text in texts):
            findings.append({"path": str(path), "kind": "private_key"})
        if any(_TOKEN.search(text) for text in texts):
            findings.append({"path": str(path), "kind": "api_token"})
    return findings


def scan_repository(root: Path | None = None) -> list[dict]:
    root = repository_root() if root is None else Path(root)
    completed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    )
    paths = [root / name.decode() for name in completed.stdout.split(b"\0") if name]
    return scan_paths(paths)


def main() -> int:
    findings = scan_repository()
    if findings:
        for item in findings:
            print(f"{item['kind']}:{item['path']}", file=sys.stderr)
        return 1
    print("committed_secrets: none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
