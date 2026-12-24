"""Fail-closed staging configuration validator; no secrets are printed.

Staging is a deployment, so every digest-pinned Rust verifier bridge in
``config/rust_verifier_bridges.json`` must be REQUIRED=1 with a pinned
binary path + SHA-256 present (digest *verification* is the preflight in
``scripts/pin_rust_verifiers.py check``). Python-only staging is refused.
"""
import json
import os
import re
from pathlib import Path

_REGISTRY = Path(__file__).resolve().parents[1] / "config" / "rust_verifier_bridges.json"
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _env_str(env, key):
    value = env.get(key, "") if isinstance(key, str) and key else ""
    return value if isinstance(value, str) else ""


def _rust_bridge_failures(env):
    try:
        bridges = json.loads(_REGISTRY.read_text(encoding="utf-8"))["bridges"]
    except (OSError, ValueError, KeyError, TypeError):
        return ["rust_verifier_registry_unreadable"]
    # An empty/malformed registry must not silently waive every bridge:
    # staging with zero verified Rust bridges is Python-only staging.
    if not isinstance(bridges, list) or not bridges:
        return ["rust_verifier_registry_empty"]
    failures = []
    for bridge in bridges:
        if not isinstance(bridge, dict):
            failures.append("rust_verifier_registry_entry_invalid")
            continue
        name = bridge.get("name", "unknown")
        if not isinstance(name, str) or not name.strip():
            failures.append("rust_verifier_registry_entry_invalid")
            continue
        extra_env = bridge.get("extra_env", [])
        if (not all(isinstance(bridge.get(k), str) and bridge[k].strip()
                    for k in ("required_env", "bin_env", "sha256_env"))
                or not isinstance(extra_env, list)
                or not all(isinstance(e, str) and e.strip() for e in extra_env)):
            failures.append(f"rust_verifier_registry_entry_invalid:{name}")
            continue
        if _env_str(env, bridge["required_env"]).strip() != "1":
            failures.append(f"rust_verifier_required_not_1:{name}")
        if not _env_str(env, bridge["bin_env"]).strip():
            failures.append(f"rust_verifier_bin_missing:{name}")
        if not _SHA_RE.match(_env_str(env, bridge["sha256_env"]).strip().lower()):
            failures.append(f"rust_verifier_sha256_invalid:{name}")
        for extra in extra_env:
            if not _env_str(env, extra).strip():
                failures.append(f"rust_verifier_extra_env_missing:{name}:{extra}")
    return failures


def check_staging_config(env):
    if not hasattr(env, "get"):
        return {"ready": False, "failed_checks": ["env_must_be_a_mapping"]}
    required = ("OSIRIS_API_TOKEN", "OSIRIS_OBSERVATION_HMAC_KEY", "OSIRIS_TRUSTED_PEERS")
    missing = [key for key in required if not isinstance(env.get(key), str) or not env[key].strip()]
    # quant-api treats an HMAC key under 16 characters as not configured
    # (osiris.paper-signal.v2 contract); staging must not pass a config
    # the service will reject fail-closed at request time.
    hmac_key = env.get("OSIRIS_OBSERVATION_HMAC_KEY")
    if isinstance(hmac_key, str) and hmac_key.strip() and len(hmac_key) < 16:
        missing.append("OSIRIS_OBSERVATION_HMAC_KEY_too_short")
    if env.get("OSIRIS_ENV") != "staging":
        missing.append("OSIRIS_ENV_must_be_staging")
    live_flag = env.get("OSIRIS_LIVE_TRADING_ENABLED", "0")
    if not isinstance(live_flag, str) or live_flag.strip().lower() not in ("0", "false"):
        missing.append("live_trading_must_be_disabled")
    missing.extend(_rust_bridge_failures(env))
    return {"ready": not missing, "failed_checks": missing}


if __name__ == "__main__":
    result = check_staging_config(os.environ)
    print("staging config valid" if result["ready"] else "staging config blocked: " + ", ".join(result["failed_checks"]))
    raise SystemExit(0 if result["ready"] else 1)
