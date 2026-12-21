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

    def test_unreadable_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tracked.txt"
            path.write_text("hello\n")
            with mock.patch.object(Path, "read_text", side_effect=OSError("denied")):
                findings = scan_paths([path])
        self.assertEqual([f["kind"] for f in findings], ["unreadable_file"])


if __name__ == "__main__":
    unittest.main()
