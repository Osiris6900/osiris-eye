"""System 46 (Ultra-fast Feed Engine) deepening.

The existing engine ingests bounded binary ticks and reports a
throughput average; it never characterised the latency distribution or
the sequence integrity of what it admitted.  This module evaluates
caller-supplied tick timing samples (event time vs receive time, per
symbol sequence numbers):

* latency percentiles (nearest-rank p50/p95/p99), mean and max;
* stale share against a caller staleness budget;
* sequence integrity per symbol: missing sequence numbers (gaps),
  duplicates, and out-of-order arrivals;
* inter-arrival jitter (population stdev of receive gaps) and
  receive-clock regressions;
* an SLO verdict that fails closed: too few samples, any clock-skew
  sample (receive before event), gaps, duplicates, or a p99 breach
  all mean the SLO is *not* met on this evidence.

Honest limits: timestamps are caller-supplied, clock synchronisation
between event source and receiver is not verified (so absolute latency
is only as good as that sync), thresholds are uncalibrated, and a met
SLO on caller samples is not production latency proof.  Paper/research
only; ``live_trading_authorized`` is always False.
"""
from __future__ import annotations

import math
from typing import Any

SYSTEM_ID = 46
MAX_SAMPLES = 200_000
_FIELDS = {"symbol", "sequence", "event_time_ns", "receive_time_ns"}


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out


def _percentile(sorted_values: list[float], pct: float) -> float:
    rank = max(1, math.ceil(pct / 100.0 * len(sorted_values)))
    return sorted_values[rank - 1]


