import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from token_rotation import (
    TOKEN_CHARSET, check_environment, check_text, generate_token, main,
    rotation_plan, validate_token,
)

STRONG = "aB3xY9qW7zK2mN8pR4sT6v"  # test fixture only, never a real token


class GeneratorTests(unittest.TestCase):
    def test_length_charset_and_uniqueness(self):
        tokens = [generate_token() for _ in range(200)]
        self.assertTrue(all(len(t) == 43 for t in tokens))
        self.assertTrue(all(set(t) <= TOKEN_CHARSET for t in tokens))
        self.assertEqual(len(set(tokens)), len(tokens))
        self.assertTrue(all(validate_token(t) is None for t in tokens))

    def test_explicit_lengths_and_refusals(self):
        self.assertEqual(len(generate_token(32)), 32)
        self.assertEqual(len(generate_token(128)), 128)
        for bad in (0, 15, 16, 31, 129, -1):
            with self.assertRaises(ValueError):
                generate_token(bad)


class ValidatorTests(unittest.TestCase):
    def test_accepts_strong(self):
        self.assertIsNone(validate_token(STRONG))
        self.assertIsNone(validate_token(generate_token(32)))

    def test_rejects_short(self):
        for value in ("", "x", "aB3xY9qW7zK2mN8"):  # 15 chars
            self.assertIsNotNone(validate_token(value))
        self.assertEqual(validate_token("aB3xY9qW7zK2mN8"), "too_short_under_16")

    def test_rejects_low_entropy_and_placeholders(self):
        for value in ("a" * 32, "abcd" * 8, "1234567890123456",
                      "abcdefghijklmnop", "passwordpassword",
                      "changeme-changeme-1234", "your-token-here-please",
                      "aaaaabbbbbcccccddddd", "  " + STRONG, STRONG + " "):
            self.assertIsNotNone(validate_token(value), value[:4])


class CheckerTests(unittest.TestCase):
    def test_env_file_findings_are_redacted(self):
        weak = "shorty"
        text = f"OSIRIS_API_TOKEN={weak}\nOSIRIS_SESSION_SECRET={STRONG}\nOTHER=ok\n"
        findings = check_text(text, "test.env")
        joined = "\n".join(findings)
        self.assertIn("OSIRIS_API_TOKEN", joined)
        self.assertIn("too_short_under_16", joined)
        self.assertNotIn(weak, joined)
        self.assertNotIn(STRONG, joined)

    def test_admin_json_roles_and_shared_values(self):
        shared = STRONG
        text = "OSIRIS_ADMIN_TOKENS=" + json.dumps(
            {"viewer": shared, "operator": shared, "analyst": "tiny"})
        findings = check_text(text, "admin.env")
        joined = "\n".join(findings)
        self.assertIn("shared_value_with", joined)
        self.assertIn("OSIRIS_ADMIN_TOKENS[analyst]", joined)
        self.assertNotIn(shared, joined)
        self.assertNotIn("tiny", joined)

    def test_json_config_and_reference_names_ignored(self):
        text = json.dumps({
            "OSIRIS_API_TOKEN": "weak",
            "OSIRIS_KEY_RING_FILE": "/run/secrets/ring.json",
            "OSIRIS_EVIDENCE_PUBLIC_KEY": "short",
        })
        findings = check_text(text, "config.json")
        self.assertEqual(len(findings), 1)
        self.assertIn("OSIRIS_API_TOKEN", findings[0])
        self.assertNotIn("weak", findings[0])

    def test_environment_scan_redacts(self):
        findings = check_environment(
            {"OSIRIS_API_TOKEN": "nope", "PATH": "/usr/bin"})
        self.assertEqual(len(findings), 1)
        self.assertNotIn("nope", findings[0])

    def test_clean_config_passes(self):
        text = f"OSIRIS_API_TOKEN={STRONG}\nOSIRIS_ENV=staging\n"
        self.assertEqual(check_text(text, "ok.env"), [])


class CliTests(unittest.TestCase):
    def test_rotate_plan_names_only(self):
        lines = rotation_plan(["OSIRIS_API_TOKEN", "OSIRIS_ADMIN_TOKENS"])
        joined = "\n".join(lines)
        self.assertIn("OSIRIS_API_TOKEN", joined)
        self.assertIn("rollback", joined)
        with self.assertRaises(ValueError):
            rotation_plan(["not-a-name"])
        with self.assertRaises(ValueError):
            rotation_plan(["OSIRIS_API_TOKEN", "OSIRIS_API_TOKEN"])

    def test_generate_cli_prints_once_and_refuses_weak(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["generate", "--name", "OSIRIS_API_TOKEN"]), 0)
        name, _, token = out.getvalue().strip().partition("=")
        self.assertEqual(name, "OSIRIS_API_TOKEN")
        self.assertGreaterEqual(len(token), 32)
        self.assertNotIn(token, err.getvalue())
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(
                main(["generate", "--name", "OSIRIS_API_TOKEN", "--length", "16"]), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
