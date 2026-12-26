"""#415 Adversarial market simulator slice — synthetic only, fail-closed.

Deterministic (seeded) synthetic tick scenarios — crash, stale feed,
spoof-like crossed/outlier artifacts, venue outage, flash spike — plus a
reference admission gate that must reject every corrupted tick.  The point
is proving the *risk checks* fail closed under attack-shaped data, not
modelling a real venue: every tick is labelled ``source="synthetic"`` and
nothing here connects anywhere or trades.
"""
import math
import random
from typing import Dict, List

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



SCENARIOS = ("crash", "stale_feed", "spoof_artifact", "venue_outage",
             "flash_spike")


def generate(scenario: str, *, seed: int = 7, ticks: int = 40,
             base_price: float = 100.0) -> List[Dict]:
    """Deterministic synthetic ticks: {seq, t, bid, ask, last, source}.

    ``t`` is seconds from scenario start.  Corruption is injected in the
    second half so a clean prefix exists for gate calibration.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"scenario must be one of {SCENARIOS}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if isinstance(ticks, bool) or not isinstance(ticks, int) \
            or not 4 <= ticks <= 100_000:
        raise ValueError("ticks must be an integer in [4, 100000]")
    if isinstance(base_price, bool) \
            or not isinstance(base_price, (int, float)) \
            or not _finite(base_price) or base_price <= 0:
        raise ValueError("base_price must be finite and > 0")

    rng = random.Random(seed)
    price, out, t, arrival_t = float(base_price), [], 0.0, 0.0
    half = ticks // 2
    for seq in range(ticks):
        t += 1.0
        arrival_t += 1.0
        price *= math.exp(rng.gauss(0.0, 0.001))
        shown = price
        bid, ask = price * 0.9995, price * 1.0005
        if seq >= half:
            if scenario == "crash":
                price *= math.exp(-0.03)  # ~-45% across the second half
                shown = price
                bid, ask = price * 0.998, price * 1.002
            elif scenario == "stale_feed":
                # Frozen quote and frozen event time: age grows unbounded.
                frozen = out[half - 1]
                bid, ask, shown, t = frozen["bid"], frozen["ask"], \
                    frozen["last"], frozen["t"]
            elif scenario == "spoof_artifact" and seq % 3 == 0:
                bid, ask = price * 1.05, price * 0.95  # crossed book
            elif scenario == "spoof_artifact" and seq % 3 == 1:
                shown = price * 1.25  # outlier print; underlying unchanged
                bid, ask = shown * 0.9995, shown * 1.0005
            elif scenario == "venue_outage" and seq == half:
                t += 600.0  # ten-minute silence, then a gapped reopen
                arrival_t += 600.0
                price *= 0.97
                shown = price
                bid, ask = price * 0.999, price * 1.001
            elif scenario == "flash_spike" and seq == half:
                shown = price * 1.20
                bid, ask = shown * 0.9995, shown * 1.0005
        if not all(_finite(v) and v > 0 for v in (bid, ask, shown)):
            raise ValueError(
                "base_price leads to non-finite synthetic prices")
        out.append({"seq": seq, "t": t, "arrival_t": arrival_t,
                    "bid": bid, "ask": ask,
                    "last": shown, "source": "synthetic",
                    "scenario": scenario})
    return out


def evaluate_gate(ticks, *, max_age_seconds=5.0, max_spread_bps=100.0,
                  max_jump_fraction=0.10) -> Dict:
    """Reference fail-closed admission gate over a tick stream.

    A tick is rejected when it is malformed, crossed (bid > ask), wider
    than ``max_spread_bps``, stale relative to the newest event time seen
    (``max_age_seconds``), out of order, or jumps more than
    ``max_jump_fraction`` from the last *accepted* price.  Rejected ticks
    never update the reference price, so one artifact cannot legitimise
    the next.  Age is ``arrival_t - t`` (arrival defaults to ``t``), so a
    frozen feed ages out even though its event time never moves; event
    times ahead of arrival beyond the same allowance are rejected too.
    """
    # Thresholds are policy, but an astronomically large finite value
    # silently disables the gate exactly like inf would; cap each at a
    # bound beyond any legitimate calibration.
    for name, value, cap in (("max_age_seconds", max_age_seconds, 604_800.0),
                             ("max_spread_bps", max_spread_bps, 100_000.0),
                             ("max_jump_fraction", max_jump_fraction, 100.0)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not _finite(value) or not 0 <= value <= cap:
            raise ValueError(f"{name} must be finite and in [0, {cap:g}]")
    if not isinstance(ticks, (list, tuple)) or len(ticks) > 100_000:
        raise ValueError("ticks must be a sequence of at most 100000")

    verdicts, reasons = [], {}
    last_accepted_price, last_seq, last_t = None, None, None
    accepted = 0
    for tick in ticks:
        reason = None
        if not isinstance(tick, dict):
            reason = "malformed"
        else:
            bid, ask, last, t, seq = (tick.get("bid"), tick.get("ask"),
                                      tick.get("last"), tick.get("t"),
                                      tick.get("seq"))
            arrival = tick.get("arrival_t", t)
            numeric = all(isinstance(v, (int, float))
                          and not isinstance(v, bool) and _finite(v)
                          for v in (bid, ask, last, t, arrival))
            if not numeric or bid <= 0 or ask <= 0 or last <= 0 \
                    or t < 0 or arrival < 0 \
                    or not isinstance(seq, int) or isinstance(seq, bool) \
                    or seq < 0:
                reason = "malformed"
            elif last_seq is not None and seq <= last_seq:
                reason = "out_of_order"
            elif last_t is not None and t < last_t:
                # Event time running backwards with a fresh seq is a
                # replay/reordering artifact, not a live tick.
                reason = "out_of_order_time"
            elif bid > ask:
                reason = "crossed_book"
            elif 20_000.0 * (1.0 - bid / ask) / (1.0 + bid / ask) \
                    > max_spread_bps:
                # Ratio form: (ask-bid)/mid overflows to NaN for huge
                # finite quotes and NaN comparisons accepted the tick.
                reason = "spread_too_wide"
            elif arrival - t > max_age_seconds:
                reason = "stale"
            elif t - arrival > max_age_seconds:
                reason = "future_timestamp"
            elif last_accepted_price is not None and abs(
                    last / last_accepted_price - 1.0) > max_jump_fraction:
                reason = "price_jump"
            if isinstance(seq, int) and not isinstance(seq, bool):
                last_seq = seq if last_seq is None else max(last_seq, seq)
            if reason is None:
                # Only accepted ticks move the event-time reference, so
                # a rejected artifact cannot poison later verdicts.
                last_t = t if last_t is None else max(last_t, t)
            if reason is None:
                accepted += 1
                last_accepted_price = float(last)
        if reason is not None:
            reasons[reason] = reasons.get(reason, 0) + 1
        verdicts.append({"seq": tick.get("seq") if isinstance(tick, dict)
                         else None,
                         "t": tick.get("t") if isinstance(tick, dict)
                         else None,
                         "accepted": reason is None, "reason": reason})
    return {"accepted": accepted, "rejected": len(ticks) - accepted,
            "reasons": reasons, "verdicts": verdicts,
            "live_execution": False, "live_trading_authorized": False}