def evaluate_feed_latency(samples: Any, *, slo_p99_ms: Any = 10.0,
                          max_stale_ms: Any = 100.0) -> dict[str, Any]:
    """Evaluate tick timing samples. Raises ValueError if malformed."""
    slo = _finite(slo_p99_ms, "slo_p99_ms")
    stale_budget = _finite(max_stale_ms, "max_stale_ms")
    if not 0 < slo <= 1e6 or not 0 < stale_budget <= 1e6:
        raise ValueError("slo_p99_ms and max_stale_ms must be in (0, 1e6]")
    if not isinstance(samples, (list, tuple)) \
            or not 1 <= len(samples) <= MAX_SAMPLES:
        raise ValueError(f"samples must be a list of 1..{MAX_SAMPLES}")

    latencies_ms: list[float] = []
    clock_skew = 0
    receive_regressions = 0
    previous_receive: int | None = None
    receive_times: list[int] = []
    sequences: dict[str, list[int]] = {}
    for i, raw in enumerate(samples):
        if not isinstance(raw, dict) or set(raw) != _FIELDS:
            raise ValueError(
                f"samples[{i}] must have exactly {sorted(_FIELDS)}")
        symbol = raw["symbol"]
        if not isinstance(symbol, str) or not symbol.strip() \
                or len(symbol.strip()) > 64 \
                or any(ord(c) < 32 or ord(c) == 127 for c in symbol):
            raise ValueError(f"samples[{i}].symbol must be a string")
        for field in ("sequence", "event_time_ns", "receive_time_ns"):
            value = raw[field]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"samples[{i}].{field} must be an integer")
        # Bound ints to int64: unbounded values (e.g. 10**400 from
        # JSON) crashed latency conversion with OverflowError instead
        # of failing closed, and produced absurd missing-count output.
        if not 0 <= raw["sequence"] <= 2 ** 63 - 1:
            raise ValueError(f"samples[{i}].sequence out of range")
        if not 0 < raw["event_time_ns"] <= 2 ** 63 - 1 \
                or not 0 < raw["receive_time_ns"] <= 2 ** 63 - 1:
            raise ValueError(f"samples[{i}] timestamps out of range")
        sequences.setdefault(symbol.strip(), []).append(raw["sequence"])
        receive = raw["receive_time_ns"]
        if previous_receive is not None and receive < previous_receive:
            receive_regressions += 1
        previous_receive = receive
        receive_times.append(receive)
        latency_ns = receive - raw["event_time_ns"]
        if latency_ns < 0:
            clock_skew += 1
        else:
            latencies_ms.append(latency_ns / 1e6)

    missing = duplicates = out_of_order = 0
    per_symbol: dict[str, Any] = {}
    for symbol in sorted(sequences):
        seqs = sequences[symbol]
        unique = set(seqs)
        sym_missing = (max(unique) - min(unique) + 1) - len(unique)
        sym_duplicates = len(seqs) - len(unique)
        sym_out_of_order = 0
        running_max: int | None = None
        seen: set[int] = set()
        for seq in seqs:
            if running_max is not None and seq < running_max \
                    and seq not in seen:
                sym_out_of_order += 1
            seen.add(seq)
            running_max = seq if running_max is None \
                else max(running_max, seq)
        missing += sym_missing
        duplicates += sym_duplicates
        out_of_order += sym_out_of_order
        per_symbol[symbol] = {
            "samples": len(seqs),
            "missing_sequences": sym_missing,
            "duplicate_sequences": sym_duplicates,
            "out_of_order_arrivals": sym_out_of_order,
        }

    # Signed gaps: dropping receive-clock regressions biased jitter
    # toward calm exactly when the clock misbehaved.
    gaps_ms = [(b - a) / 1e6 for a, b in
               zip(receive_times, receive_times[1:])]
    if gaps_ms:
        mean_gap = math.fsum(gaps_ms) / len(gaps_ms)
        jitter = math.sqrt(
            sum((g - mean_gap) ** 2 for g in gaps_ms) / len(gaps_ms))
    else:
        mean_gap = jitter = None

    if latencies_ms:
        ordered = sorted(latencies_ms)
        latency = {
            "count": len(ordered),
            "mean_ms": math.fsum(ordered) / len(ordered),
            "p50_ms": _percentile(ordered, 50),
            "p95_ms": _percentile(ordered, 95),
            "p99_ms": _percentile(ordered, 99),
            "max_ms": ordered[-1],
            "stale_share": (sum(1 for v in ordered if v > stale_budget)
                            / len(ordered)),
        }
    else:
        latency = {"count": 0, "mean_ms": None, "p50_ms": None,
                   "p95_ms": None, "p99_ms": None, "max_ms": None,
                   "stale_share": None}

    # Out-of-order arrivals are an integrity violation too: sequence
    # 1,3,2 with no gap/dup previously still reported the SLO met.
    integrity_clean = (clock_skew == 0 and missing == 0
                       and duplicates == 0 and out_of_order == 0
                       and receive_regressions == 0)
    stale_share = latency["stale_share"]
    if len(samples) < 20:
        verdict, slo_met = "insufficient_data", False
    elif not integrity_clean:
        verdict, slo_met = "integrity_violations", False
    elif latency["p99_ms"] is not None and latency["p99_ms"] <= slo \
            and stale_share == 0:
        # max_stale_ms is a budget, not decoration: a loose p99 SLO
        # must not mask samples beyond the staleness budget.
        verdict, slo_met = "slo_met_on_caller_samples", True
    else:
        verdict, slo_met = "slo_breached", False

    return {
        "system": SYSTEM_ID,
        "primitive": "feed_latency_diagnostics",
        "samples": len(samples),
        "symbols": sorted(sequences),
        "latency": latency,
        "slo_p99_ms": slo,
        "max_stale_ms": stale_budget,
        "slo_met": slo_met,
        "clock_skew_samples": clock_skew,
        "missing_sequences": missing,
        "duplicate_sequences": duplicates,
        "out_of_order_arrivals": out_of_order,
        "receive_clock_regressions": receive_regressions,
        "mean_interarrival_ms": mean_gap,
        "interarrival_jitter_ms": jitter,
        "per_symbol": per_symbol,
        "verdict": verdict,
        "thresholds_calibrated": False,
        "clock_sync_verified": False,
        "production_latency_proven": False,
        "paper_only": True,
        "live_execution": False,
        "live_trading_authorized": False,
    }
