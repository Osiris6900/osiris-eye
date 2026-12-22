#!/usr/bin/env python3
"""Fail-closed offline data quality and timestamp skew guard.

This module never claims independent provider authentication, market truth or
live order authorization. Timestamp comparisons use an injected trusted clock.
"""
from __future__ import annotations
import math
from statistics import median


def inspect_observations(observations: object, *, now_ms: int,
                         max_age_ms: int = 5000, max_future_skew_ms: int = 1000) -> dict:
    if (type(now_ms) is not int or now_ms < 0 or
            type(max_age_ms) is not int or max_age_ms < 0 or
            type(max_future_skew_ms) is not int or max_future_skew_ms < 0):
        return {"status": "rejected", "reason": "invalid_clock_configuration",
                "live_trading_authorized": False}
    if not isinstance(observations, list) or not 1 <= len(observations) <= 1000:
        return {"status": "rejected", "reason": "invalid_observation_count",
                "live_trading_authorized": False}
    ids = {}
    observed = {}
    prices_by_instrument = {}
    findings = []
    for index, observation in enumerate(observations):
        required = {"observation_id", "provider", "instrument", "observed_at_ms", "price"}
        if not isinstance(observation, dict) or set(observation) != required:
            return {"status": "rejected", "reason": "invalid_observation_shape",
                    "index": index, "live_trading_authorized": False}
        oid, provider, instrument = (observation[k] for k in
                                     ("observation_id", "provider", "instrument"))
        if any(not isinstance(v, str) or not v.strip() or len(v) > 128
               for v in (oid, provider, instrument)):
            return {"status": "rejected", "reason": "invalid_identity",
                    "index": index, "live_trading_authorized": False}
        timestamp = observation["observed_at_ms"]
        price = observation["price"]
        try:
            valid_price = type(price) in (int, float) and math.isfinite(price) and price > 0
        except OverflowError:
            valid_price = False
        if (type(timestamp) is not int or timestamp < 0 or
                not valid_price):
            return {"status": "rejected", "reason": "invalid_time_or_price",
                    "index": index, "live_trading_authorized": False}
        flags = []
        # Identities compare stripped, so " one " cannot evade "one".
        oid_key = oid.strip()
        provider_key = provider.strip()
        instrument_key = instrument.strip()
        if oid_key in ids:
            flags.append("duplicate_observation_id")
            if ids[oid_key] != float(price):
                flags.append("conflicting_observation_id")
        else:
            ids[oid_key] = float(price)
        # Same instrument at the same instant: a different price is a
        # conflict even from another provider; the same price repeated
        # by the same provider under a new id is a duplicate observation.
        obs_key = (instrument_key, timestamp)
        if obs_key in observed:
            seen_price, seen_provider = observed[obs_key]
            if seen_price != float(price):
                flags.append("conflicting_observation")
            elif seen_provider == provider_key:
                flags.append("duplicate_observation")
        else:
            observed[obs_key] = (float(price), provider_key)
        prices_by_instrument.setdefault(instrument_key, []).append(
            (len(findings), float(price)))
        if now_ms - timestamp > max_age_ms:
            flags.append("stale_observation")
        if timestamp - now_ms > max_future_skew_ms:
            flags.append("future_clock_skew")
        findings.append({"observation_id": oid, "flags": flags,
                         "accepted_for_research": not flags})
    # Per-instrument median/MAD outliers: a global mean/std lets one
    # extreme print mask itself, and pooling instruments mixes scales.
    for entries in prices_by_instrument.values():
        if len(entries) < 4:
            continue
        values = [price for _, price in entries]
        centre = median(values)
        mad = median([abs(v - centre) for v in values])
        for finding_index, price in entries:
            deviation = abs(price - centre)
            outlier = (0.6745 * deviation / mad > 4.0 if mad > 0
                       else deviation > 0.10 * max(abs(centre), 1e-12))
            if outlier:
                findings[finding_index]["flags"].append("price_outlier")
                findings[finding_index]["accepted_for_research"] = False
    return {"status": "quality_checked", "findings": findings,
            "all_accepted": all(f["accepted_for_research"] for f in findings),
            "provider_authenticated": False,
            "independent_clock_verified": False,
            "live_trading_authorized": False}
