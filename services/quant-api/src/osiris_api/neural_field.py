"""Bounded research-only sentiment aggregation; no market forecasts."""
from collections import deque
from datetime import datetime, timezone
from math import isfinite


class SentimentResearch:
    def __init__(self, capacity: int = 1000):
        if isinstance(capacity, bool) or not isinstance(capacity, int) or not 1 <= capacity <= 10000:
            raise ValueError("invalid capacity")
        self._signals = deque(maxlen=capacity)

    def ingest(self, source: str, asset: str, sentiment: float,
               intensity: float, confidence: float) -> dict:
        if not source or not asset or len(source) > 100 or len(asset) > 40:
            raise ValueError("invalid source or asset")
        values = (sentiment, intensity, confidence)
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
            raise ValueError("non-finite signal")
        if not all(isfinite(value) for value in values):
            raise ValueError("non-finite signal")
        if not (-1 <= sentiment <= 1 and 0 <= intensity <= 1 and 0 <= confidence <= 1):
            raise ValueError("signal outside valid range")
        self._signals.append((asset.upper(), sentiment, intensity * confidence))
        return {"accepted": True, "mode": "research_only", "execution_enabled": False}

    def summary(self) -> dict:
        total_weight = sum(weight for _, _, weight in self._signals)
        # An empty or zero-weight buffer is not a neutral market score.
        if total_weight:
            weighted_sentiment = round(
                sum(sentiment * weight for _, sentiment, weight in self._signals) / total_weight,
                4,
            )
            status = "submitted_only"
        else:
            weighted_sentiment = None
            status = "unavailable"
        return {
            "mode": "research_only", "source": "user_submitted_signals",
            "status": status, "market_feed": False,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "buffered_signals": len(self._signals),
            "weighted_sentiment": weighted_sentiment,
            "predictive_confidence": None, "forecast_verified": False,
            "execution_enabled": False,
        }
