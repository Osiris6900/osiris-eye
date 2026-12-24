"""Regression: CI secret scanner must catch real (multi-line) PEM keys.

A real PEM body wraps at 64 columns, so BEGIN/END span many lines. The old
regex only matched a single-line body, letting a committed private key pass
CI. An unreadable tracked file must also fail closed, not be skipped.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_committed_secrets import scan_paths  # noqa: E402


def _pem(body_lines, label="PRIVATE KEY"):
    return (f"-----BEGIN {label}-----\n" + "\n".join(body_lines)
            + f"\n-----END {label}-----\n")


class ScanCommittedSecretsTests(unittest.TestCase):
    def _scan(self, text, name="leak.txt"):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / name
            path.write_text(text)
            return scan_paths([path])

    def test_multiline_pem_private_key_is_flagged(self):
        findings = self._scan(_pem(["A" * 64, "B" * 64, "C" * 20]))
        self.assertEqual([f["kind"] for f in findings], ["private_key"])

    def test_multiline_openssh_key_is_flagged(self):
        findings = self._scan(_pem(["A" * 70, "B" * 70], "OPENSSH PRIVATE KEY"))
        self.assertEqual([f["kind"] for f in findings], ["private_key"])

    def test_header_mention_without_body_is_not_flagged(self):
        findings = self._scan("docs mention -----BEGIN PRIVATE KEY----- only\n")
        self.assertEqual(findings, [])

    def test_github_app_and_other_provider_tokens_are_flagged(self):
        for token in (
            "ghs_" + "A" * 36,          # GitHub App installation token
            "gho_" + "A" * 36,          # GitHub OAuth token
            "glpat-" + "A" * 20,
            "tskey-api-" + "A" * 40,    # Tailscale API key
            "npm_" + "A" * 36,
            "AGE-SECRET-KEY-" + "A" * 58,
            "hf_" + "A" * 34,          # Hugging Face token
        ):
            with self.subTest(token=token[:12]):
                findings = self._scan("value = " + token + "\n")
                self.assertEqual([f["kind"] for f in findings], ["api_token"])

    def test_pgp_private_key_block_is_flagged(self):
        findings = self._scan(_pem(["A" * 64, "B" * 64], "PGP PRIVATE KEY BLOCK"))
        self.assertEqual([f["kind"] for f in findings], ["private_key"])

    def test_utf16_encoded_token_is_flagged(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "leak.txt"
            path.write_bytes(("ghp_" + "A" * 36).encode("utf-16-le"))
            findings = scan_paths([path])
        self.assertEqual([f["kind"] for f in findings], ["api_token"])

    def test_missing_tracked_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            findings = scan_paths([Path(folder) / "deleted-after-add.txt"])
        self.assertEqual([f["kind"] for f in findings], ["unreadable_file"])

    def test_sensitive_filenames_are_flagged(self):
        for name, kind in ((".envrc", "dotenv_file"), ("prod.env", "dotenv_file"),
                           ("server.pem", "key_file"), ("id.key", "key_file")):
            with self.subTest(name=name):
                findings = self._scan("placeholder\n", name=name)
                self.assertIn(kind, [f["kind"] for f in findings])
        self.assertEqual(self._scan("placeholder\n", name=".env.example"), [])

    def test_unreadable_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tracked.txt"
            path.write_text("hello\n")
            with mock.patch.object(Path, "read_bytes", side_effect=OSError("denied")):
                findings = scan_paths([path])
        self.assertEqual([f["kind"] for f in findings], ["unreadable_file"])


if __name__ == "__main__":
    unittest.main()
