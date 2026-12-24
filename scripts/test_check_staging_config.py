import json
import unittest
from pathlib import Path

from check_staging_config import check_staging_config

_REGISTRY = json.loads(
    (Path(__file__).resolve().parents[1] / "config" / "rust_verifier_bridges.json")
    .read_text(encoding="utf-8"))

GOOD = dict(OSIRIS_ENV="staging", OSIRIS_API_TOKEN="token", OSIRIS_OBSERVATION_HMAC_KEY="staging-test-secret-0123", OSIRIS_TRUSTED_PEERS="peer-a", OSIRIS_LIVE_TRADING_ENABLED="0")
for _bridge in _REGISTRY["bridges"]:
    GOOD[_bridge["bin_env"]] = f"/opt/osiris/bin/{_bridge['binary']}"
    GOOD[_bridge["sha256_env"]] = "a" * 64
    GOOD[_bridge["required_env"]] = "1"
    for _extra in _bridge["extra_env"]:
        GOOD[_extra] = "/opt/osiris/operator-path"

class StagingConfigTests(unittest.TestCase):
    def test_valid_staging(self):
        self.assertTrue(check_staging_config(GOOD)["ready"])

    def test_missing_secret_is_blocked(self):
        self.assertFalse(check_staging_config({**GOOD, "OSIRIS_API_TOKEN": ""})["ready"])

    def test_weak_hmac_key_is_blocked(self):
        # Under 16 characters quant-api reports trust_not_configured.
        result = check_staging_config({**GOOD, "OSIRIS_OBSERVATION_HMAC_KEY": "x" * 15})
        self.assertFalse(result["ready"])
        self.assertIn("OSIRIS_OBSERVATION_HMAC_KEY_too_short", result["failed_checks"])
        self.assertTrue(check_staging_config(
            {**GOOD, "OSIRIS_OBSERVATION_HMAC_KEY": "x" * 16})["ready"])

    def test_python_only_staging_is_blocked(self):
        env = {k: v for k, v in GOOD.items() if not k.endswith("_REQUIRED")}
        result = check_staging_config(env)
        self.assertFalse(result["ready"])
        self.assertTrue(any(c.startswith("rust_verifier_required_not_1:")
                            for c in result["failed_checks"]))

    def test_unpinned_digest_is_blocked(self):
        bridge = _REGISTRY["bridges"][0]
        env = {**GOOD, bridge["sha256_env"]: "REPLACE_WITH_PINNED_SHA256"}
        self.assertFalse(check_staging_config(env)["ready"])

    def test_live_trading_is_blocked(self):
        self.assertFalse(check_staging_config({**GOOD, "OSIRIS_LIVE_TRADING_ENABLED": "1"})["ready"])

    def test_non_string_live_flag_is_blocked_not_crash(self):
        self.assertFalse(check_staging_config(
            {**GOOD, "OSIRIS_LIVE_TRADING_ENABLED": 1})["ready"])
        self.assertFalse(check_staging_config(
            {**GOOD, "OSIRIS_LIVE_TRADING_ENABLED": True})["ready"])

    def test_non_mapping_env_is_blocked_not_crash(self):
        self.assertFalse(check_staging_config(None)["ready"])

    def test_empty_bridge_registry_does_not_waive_bridges(self):
        import check_staging_config as staging
        from unittest import mock
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "bridges.json"
            registry.write_text(json.dumps({"bridges": []}))
            with mock.patch.object(staging, "_REGISTRY", registry):
                result = check_staging_config(GOOD)
        self.assertFalse(result["ready"])
        self.assertIn("rust_verifier_registry_empty", result["failed_checks"])

    def test_malformed_bridge_entry_is_blocked_not_crash(self):
        import check_staging_config as staging
        from unittest import mock
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "bridges.json"
            registry.write_text(json.dumps({"bridges": ["oops", {"name": "x"}]}))
            with mock.patch.object(staging, "_REGISTRY", registry):
                result = check_staging_config(GOOD)
        self.assertFalse(result["ready"])

if __name__ == "__main__":
    unittest.main()
